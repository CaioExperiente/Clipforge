"""Pipeline: download -> transcrição -> seleção por LLM -> render vertical com legendas."""
import json
import math
import re
import statistics
import subprocess
import time
from pathlib import Path

import httpx

from . import config, db


# ----------------------------------------------------------------- utilitários
def run(cmd, cwd=None):
    p = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, cwd=cwd)
    if p.returncode != 0:
        tail = (p.stderr or "")[-800:]
        raise RuntimeError(f"{Path(str(cmd[0])).name} falhou: {tail}")
    return p.stdout


def probe(path):
    out = run(["ffprobe", "-v", "error", "-select_streams", "v:0",
               "-show_entries", "stream=width,height:format=duration", "-of", "json", path])
    j = json.loads(out)
    s = j["streams"][0]
    return int(s["width"]), int(s["height"]), float(j["format"]["duration"])


def _body(r: httpx.Response) -> str:
    try:
        j = r.json()
        if isinstance(j, list) and j:
            j = j[0]
        e = j.get("error", j) if isinstance(j, dict) else j
        if isinstance(e, dict):
            e = e.get("message") or e
        return str(e)[:300]
    except Exception:  # noqa: BLE001
        return (r.text or "")[:300]


def _ok(r: httpx.Response, who: str):
    if r.status_code >= 400:
        hint = " (chave recusada: confira o .env)" if r.status_code in (401, 403) else ""
        raise RuntimeError(f"{who} respondeu {r.status_code}{hint}: {_body(r)}")


class Progress:
    """Mapeia o progresso de cada etapa para a faixa global 0-100."""
    def __init__(self, tid):
        self.tid = tid

    def set(self, stage, pct):
        db.update_task(self.tid, stage=stage, progress=int(pct))


# -------------------------------------------------------------------- download
def download_url(url, dest_dir: Path, progress: Progress):
    import yt_dlp

    last = [0.0]

    def hook(d):
        if d.get("status") == "downloading" and time.time() - last[0] > 1:
            last[0] = time.time()
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            if total:
                progress.set("downloading", 3 + 22 * d.get("downloaded_bytes", 0) / total)

    opts = {
        "outtmpl": str(dest_dir / "source.%(ext)s"),
        "format": "bv*[height<=1080]+ba/b[height<=1080]/b",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "progress_hooks": [hook],
        "live_from_start": False,
    }
    with yt_dlp.YoutubeDL(opts) as y:
        info = y.extract_info(url, download=True)
        if info.get("is_live"):
            raise RuntimeError("Transmissões ao vivo não são suportadas.")
    files = sorted(dest_dir.glob("source.*"))
    if not files:
        raise RuntimeError("Download não produziu nenhum arquivo.")
    return files[0], info.get("title") or url


# ----------------------------------------------------------------- transcrição
def extract_audio(src: Path, out: Path):
    run(["ffmpeg", "-y", "-i", src, "-vn", "-ac", "1", "-ar", "16000",
         "-c:a", "libmp3lame", "-b:a", "48k", out])


def _chunks(path, size=2 << 20):
    with open(path, "rb") as f:
        while b := f.read(size):
            yield b


def transcribe_assemblyai(audio: Path):
    if not config.ASSEMBLY_AI_API_KEY:
        raise RuntimeError("ASSEMBLY_AI_API_KEY não configurada.")
    base = "https://api.assemblyai.com"
    h = {"authorization": config.ASSEMBLY_AI_API_KEY}
    with httpx.Client(timeout=httpx.Timeout(900, connect=30)) as c:
        r = c.post(f"{base}/v2/upload", headers=h, content=_chunks(audio))
        _ok(r, "AssemblyAI")
        body = {"audio_url": r.json()["upload_url"], "punctuate": True, "format_text": True}
        if config.TRANSCRIPTION_LANGUAGE:
            body["language_code"] = config.TRANSCRIPTION_LANGUAGE
        else:
            body["language_detection"] = True
        r = c.post(f"{base}/v2/transcript", headers=h, json=body)
        _ok(r, "AssemblyAI")
        tid = r.json()["id"]
        while True:
            time.sleep(3)
            r = c.get(f"{base}/v2/transcript/{tid}", headers=h)
            _ok(r, "AssemblyAI")
            j = r.json()
            if j["status"] == "completed":
                break
            if j["status"] == "error":
                msg = str(j.get("error") or "")
                if "spoken audio" in msg or "no speech" in msg.lower():
                    return []  # vídeo sem fala: segue para o modo por energia do áudio
                raise RuntimeError(f"AssemblyAI: {msg}")
    return [{"text": w["text"], "start": w["start"] / 1000, "end": w["end"] / 1000}
            for w in j.get("words") or []]


