"""Publicação direta no YouTube (OAuth 2.0 + upload resumível da Data API v3)."""
import re
import secrets
import time
import urllib.parse
from pathlib import Path

import httpx

from . import config, db

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"
SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.readonly"]
KEY = "youtube"
PRIVACY = {"private", "unlisted", "public"}

_states: dict[str, float] = {}


class YouTubeError(RuntimeError):
    pass


def http(timeout=60.0) -> httpx.Client:  # ponto de substituição nos testes
    return httpx.Client(timeout=httpx.Timeout(timeout, connect=20))


def configured() -> bool:
    return bool(config.GOOGLE_CLIENT_ID and config.GOOGLE_CLIENT_SECRET)


def redirect_uri() -> str:
    return f"{config.PUBLIC_URL}/api/youtube/callback"


def _err(r: httpx.Response) -> str:
    try:
        j = r.json()
        e = j.get("error")
        if isinstance(e, dict):
            return e.get("message") or str(e)
        return j.get("error_description") or str(e or j)
    except Exception:  # noqa: BLE001
        return r.text[:300] or f"HTTP {r.status_code}"


def auth_url() -> str:
    if not configured():
        raise YouTubeError("Configure GOOGLE_CLIENT_ID e GOOGLE_CLIENT_SECRET no .env.")
    now = time.time()
    for k in [k for k, t in _states.items() if now - t > 600]:
        _states.pop(k, None)
    state = secrets.token_urlsafe(24)
    _states[state] = now
    q = {"client_id": config.GOOGLE_CLIENT_ID, "redirect_uri": redirect_uri(), "response_type": "code",
         "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent", "state": state,
         "include_granted_scopes": "true"}
    return f"{AUTH_URL}?{urllib.parse.urlencode(q)}"


def _channel_title(c: httpx.Client, access_token: str):
    r = c.get(CHANNELS_URL, params={"part": "snippet", "mine": "true"},
              headers={"Authorization": f"Bearer {access_token}"})
    if r.status_code == 200 and r.json().get("items"):
        return r.json()["items"][0]["snippet"]["title"]
    return None


def handle_callback(code: str, state: str):
    ts = _states.pop(state, None)
    if ts is None or time.time() - ts > 600:
        raise YouTubeError("Estado OAuth inválido ou expirado. Tente conectar de novo.")
    with http() as c:
        r = c.post(TOKEN_URL, data={"code": code, "client_id": config.GOOGLE_CLIENT_ID,
                                    "client_secret": config.GOOGLE_CLIENT_SECRET,
                                    "redirect_uri": redirect_uri(), "grant_type": "authorization_code"})
        if r.status_code != 200:
            raise YouTubeError(f"Falha ao trocar o código: {_err(r)}")
        j = r.json()
        prev = db.kv_get(KEY) or {}
        refresh = j.get("refresh_token") or prev.get("refresh_token")
        if not refresh:
            raise YouTubeError("O Google não devolveu refresh_token. Remova o acesso do app na sua conta Google e conecte de novo.")
        db.kv_set(KEY, {"access_token": j["access_token"], "refresh_token": refresh,
                        "expires_at": time.time() + int(j.get("expires_in", 3600)),
                        "channel": _channel_title(c, j["access_token"])})


def status() -> dict:
    t = db.kv_get(KEY)
    return {"configured": configured(), "connected": bool(t), "channel": (t or {}).get("channel"),
            "redirect_uri": redirect_uri()}


def disconnect():
    t = db.kv_get(KEY)
    if t:
        try:
            with http(15) as c:
                c.post(REVOKE_URL, data={"token": t.get("refresh_token") or t["access_token"]})
        except Exception:  # noqa: BLE001
            pass
    db.kv_delete(KEY)


def _access_token(c: httpx.Client) -> str:
    t = db.kv_get(KEY)
    if not t:
        raise YouTubeError("YouTube não conectado.")
    if t["expires_at"] - 60 > time.time():
        return t["access_token"]
    r = c.post(TOKEN_URL, data={"client_id": config.GOOGLE_CLIENT_ID, "client_secret": config.GOOGLE_CLIENT_SECRET,
                                "refresh_token": t["refresh_token"], "grant_type": "refresh_token"})
    if r.status_code != 200:
        if "invalid_grant" in r.text:
            db.kv_delete(KEY)
            raise YouTubeError("A conexão com o YouTube expirou. Conecte novamente.")
        raise YouTubeError(f"Falha ao renovar o token: {_err(r)}")
    j = r.json()
    t.update(access_token=j["access_token"], expires_at=time.time() + int(j.get("expires_in", 3600)))
    db.kv_set(KEY, t)
    return t["access_token"]


def _chunks(path: Path, size=4 << 20):
    with open(path, "rb") as f:
        while b := f.read(size):
            yield b


def clean_title(s: str) -> str:
    s = re.sub(r"[<>]", "", s or "").strip()
    return s[:100] or "Clipe"


def upload(video: Path, title: str, description: str = "", privacy: str = "private",
           publish_at: str | None = None, tags: list[str] | None = None) -> dict:
    if privacy not in PRIVACY:
        raise YouTubeError("Privacidade inválida.")
    if not video.exists():
        raise YouTubeError("Arquivo do clipe não encontrado.")
    meta = {"snippet": {"title": clean_title(title), "description": re.sub(r"[<>]", "", description or "")[:5000],
                        "categoryId": "22"},
            "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False}}
    if tags:
        meta["snippet"]["tags"] = [t for t in tags if t.strip()][:30]
    if publish_at:  # agendamento exige vídeo privado até o horário
        meta["status"]["privacyStatus"] = "private"
        meta["status"]["publishAt"] = publish_at
    size = video.stat().st_size
    with http(timeout=1800.0) as c:
        token = _access_token(c)
        r = c.post(UPLOAD_URL, params={"uploadType": "resumable", "part": "snippet,status"},
                   headers={"Authorization": f"Bearer {token}", "X-Upload-Content-Type": "video/mp4",
                            "X-Upload-Content-Length": str(size)}, json=meta)
        if r.status_code != 200 or not r.headers.get("Location"):
            raise YouTubeError(f"YouTube recusou o envio: {_err(r)}")
        r = c.put(r.headers["Location"], content=_chunks(video),
                  headers={"Content-Type": "video/mp4", "Content-Length": str(size)})
        if r.status_code not in (200, 201):
            raise YouTubeError(f"Falha no upload: {_err(r)}")
        vid = r.json()["id"]
    return {"video_id": vid, "url": f"https://www.youtube.com/watch?v={vid}",
            "privacy": meta["status"]["privacyStatus"], "publish_at": publish_at}
