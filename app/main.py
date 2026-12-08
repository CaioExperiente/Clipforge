import asyncio
import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import config, db, editor, pipeline, tiktok, youtube

app = FastAPI(title="ClipForge", version="1.0.0")
executor = ThreadPoolExecutor(max_workers=config.WORKERS)
STATIC = Path(__file__).resolve().parent.parent / "static"
ALLOWED_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".mp3", ".wav", ".m4a"}


@app.on_event("startup")
def startup():
    db.init()
    for tid in db.requeue_stale():
        executor.submit(pipeline.process_task, tid)


@app.get("/api/health")
def health():
    return {
        "ok": True,
        "ffmpeg": shutil.which("ffmpeg") is not None,
        "transcription": config.TRANSCRIPTION_PROVIDER,
        "transcription_configured": bool(config.ASSEMBLY_AI_API_KEY) or config.TRANSCRIPTION_PROVIDER == "whisper",
        "llm": f"{config.LLM_PROVIDER}:{config.LLM_MODEL}",
        "caption_styles": list(config.CAPTION_STYLES),
    }


def _clamp(v, lo, hi, default):
    try:
        return min(max(int(v), lo), hi)
    except (TypeError, ValueError):
        return default


@app.post("/api/tasks")
async def create_task(
    url: str = Form(""),
    file: UploadFile | None = File(None),
    max_clips: int = Form(5),
    min_seconds: int = Form(20),
    max_seconds: int = Form(60),
    caption_style: str = Form("classic"),
    hook_titles: bool = Form(True),
):
    url = url.strip()
    has_file = file is not None and bool(file.filename)
    if not url and not has_file:
        raise HTTPException(400, "Informe uma URL ou envie um arquivo.")
    if url and urlparse(url).scheme not in ("http", "https"):
        raise HTTPException(400, "URL inválida.")
    if caption_style not in config.CAPTION_STYLES:
        caption_style = "classic"
    lo = _clamp(min_seconds, 10, 120, 20)
    hi = max(_clamp(max_seconds, 15, 180, 60), lo + 5)
    opts = {"max_clips": _clamp(max_clips, 1, 10, 5), "min_seconds": lo, "max_seconds": hi,
            "caption_style": caption_style, "hook_titles": hook_titles}

    if url:
        tid = db.create_task("url", url, opts, title=url)
    else:
        ext = Path(file.filename).suffix.lower()
        if ext not in ALLOWED_EXT:
            raise HTTPException(400, f"Formato não suportado ({ext or 'sem extensão'}).")
        tid = db.create_task("upload", None, opts, title=file.filename)
        wd = config.TASKS_DIR / tid
        wd.mkdir(parents=True, exist_ok=True)
        size = 0
        with open(wd / f"source{ext}", "wb") as f:
            while chunk := await file.read(1 << 20):
                size += len(chunk)
                if size > config.MAX_UPLOAD_BYTES:
                    f.close()
                    shutil.rmtree(wd, ignore_errors=True)
                    db.delete_task(tid)
                    raise HTTPException(413, "Arquivo maior que o limite configurado.")
                f.write(chunk)
    executor.submit(pipeline.process_task, tid)
    return db.get_task(tid)


@app.get("/api/tasks")
def list_tasks():
    return db.list_tasks()


@app.get("/api/tasks/{tid}")
def get_task(tid: str):
    t = db.get_task(tid)
    if not t:
        raise HTTPException(404, "Tarefa não encontrada.")
    return t


@app.get("/api/tasks/{tid}/events")
async def task_events(tid: str):
    if not db.get_task(tid, with_clips=False):
        raise HTTPException(404, "Tarefa não encontrada.")

    async def gen():
        last = None
        while True:
            t = db.get_task(tid)
            if t is None:
                yield "event: gone\ndata: {}\n\n"
                return
            sig = (t["updated_at"], len(t["clips"]))
            if sig != last:
                last = sig
                yield f"data: {json.dumps(t)}\n\n"
            if t["status"] in ("done", "failed"):
                return
            await asyncio.sleep(1)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.delete("/api/tasks/{tid}")