def transcribe_whisper(audio: Path):
    try:
        from faster_whisper import WhisperModel
    except ImportError as e:
        raise RuntimeError("Instale faster-whisper para usar TRANSCRIPTION_PROVIDER=whisper.") from e
    model = WhisperModel(config.WHISPER_MODEL, compute_type="int8")
    segs, _ = model.transcribe(str(audio), word_timestamps=True,
                               language=config.TRANSCRIPTION_LANGUAGE or None, vad_filter=True)
    words = []
    for s in segs:
        for w in s.words or []:
            words.append({"text": w.word.strip(), "start": w.start, "end": w.end})
    return words


def transcribe(audio: Path):
    words = transcribe_whisper(audio) if config.TRANSCRIPTION_PROVIDER == "whisper" \
        else transcribe_assemblyai(audio)
    return [w for w in words if w["text"]]


# ------------------------------------------------------------------------- LLM
class _Retryable(RuntimeError):
    pass


def _llm_once(system: str, user: str) -> str:
    timeout = httpx.Timeout(config.LLM_TIMEOUT, connect=20)
    with httpx.Client(timeout=timeout) as c:
        if config.LLM_PROVIDER == "anthropic":
            if not config.ANTHROPIC_API_KEY:
                raise RuntimeError("ANTHROPIC_API_KEY não configurada.")
            r = c.post("https://api.anthropic.com/v1/messages",
                       headers={"x-api-key": config.ANTHROPIC_API_KEY,
                                "anthropic-version": "2023-06-01"},
                       json={"model": config.LLM_MODEL, "max_tokens": 4096, "system": system,
                             "messages": [{"role": "user", "content": user}]})
            who = "Anthropic"
        else:
            headers = {"Authorization": f"Bearer {config.OPENAI_API_KEY}"} if config.OPENAI_API_KEY else {}
            payload = {"model": config.LLM_MODEL,
                       "messages": [{"role": "system", "content": system},
                                    {"role": "user", "content": user}]}
            if config.LLM_REASONING_EFFORT:
                payload["reasoning_effort"] = config.LLM_REASONING_EFFORT
            r = c.post(f"{config.OPENAI_BASE_URL}/chat/completions", headers=headers, json=payload)
            who = f"LLM ({config.LLM_MODEL})"
    if r.status_code in (429, 500, 502, 503, 504):
        raise _Retryable(f"{who} respondeu {r.status_code}: {_body(r)}")
    _ok(r, who)
    j = r.json()
    if config.LLM_PROVIDER == "anthropic":
        return "".join(b.get("text", "") for b in j["content"])
    return j["choices"][0]["message"]["content"] or ""


def llm_text(system: str, user: str, retries: int = 2) -> str:
    """Chama o LLM com novas tentativas em caso de timeout, limite de uso (429) ou erro 5xx."""
    last = None
    for attempt in range(retries + 1):
        try:
            return _llm_once(system, user)
        except (httpx.TimeoutException, httpx.TransportError, _Retryable) as e:
            last = f"{type(e).__name__}: {e}"
            if attempt < retries:
                time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"O LLM não respondeu após {retries + 1} tentativas ({last}). "
                       "Tente um vídeo menor, aumente LLM_TIMEOUT_SECONDS ou verifique o limite da sua conta.")


def parse_json(text: str):
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M)
    a, b = text.find("{"), text.rfind("}")
    if a < 0 or b < 0:
        raise ValueError("Resposta do LLM sem JSON.")
    return json.loads(text[a:b + 1])


