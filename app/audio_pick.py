"""Modo sem fala: escolhe clipes pela energia do áudio e por cortes de cena (sem transcrição nem LLM)."""
import re
import subprocess

import numpy as np

from . import pipeline

SR = 4000  # taxa de amostragem usada só para medir energia


def energy_per_second(src, duration):
    """Energia normalizada (0..1) por segundo. Sem áudio, devolve zeros."""
    n = int(np.ceil(duration))
    p = subprocess.run(["ffmpeg", "-v", "error", "-i", str(src), "-vn", "-ac", "1", "-ar", str(SR),
                        "-f", "s16le", "-"], capture_output=True)
    raw = np.frombuffer(p.stdout, dtype=np.int16) if p.returncode == 0 else np.zeros(0, dtype=np.int16)
    if raw.size < SR:
        return np.zeros(n)
    k = raw.size // SR
    x = raw[: k * SR].astype(np.float32).reshape(k, SR) / 32768.0
    rms = np.sqrt((x ** 2).mean(axis=1) + 1e-10)
    db = 20 * np.log10(rms + 1e-5)
    lo, hi = np.percentile(db, 5), np.percentile(db, 95)
    e = np.clip((db - lo) / (hi - lo), 0, 1) if hi - lo > 1e-6 else np.zeros_like(db)
    out = np.zeros(n)
    out[: min(n, k)] = e[: min(n, k)]
    return out


def scene_cuts(src, duration, threshold=0.28, max_duration=1800):
    """Instantes (s) de mudança de cena. Para vídeos longos a detecção é pulada (lenta)."""
    if duration > max_duration:
        return []
    p = subprocess.run(["ffmpeg", "-v", "info", "-i", str(src), "-an",
                        "-vf", f"scale=160:-2,select='gt(scene,{threshold})',showinfo", "-f", "null", "-"],
                       capture_output=True, text=True)
    return [float(m) for m in re.findall(r"pts_time:([0-9.]+)", p.stderr)]


def _snap(t, cuts, tol=1.5):
    if not cuts:
        return t
    c = min(cuts, key=lambda x: abs(x - t))
    return c if abs(c - t) <= tol else t


def select_clips(src, duration, n_max, min_s, max_s, title="Vídeo"):
    if duration <= max_s:  # curto: usa o vídeo inteiro
        if duration < 8:
            raise RuntimeError("O vídeo é curto demais (menos de 8s).")
        spans = [(0.0, round(duration, 2), 100.0)]
        cuts, e = [], None
    else:
        e = energy_per_second(src, duration)
        cuts = scene_cuts(src, duration)
        L = int(min(max_s, max(min_s, (min_s + max_s) // 2)))
        N = len(e)
        cut_arr = np.array(cuts) if cuts else np.zeros(0)
        cand = []
        for s in range(0, max(1, int(duration) - L + 1), 2):
            w = e[s:s + L]
            if w.size < L * 0.8:
                continue
            opening = w[:3].mean()
            dyn = np.percentile(w, 90) - np.percentile(w, 10)
            sc = float(((cut_arr >= s) & (cut_arr < s + L)).sum()) if cuts else 0.0
            cand.append([s, float(w.mean()), float(opening), float(dyn), sc])
        if not cand:
            raise RuntimeError("Não foi possível analisar o vídeo.")
        a = np.array(cand)
        mx = a[:, 4].max()
        a[:, 4] = a[:, 4] / mx if mx > 0 else 0
        has_audio = e.max() > 0
        if has_audio:
            total = 0.45 * a[:, 1] + 0.2 * a[:, 2] + 0.2 * a[:, 3] + 0.15 * a[:, 4]
        else:  # sem áudio útil: só cortes de cena
            total = a[:, 4] + 1e-6 * np.arange(len(a))[::-1]
        order = np.argsort(-total)
        spans = []
        for i in order:
            s = float(a[i, 0])
            if all(s + L <= x[0] or s >= x[1] for x in spans):
                spans.append((s, s + L, float(a[i, 1]), float(a[i, 2]), float(a[i, 3]), float(a[i, 4])))
            if len(spans) >= n_max:
                break
        spans.sort(key=lambda x: x[0])
        spans = [(max(0.0, _snap(s0, cuts)), min(duration, _snap(s1, cuts)), *rest) for s0, s1, *rest in spans]

    clips = []
    base = (title or "Vídeo")[:70]
    for i, sp in enumerate(spans, 1):
        s0, s1 = round(sp[0], 2), round(sp[1], 2)
        if len(sp) == 3:  # vídeo inteiro
            sc = {"hook": 0, "engagement": 0, "value": 0, "shareability": 0}
            reason, score = "Vídeo curto: usado por inteiro.", 0.0
        else:
            sc = {"hook": round(sp[3] * 100), "engagement": round(sp[2] * 100),
                  "value": round(sp[5] * 100), "shareability": round(sp[4] * 100)}
            score = round(sum(sc.values()) / 4, 1)
            reason = "Sem fala detectada: trecho escolhido pela energia do áudio e variação sonora" + \
                     (" e pelos cortes de cena." if cuts else ".")
        clips.append({"start": s0, "end": s1, "title": f"{base} · trecho {i}" if len(spans) > 1 else base,
                      "hook": "", "reason": reason, "scores": sc, "score": score})
    return clips