def delete_task(tid: str):
    if not db.delete_task(tid):
        raise HTTPException(404, "Tarefa não encontrada.")
    shutil.rmtree(config.TASKS_DIR / tid, ignore_errors=True)
    return {"ok": True}


def _safe(path_str: str | None) -> Path:
    if not path_str:
        raise HTTPException(404)
    p = Path(path_str).resolve()
    if config.TASKS_DIR not in p.parents or not p.exists():
        raise HTTPException(404)
    return p


@app.get("/api/clips/{cid}/video")
def clip_video(cid: str, download: int = 0):
    r = db.get_clip_paths(cid)
    if not r:
        raise HTTPException(404)
    name = "".join(ch for ch in (r["title"] or "clipe") if ch.isalnum() or ch in " -_")[:60].strip() or "clipe"
    return FileResponse(_safe(r["video_path"]), media_type="video/mp4",
                        filename=f"{name}.mp4" if download else None)


@app.get("/api/clips/{cid}/thumb")
def clip_thumb(cid: str):
    r = db.get_clip_paths(cid)
    if not r:
        raise HTTPException(404)
    return FileResponse(_safe(r["thumb_path"]), media_type="image/jpeg")


# ------------------------------------------------------------------ editor de cortes
class TrimBody(BaseModel):
    start: float
    end: float


class SplitBody(BaseModel):
    at: float


class MergeBody(BaseModel):
    clip_ids: list[str]


async def _edit(fn, *args):
    try:
        tid = await asyncio.to_thread(fn, *args)
    except editor.EditError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:  # falha do ffmpeg
        raise HTTPException(500, str(e))
    return db.get_task(tid)


@app.post("/api/clips/{cid}/trim")
async def trim_clip(cid: str, body: TrimBody):
    return await _edit(editor.trim, cid, body.start, body.end)


@app.post("/api/clips/{cid}/split")
async def split_clip(cid: str, body: SplitBody):
    return await _edit(editor.split, cid, body.at)


@app.post("/api/tasks/{tid}/merge")
async def merge_clips(tid: str, body: MergeBody):
    if not db.get_task(tid, with_clips=False):
        raise HTTPException(404, "Tarefa não encontrada.")
    return await _edit(editor.merge, tid, body.clip_ids)


@app.delete("/api/clips/{cid}")
async def delete_clip(cid: str):
    return await _edit(editor.remove, cid)


# ---------------------------------------------------------------------------- YouTube
class PublishBody(BaseModel):
    title: str
    description: str = ""
    privacy: str = "private"
    publish_at: str | None = None  # RFC 3339 (UTC), opcional: agenda a publicação


@app.get("/api/youtube/status")
def yt_status():
    return youtube.status()


@app.get("/api/youtube/connect")
def yt_connect():
    try:
        return RedirectResponse(youtube.auth_url())
    except youtube.YouTubeError as e:
        raise HTTPException(400, str(e))


@app.get("/api/youtube/callback")
def yt_callback(code: str = "", state: str = "", error: str = ""):
    if error or not code:
        return RedirectResponse(f"/?youtube=error&msg={error or 'cancelado'}")
    try:
        youtube.handle_callback(code, state)
    except youtube.YouTubeError as e:
        from urllib.parse import quote
        return RedirectResponse(f"/?youtube=error&msg={quote(str(e))}")
    return RedirectResponse("/?youtube=connected")


@app.post("/api/youtube/disconnect")
def yt_disconnect():
    youtube.disconnect()
    return {"ok": True}


