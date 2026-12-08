"""Editor de cortes: ajustar limites, dividir e juntar clipes (sempre re-renderizando do vídeo original)."""
import json
import threading
from pathlib import Path

from . import config, db, pipeline

MIN_LEN, MAX_LEN, MAX_MERGE = 3.0, 180.0, 300.0
_lock = threading.Lock()  # um render de edição por vez (ffmpeg é pesado)


class EditError(ValueError):
    pass


def _ctx(clip_id):
    clip = db.get_clip(clip_id)
    if not clip:
        raise EditError("Clipe não encontrado.")
    task = db.get_task(clip["task_id"], with_clips=False)
    wd = config.TASKS_DIR / task["id"]
    srcs = sorted(wd.glob("source.*"))
    tr = wd / "transcript.json"
    if not srcs or not tr.exists():
        raise EditError("Arquivos do vídeo original não estão mais disponíveis.")
    words = json.loads(tr.read_text())
    return clip, task, wd, srcs[0], words


def _drop_files(clip):
    for k in ("video_path", "thumb_path"):
        if clip.get(k):
            Path(clip[k]).unlink(missing_ok=True)


def _render(task, wd, src, words, start, end, title, hook):
    opts = task["options"]
    out = wd / "clips" / f"c_{db.new_id()}.mp4"
    out.parent.mkdir(exist_ok=True)
    thumb = pipeline.render_clip(src, words, {"start": start, "end": end, "hook": hook}, out,
                                 opts.get("caption_style", "classic"), bool(opts.get("hook_titles", True)), wd)
    return out, thumb


def _check_range(start, end, duration):
    if start < 0:
        raise EditError("O início não pode ser negativo.")
    if end > duration + 0.01:
        raise EditError(f"O fim excede a duração do vídeo original ({duration:.1f}s).")
    if end - start < MIN_LEN:
        raise EditError(f"O clipe precisa ter pelo menos {MIN_LEN:.0f}s.")
    if end - start > MAX_LEN:
        raise EditError(f"O clipe pode ter no máximo {MAX_LEN:.0f}s.")


def trim(clip_id, start, end):
    with _lock:
        clip, task, wd, src, words = _ctx(clip_id)
        if clip["merged"]:
            raise EditError("Clipes unidos não podem ser cortados; edite os originais e una de novo.")
        _, _, duration = pipeline.probe(src)
        start, end = round(float(start), 2), round(float(end), 2)
        _check_range(start, end, duration)
        out, thumb = _render(task, wd, src, words, start, end, clip["title"], clip["hook"])
        _drop_files(clip)
        db.update_clip(clip_id, start=start, end=end, video_path=str(out), thumb_path=str(thumb))
    return task["id"]


def split(clip_id, at):
    """Divide em dois clipes no instante `at` (segundos do vídeo original)."""
    with _lock:
        clip, task, wd, src, words = _ctx(clip_id)
        if clip["merged"]:
            raise EditError("Clipes unidos não podem ser divididos.")
        at = round(float(at), 2)
        if at - clip["start"] < MIN_LEN or clip["end"] - at < MIN_LEN:
            raise EditError(f"Cada parte precisa ter pelo menos {MIN_LEN:.0f}s.")
        scores = json.loads(clip["scores"] or "{}")
        parts = [(clip["start"], at, clip["title"], clip["hook"]),
                 (at, clip["end"], f"{clip['title']} (parte 2)", "")]
        new = []
        try:
            for s, e, title, hook in parts:
                new.append((s, e, title, hook, *_render(task, wd, src, words, s, e, title, hook)))
        except Exception:
            for *_, out, thumb in new:
                Path(out).unlink(missing_ok=True)
                Path(thumb).unlink(missing_ok=True)
            raise
        _drop_files(clip)
        db.delete_clip(clip_id)
        for i, (s, e, title, hook, out, thumb) in enumerate(new):
            db.add_clip(task["id"], clip["idx"] * 10 + i,
                        {"start": s, "end": e, "title": title, "hook": hook, "reason": clip["reason"],
                         "scores": scores, "score": clip["score"]}, out, thumb)
    return task["id"]


def merge(task_id, clip_ids):
    """Une 2+ clipes da mesma tarefa, em ordem cronológica, num novo clipe (originais são mantidos)."""
    if len(set(clip_ids)) < 2:
        raise EditError("Selecione pelo menos 2 clipes.")
    with _lock:
        clips = []
        for cid in dict.fromkeys(clip_ids):
            c = db.get_clip(cid)
            if not c or c["task_id"] != task_id:
                raise EditError("Os clipes precisam ser do mesmo projeto.")
            clips.append(c)
        clips.sort(key=lambda c: (c["start"], c["idx"]))
        total = sum(c["end"] - c["start"] for c in clips)
        if total > MAX_MERGE:
            raise EditError(f"Duração total ({total:.0f}s) acima do limite de {MAX_MERGE:.0f}s.")
        task = db.get_task(task_id, with_clips=False)
        wd = config.TASKS_DIR / task_id
        out = wd / "clips" / f"c_{db.new_id()}.mp4"
        out.parent.mkdir(exist_ok=True)
        n = len(clips)
        graph = "".join(f"[{i}:v][{i}:a]" for i in range(n)) + f"concat=n={n}:v=1:a=1[v][a]"
        cmd = ["ffmpeg", "-y"]
        for c in clips:
            cmd += ["-i", c["video_path"]]
        cmd += ["-filter_complex", graph, "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "21", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out]
        pipeline.run(cmd)
        thumb = out.with_suffix(".jpg")
        pipeline.run(["ffmpeg", "-y", "-ss", "1", "-i", out, "-frames:v", "1", "-q:v", "3", thumb])
        scores = {k: round(sum(json.loads(c["scores"] or "{}").get(k, 0) for c in clips) / n, 1)
                  for k in ("hook", "engagement", "value", "shareability")}
        db.add_clip(task_id, 900 + n,
                    {"start": clips[0]["start"], "end": clips[-1]["end"],
                     "title": f"{clips[0]['title']} (+{n - 1})", "hook": clips[0]["hook"],
                     "reason": f"União de {n} clipes.", "scores": scores,
                     "score": round(sum(c["score"] for c in clips) / n, 1)}, out, thumb, merged=True)
    return task_id


def remove(clip_id):
    clip = db.get_clip(clip_id)
    if not clip:
        raise EditError("Clipe não encontrado.")
    _drop_files(clip)
    db.delete_clip(clip_id)
    return clip["task_id"]