SYSTEM_PROMPT = (
    "Você é um editor especialista em vídeos curtos virais (TikTok, Reels, Shorts). "
    "Dado a transcrição com marcação de tempo em segundos, escolha os trechos com maior "
    "potencial de retenção: ganchos fortes, histórias completas, opiniões marcantes, "
    "reviravoltas, dicas práticas. Cada trecho deve fazer sentido sozinho, começar no início de "
    "uma ideia e terminar ao fim de uma frase. Responda SOMENTE com JSON válido."
)


def transcript_lines(words, max_words=14, gap=0.8):
    lines, cur = [], []
    for w in words:
        if cur and (len(cur) >= max_words or w["start"] - cur[-1]["end"] > gap
                    or cur[-1]["text"][-1:] in ".?!"):
            lines.append(cur)
            cur = []
        cur.append(w)
    if cur:
        lines.append(cur)
    return [f"[{l[0]['start']:.1f}] " + " ".join(x["text"] for x in l) for l in lines]


def ask_for_clips(lines, n, min_s, max_s):
    user = (
        f"Escolha até {n} trechos entre {min_s} e {max_s} segundos cada, sem sobreposição.\n"
        "Escreva 'title' e 'hook' no mesmo idioma da transcrição. 'hook' é a frase curta "
        "(no máximo 8 palavras) exibida na tela nos primeiros segundos para prender a atenção.\n"
        'Formato: {"clips":[{"start":0.0,"end":0.0,"title":"","hook":"","reason":"",'
        '"scores":{"hook":0,"engagement":0,"value":0,"shareability":0}}]}\n'
        "Notas de 0 a 100.\n\nTRANSCRIÇÃO:\n" + "\n".join(lines)
    )
    return parse_json(llm_text(SYSTEM_PROMPT, user)).get("clips", [])