@app.post("/api/clips/{cid}/publish/youtube")
async def publish_youtube(cid: str, body: PublishBody):
    clip = db.get_clip(cid)
    if not clip:
        raise HTTPException(404, "Clipe não encontrado.")
    if not youtube.status()["connected"]:
        raise HTTPException(400, "Conecte sua conta do YouTube primeiro.")
    path = _safe(clip["video_path"])
    desc = body.description.strip()
    if clip["end"] - clip["start"] <= 180 and "#shorts" not in desc.lower():
        desc = (desc + "\n\n#Shorts").strip()
    try:
        res = await asyncio.to_thread(youtube.upload, path, body.title, desc, body.privacy, body.publish_at)
    except youtube.YouTubeError as e:
        raise HTTPException(400, str(e))
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Erro de rede ao falar com o YouTube: {e}")
    db.add_publication(cid, "youtube", res["video_id"], res["url"], res["privacy"], res["publish_at"])
    return db.get_task(clip["task_id"])


# ----------------------------------------------------------------------------- TikTok
class TikTokBody(BaseModel):
    title: str = ""
    mode: str = "inbox"            # inbox (rascunhos) | direct (postagem direta)
    privacy: str = "SELF_ONLY"
    allow_comment: bool = False
    allow_duet: bool = False
    allow_stitch: bool = False
    brand_content: bool = False
    brand_organic: bool = False


@app.get("/api/tiktok/status")
def tt_status():
    return tiktok.status()


@app.get("/api/tiktok/connect")
def tt_connect():
    try:
        return RedirectResponse(tiktok.auth_url())
    except tiktok.TikTokError as e:
        raise HTTPException(400, str(e))


@app.get("/api/tiktok/callback")
def tt_callback(code: str = "", state: str = "", error: str = "", error_description: str = ""):
    from urllib.parse import quote
    if error or not code:
        return RedirectResponse(f"/?tiktok=error&msg={quote(error_description or error or 'cancelado')}")
    try:
        tiktok.handle_callback(code, state)
    except tiktok.TikTokError as e:
        return RedirectResponse(f"/?tiktok=error&msg={quote(str(e))}")
    return RedirectResponse("/?tiktok=connected")


@app.post("/api/tiktok/disconnect")
def tt_disconnect():
    tiktok.disconnect()
    return {"ok": True}


@app.get("/api/tiktok/creator")
async def tt_creator():
    if not tiktok.status()["connected"]:
        raise HTTPException(400, "Conecte sua conta do TikTok primeiro.")
    try:
        return await asyncio.to_thread(tiktok.creator_info)
    except tiktok.TikTokError as e:
        raise HTTPException(400, str(e))
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Erro de rede ao falar com o TikTok: {e}")


def _run_tiktok_publication(cid: str, path: Path, body: TikTokBody, duration: float, publication_id: str):
    def save_publish_id(value):
        db.update_publication(publication_id, video_id=value, status="UPLOADING")

    def save_status(value, reason=None):
        db.update_publication(publication_id, status=value, error=reason)

    try:
        res = tiktok.publish(
            path, body.title.strip(), body.mode, body.privacy, body.allow_comment,
            body.allow_duet, body.allow_stitch, body.brand_content, body.brand_organic,
            duration, on_publish_id=save_publish_id, on_status=save_status)
        db.update_publication(publication_id, video_id=res["publish_id"], status=res["status"], error=None)
    except Exception as e:
        db.update_publication(publication_id, status="FAILED", error=str(e))


@app.post("/api/clips/{cid}/publish/tiktok")
async def publish_tiktok(cid: str, body: TikTokBody):
    clip = db.get_clip(cid)
    if not clip:
        raise HTTPException(404, "Clipe não encontrado.")
    if not tiktok.status()["connected"]:
        raise HTTPException(400, "Conecte sua conta do TikTok primeiro.")
    path = _safe(clip["video_path"])
    try:
        duration = (await asyncio.to_thread(pipeline.probe, path))[2]
        publication_id = db.add_publication(
            cid, "tiktok", None, None, "inbox" if body.mode == "inbox" else body.privacy,
            status="STARTING")
        executor.submit(_run_tiktok_publication, cid, path, body, duration, publication_id)
    except tiktok.TikTokError as e:
        raise HTTPException(400, str(e))
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Erro de rede ao falar com o TikTok: {e}")
    return db.get_task(clip["task_id"])


app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")