def validate_clips(raw, words, duration, min_s, max_s, n_max):
    """Ajusta limites às palavras reais, força duração e remove sobreposições."""
    starts = [w["start"] for w in words]
    out = []
    for c in raw:
        try:
            s, e = float(c["start"]), float(c["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if e <= s:
            continue
        s = max([x for x in starts if x <= s + 0.05] or [starts[0]])
        ends = [w["end"] for w in words if w["end"] >= e - 0.05 and w["start"] >= s]
        e = min(ends) if ends else min(e, duration)
        if e - s > max_s:
            cand = [w["end"] for w in words if s < w["end"] <= s + max_s]
            e = cand[-1] if cand else s + max_s
        e = min(e, duration)
        if e - s < max(8, min_s * 0.6):
            continue
        sc = c.get("scores") or {}
        vals = [float(sc.get(k, 0) or 0) for k in ("hook", "engagement", "value", "shareability")]
        out.append({"start": round(s, 2), "end": round(e, 2),
                    "title": str(c.get("title") or "Clipe")[:120],
                    "hook": str(c.get("hook") or c.get("title") or "")[:90],
                    "reason": str(c.get("reason") or "")[:400],
                    "scores": dict(zip(("hook", "engagement", "value", "shareability"), vals)),
                    "score": round(sum(vals) / 4, 1)})
    out.sort(key=lambda x: -x["score"])
    kept = []
    for c in out:
        if all(c["end"] <= k["start"] or c["start"] >= k["end"] for k in kept):
            kept.append(c)
        if len(kept) >= n_max:
            break
    return sorted(kept, key=lambda x: x["start"])


def select_clips(words, duration, n_max, min_s, max_s):
    lines = transcript_lines(words)
    # Janelas de ~30 min para vídeos longos
    win = 1800
    n_windows = max(1, math.ceil(duration / win))
    per = max(2, math.ceil(n_max / n_windows) + 1)
    raw = []
    for i in range(n_windows):
        sub = [l for l in lines if i * win <= float(l[1:l.index("]")]) < (i + 1) * win]
        if sub:
            raw += ask_for_clips(sub, per, min_s, max_s)
    clips = validate_clips(raw, words, duration, min_s, max_s, n_max)
    if not clips:
        raise RuntimeError("O LLM não retornou nenhum trecho válido.")
    return clips


# -------------------------------------------------------------- recorte vertical
def face_center_x(src: Path, start, end, iw):
    """Mediana da posição horizontal dos rostos detectados ao longo do trecho."""
    import cv2
    cascade = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    if cascade.empty():  # modelo indisponível: centraliza o enquadramento
        return iw / 2
    cap = cv2.VideoCapture(str(src))
    xs, step, t = [], max(1.0, (end - start) / 14), start
    try:
        while t < end:
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
            ok, fr = cap.read()
            if not ok:
                break
            scale = 640 / fr.shape[1]
            small = cv2.cvtColor(cv2.resize(fr, None, fx=scale, fy=scale), cv2.COLOR_BGR2GRAY)
            faces = cascade.detectMultiScale(small, 1.1, 5, minSize=(36, 36))
            if len(faces):
                x, _, w, _ = max(faces, key=lambda f: f[2] * f[3])
                xs.append((x + w / 2) / scale)
            t += step
    finally:
        cap.release()
    return statistics.median(xs) if xs else iw / 2


def crop_filter(iw, ih, cx):
    target = 9 / 16
    if iw / ih >= target:
        w, h = int(ih * target) // 2 * 2, ih
        x = int(min(max(cx - w / 2, 0), iw - w))
        return f"crop={w}:{h}:{x}:0"
    w, h = iw, int(iw / target) // 2 * 2
    return f"crop={w}:{min(h, ih)}:0:{max(0, (ih - h) // 2)}"


# ------------------------------------------------------------------- legendas
def ass_time(t):
    t = max(0.0, t)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def _esc(s):
    return s.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def build_ass(words, clip_start, clip_end, style_name, hook=None):
    st = config.CAPTION_STYLES.get(style_name, config.CAPTION_STYLES["classic"])
    font = config.CAPTION_FONT
    dur = clip_end - clip_start
    ws = [{"text": _esc(w["text"]), "start": w["start"] - clip_start, "end": w["end"] - clip_start}
          for w in words if w["end"] > clip_start and w["start"] < clip_end]
    if st["uppercase"]:
        for w in ws:
            w["text"] = w["text"].upper()

    groups, cur = [], []
    for w in ws:
        cur.append(w)
        if len(cur) >= st["words"] or w["text"][-1:] in ".?!,;:":
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)

    header = (
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {config.OUT_W}\nPlayResY: {config.OUT_H}\nWrapStyle: 0\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\nFormat: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,"
        "Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,"
        "Alignment,MarginL,MarginR,MarginV,Encoding\n"
        f"Style: Cap,{font},{st['size']},&H00FFFFFF,&H000000FF,&H00000000,&H64000000,{st['bold']},0,0,0,"
        f"100,100,0,0,1,{st['outline']},{st['shadow']},2,70,70,{st['marginv']},1\n"
        f"Style: Hook,{font},66,&H00000000,&H000000FF,&H00FFFFFF,&H00FFFFFF,1,0,0,0,"
        "100,100,0,0,3,16,0,8,80,80,230,1\n\n"
        "[Events]\nFormat: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n"
    )
    ev = []
    if hook:
        hk = _esc(hook).upper()
        ev.append(f"Dialogue: 1,{ass_time(0)},{ass_time(min(3.5, dur))},Hook,,0,0,0,,"
                  f"{{\\fad(180,300)}}{hk}")
    for gi, g in enumerate(groups):
        nxt = groups[gi + 1][0]["start"] if gi + 1 < len(groups) else dur
        for i, w in enumerate(g):
            s = max(0.0, w["start"])
            e = g[i + 1]["start"] if i + 1 < len(g) else min(w["end"] + 0.25, nxt)
            e = max(e, s + 0.05)
            parts = []
            for j, x in enumerate(g):
                if j == i:
                    parts.append(f"{{\\c{st['highlight']}}}{x['text']}{{\\c&HFFFFFF&}}")
                else:
                    parts.append(x["text"])
            ev.append(f"Dialogue: 0,{ass_time(s)},{ass_time(e)},Cap,,0,0,0,,{' '.join(parts)}")
    return header + "\n".join(ev) + "\n"


# ---------------------------------------------------------------------- render
def render_clip(src: Path, words, clip, out: Path, style: str, hook_on: bool, workdir: Path):
    iw, ih, _ = probe(src)
    cx = face_center_x(src, clip["start"], clip["end"], iw)
    ass = build_ass(words, clip["start"], clip["end"], style, clip.get("hook") if hook_on else None)
    ass_name = f"subs_{out.stem}.ass"
    (workdir / ass_name).write_text(ass, encoding="utf-8")
    ass_f = f"ass={ass_name}" + (f":fontsdir={config.FONTS_DIR}" if config.FONTS_DIR else "")
    vf = ",".join([crop_filter(iw, ih, cx), f"scale={config.OUT_W}:{config.OUT_H}:flags=lanczos",
                   ass_f, "format=yuv420p"])
    try:
        run(["ffmpeg", "-y", "-ss", f"{clip['start']:.3f}", "-t", f"{clip['end'] - clip['start']:.3f}",
             "-i", src, "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
             "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out], cwd=workdir)
    finally:
        (workdir / ass_name).unlink(missing_ok=True)
    thumb = out.with_suffix(".jpg")
    run(["ffmpeg", "-y", "-ss", "1", "-i", out, "-frames:v", "1", "-q:v", "3", thumb])
    return thumb


# ----------------------------------------------------------------- orquestração
def process_task(tid: str):
    prog = Progress(tid)
    try:
        t = db.get_task(tid, with_clips=False)
        opts = t["options"]
        wd = config.TASKS_DIR / tid
        wd.mkdir(parents=True, exist_ok=True)
        db.update_task(tid, status="processing", stage="downloading", progress=2, error=None)

        if t["source_type"] == "url":
            src, title = download_url(t["source_url"], wd, prog)
            db.update_task(tid, title=title)
        else:
            src, title = next(wd.glob("source.*")), t.get("title")

        _, _, duration = probe(src)
        min_s, max_s = int(opts.get("min_seconds", 20)), int(opts.get("max_seconds", 60))
        n_clips = int(opts.get("max_clips", 5))

        prog.set("transcribing", 27)
        words = []
        try:
            audio = wd / "audio.mp3"
            extract_audio(src, audio)
            words = transcribe(audio)
        except RuntimeError as e:
            if "does not contain any stream" not in str(e) and "Output file" not in str(e):
                raise  # erro real (ex.: chave recusada); só "sem áudio" cai no modo sem fala

        no_speech = len(words) < 20 or len(words) / max(duration, 1.0) < 0.15
        prog.set("analyzing", 55)
        if no_speech:
            from . import audio_pick
            words = []
            clips = audio_pick.select_clips(src, duration, n_clips, min_s, max_s, title or "Vídeo")
            opts["mode"] = "audio"
            db.update_task(tid, options=json.dumps(opts))
        else:
            clips = select_clips(words, duration, n_clips, min_s, max_s)
        (wd / "transcript.json").write_text(json.dumps(words, ensure_ascii=False))

        (wd / "clips").mkdir(exist_ok=True)
        for i, clip in enumerate(clips, 1):
            prog.set("rendering", 65 + 33 * (i - 1) / len(clips))
            out = wd / "clips" / f"clip_{i}.mp4"
            thumb = render_clip(src, words, clip, out, opts.get("caption_style", "classic"),
                                bool(opts.get("hook_titles", True)), wd)
            db.add_clip(tid, i, clip, out, thumb)
        db.update_task(tid, status="done", stage="done", progress=100)
    except Exception as e:  # noqa: BLE001
        cur = (db.get_task(tid, with_clips=False) or {}).get("stage")
        names = {"downloading": "download do vídeo", "transcribing": "transcrição", "analyzing": "análise por IA",
                 "rendering": "renderização"}
        msg = str(e) or type(e).__name__
        if isinstance(e, httpx.TimeoutException):
            msg = f"tempo esgotado ({type(e).__name__})"
        db.update_task(tid, status="failed", stage="failed",
                       error=(f"Falha na etapa de {names[cur]}: " if cur in names else "") + msg[:850])
