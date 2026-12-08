"""Publicação no TikTok: Login Kit (OAuth v2) + Content Posting API.

Dois modos:
  inbox  -> envia o vídeo aos rascunhos do TikTok; o usuário finaliza no app (escopo video.upload)
  direct -> posta direto (escopo video.publish; sem auditoria do TikTok o post fica privado)
"""
import secrets
import time
import urllib.parse
from pathlib import Path

import httpx

from . import config, db

AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
API = "https://open.tiktokapis.com"
TOKEN_URL = f"{API}/v2/oauth/token/"
REVOKE_URL = f"{API}/v2/oauth/revoke/"
USER_URL = f"{API}/v2/user/info/"
CREATOR_URL = f"{API}/v2/post/publish/creator_info/query/"
INIT_DIRECT = f"{API}/v2/post/publish/video/init/"
INIT_INBOX = f"{API}/v2/post/publish/inbox/video/init/"
STATUS_URL = f"{API}/v2/post/publish/status/fetch/"
SCOPES = "user.info.basic,video.upload,video.publish"
KEY = "tiktok"
MB = 1 << 20

ERRORS = {
    "unaudited_client_can_only_post_to_private_accounts":
        "O app ainda não foi auditado pelo TikTok: ele só posta em contas privadas e com visibilidade "
        "'Só eu'. Deixe a conta privada para testar ou use o modo 'rascunhos'.",
    "scope_not_authorized": "Permissão não concedida. Desconecte e conecte o TikTok de novo, aceitando todas as permissões.",
    "access_token_invalid": "A conexão com o TikTok expirou. Conecte novamente.",
    "spam_risk_too_many_posts": "Limite diário de posts do TikTok atingido para esta conta.",
    "spam_risk_user_banned_from_posting": "O TikTok bloqueou novos posts desta conta.",
    "reached_active_user_cap": "Limite diário de usuários do app (não auditado) atingido.",
    "privacy_level_option_mismatch": "A visibilidade escolhida não está disponível para esta conta.",
    "invalid_file_upload": "O TikTok recusou o arquivo de vídeo.",
}

_states: dict[str, float] = {}


class TikTokError(RuntimeError):
    pass


def http(timeout=60.0) -> httpx.Client:  # ponto de substituição nos testes
    return httpx.Client(timeout=httpx.Timeout(timeout, connect=20))


def configured() -> bool:
    return bool(config.TIKTOK_CLIENT_KEY and config.TIKTOK_CLIENT_SECRET)


def redirect_uri() -> str:
    return f"{config.PUBLIC_URL}/api/tiktok/callback"


def _check(r: httpx.Response) -> dict:
    try:
        j = r.json()
    except Exception:  # noqa: BLE001
        raise TikTokError(f"TikTok respondeu {r.status_code}: {r.text[:200]}")
    err = j.get("error")
    if isinstance(err, dict):  # API de conteúdo: {"error": {"code": "ok"|..., "message": ...}}
        code = err.get("code")
        if code and code != "ok":
            raise TikTokError(ERRORS.get(code) or f"{code}: {err.get('message', '')}")
    elif err:  # endpoints OAuth: {"error": "...", "error_description": "..."}
        raise TikTokError(f"{err}: {j.get('error_description', '')}")
    if r.status_code >= 400:
        raise TikTokError(f"TikTok respondeu {r.status_code}: {str(j)[:200]}")
    return j


# ------------------------------------------------------------------------------ OAuth
def auth_url() -> str:
    if not configured():
        raise TikTokError("Configure TIKTOK_CLIENT_KEY e TIKTOK_CLIENT_SECRET no .env.")
    now = time.time()
    for k in [k for k, t in _states.items() if now - t > 600]:
        _states.pop(k, None)
    state = secrets.token_urlsafe(24)
    _states[state] = now
    q = {"client_key": config.TIKTOK_CLIENT_KEY, "scope": SCOPES, "response_type": "code",
         "redirect_uri": redirect_uri(), "state": state}
    return f"{AUTH_URL}?{urllib.parse.urlencode(q)}"


def _store(j: dict, prev: dict | None = None) -> dict:
    now = time.time()
    t = dict(prev or {})
    t.update(access_token=j["access_token"], refresh_token=j.get("refresh_token") or t.get("refresh_token"),
             expires_at=now + int(j.get("expires_in", 86400)),
             refresh_expires_at=now + int(j.get("refresh_expires_in", 31536000)),
             open_id=j.get("open_id") or t.get("open_id"))
    db.kv_set(KEY, t)
    return t


def handle_callback(code: str, state: str):
    ts = _states.pop(state, None)
    if ts is None or time.time() - ts > 600:
        raise TikTokError("Estado OAuth inválido ou expirado. Tente conectar de novo.")
    with http() as c:
        r = c.post(TOKEN_URL, data={"client_key": config.TIKTOK_CLIENT_KEY, "client_secret": config.TIKTOK_CLIENT_SECRET,
                                    "code": code, "grant_type": "authorization_code",
                                    "redirect_uri": redirect_uri()},
                   headers={"Content-Type": "application/x-www-form-urlencoded"})
        j = _check(r)
        if not j.get("refresh_token"):
            raise TikTokError("O TikTok não devolveu refresh_token.")
        t = _store(j)
        try:
            u = c.get(USER_URL, params={"fields": "display_name"},
                      headers={"Authorization": f"Bearer {t['access_token']}"})
            t["nickname"] = (u.json().get("data") or {}).get("user", {}).get("display_name")
        except Exception:  # noqa: BLE001
            t["nickname"] = None
        db.kv_set(KEY, t)


def status() -> dict:
    t = db.kv_get(KEY)
    return {"configured": configured(), "connected": bool(t), "nickname": (t or {}).get("nickname"),
            "redirect_uri": redirect_uri()}


def disconnect():
    t = db.kv_get(KEY)
    if t:
        try:
            with http(15) as c:
                c.post(REVOKE_URL, data={"client_key": config.TIKTOK_CLIENT_KEY,
                                         "client_secret": config.TIKTOK_CLIENT_SECRET, "token": t["access_token"]})
        except Exception:  # noqa: BLE001
            pass
    db.kv_delete(KEY)


def _access_token(c: httpx.Client) -> str:
    t = db.kv_get(KEY)
    if not t:
        raise TikTokError("TikTok não conectado.")
    if t["expires_at"] - 120 > time.time():
        return t["access_token"]
    r = c.post(TOKEN_URL, data={"client_key": config.TIKTOK_CLIENT_KEY, "client_secret": config.TIKTOK_CLIENT_SECRET,
                                "grant_type": "refresh_token", "refresh_token": t["refresh_token"]},
               headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        j = _check(r)
    except TikTokError as e:
        if "invalid" in str(e).lower():
            db.kv_delete(KEY)
            raise TikTokError("A conexão com o TikTok expirou. Conecte novamente.")
        raise
    return _store(j, t)["access_token"]


# ------------------------------------------------------------------------------- posts
def creator_info() -> dict:
    with http() as c:
        token = _access_token(c)
        j = _check(c.post(CREATOR_URL, headers={"Authorization": f"Bearer {token}"}, json={}))
    d = j.get("data") or {}
    return {"nickname": d.get("creator_nickname"), "privacy_level_options": d.get("privacy_level_options") or [],
            "max_video_post_duration_sec": d.get("max_video_post_duration_sec"),
            "comment_disabled": bool(d.get("comment_disabled")), "duet_disabled": bool(d.get("duet_disabled")),
            "stitch_disabled": bool(d.get("stitch_disabled"))}


def plan_chunks(size: int):
    """(chunk_size, total_chunk_count). Até 64 MB vai em um bloco; acima, blocos de 32 MB e o último absorve o resto."""
    if size <= 64 * MB:
        return size, 1
    chunk = 32 * MB
    return chunk, size // chunk


def chunk_ranges(size: int, chunk: int, n: int):
    out, start = [], 0
    for i in range(n):
        end = size - 1 if i == n - 1 else start + chunk - 1
        out.append((start, end))
        start = end + 1
    return out


def _upload(c: httpx.Client, url: str, path: Path, size: int, chunk: int, n: int):
    with open(path, "rb") as f:
        for s, e in chunk_ranges(size, chunk, n):
            f.seek(s)
            data = f.read(e - s + 1)
            r = c.put(url, content=data, headers={"Content-Type": "video/mp4", "Content-Length": str(len(data)),
                                                  "Content-Range": f"bytes {s}-{e}/{size}"})
            if r.status_code not in (200, 201, 206):
                raise TikTokError(f"Falha no upload ({r.status_code}): {r.text[:200]}")


def fetch_status(c: httpx.Client, token: str, publish_id: str) -> dict:
    """Consulta o estado real da publicação no TikTok."""
    j = _check(c.post(STATUS_URL, headers={"Authorization": f"Bearer {token}"},
                      json={"publish_id": publish_id}))
    return j.get("data") or {}


def _poll(c: httpx.Client, token: str, publish_id: str, on_status=None,
          interval=3.0, max_wait=30 * 60) -> str:
    """Aguarda confirmação; timeout nunca é tratado como sucesso."""
    end = time.monotonic() + max_wait
    last = None
    while time.monotonic() < end:
        d = fetch_status(c, token, publish_id)
        st = d.get("status") or "PROCESSING_UPLOAD"
        if st != last:
            last = st
            if on_status:
                on_status(st, d.get("fail_reason"))
        if st == "FAILED":
            raise TikTokError(f"O TikTok recusou o vídeo: {d.get('fail_reason') or 'motivo não informado'}")
        if st in ("PUBLISH_COMPLETE", "SEND_TO_USER_INBOX"):
            return st
        time.sleep(interval)
    raise TikTokError("Tempo limite aguardando a confirmação do TikTok. A publicação continua registrada para consulta.")


def publish(video: Path, title: str, mode: str = "inbox", privacy: str = "SELF_ONLY", allow_comment=False,
            allow_duet=False, allow_stitch=False, brand_content=False, brand_organic=False,
            duration: float | None = None, on_publish_id=None, on_status=None) -> dict:
    if mode not in ("inbox", "direct"):
        raise TikTokError("Modo inválido.")
    if not video.exists():
        raise TikTokError("Arquivo do clipe não encontrado.")
    size = video.stat().st_size
    chunk, n = plan_chunks(size)
    src = {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk, "total_chunk_count": n}
    with http(1800.0) as c:
        token = _access_token(c)
        auth = {"Authorization": f"Bearer {token}"}
        if mode == "direct":
            info = creator_info()
            if privacy not in info["privacy_level_options"]:
                raise TikTokError("Essa visibilidade não está disponível para a sua conta: "
                                  + ", ".join(info["privacy_level_options"] or ["nenhuma"]))
            mx = info.get("max_video_post_duration_sec")
            if duration and mx and duration > mx:
                raise TikTokError(f"O clipe ({duration:.0f}s) passa do limite do TikTok para sua conta ({mx}s).")
            if brand_content and privacy == "SELF_ONLY":
                raise TikTokError("Conteúdo de marca (parceria paga) não pode ser privado.")
            post = {"title": title[:2200], "privacy_level": privacy, "disable_comment": not allow_comment,
                    "disable_duet": not allow_duet, "disable_stitch": not allow_stitch}
            if brand_content or brand_organic:
                post["brand_content_toggle"] = bool(brand_content)
                post["brand_organic_toggle"] = bool(brand_organic)
            body, url = {"post_info": post, "source_info": src}, INIT_DIRECT
        else:
            body, url = {"source_info": src}, INIT_INBOX
        d = _check(c.post(url, headers=auth, json=body)).get("data") or {}
        if not d.get("publish_id") or not d.get("upload_url"):
            raise TikTokError("O TikTok não devolveu o endereço de upload.")
        if on_publish_id:
            on_publish_id(d["publish_id"])
        _upload(c, d["upload_url"], video, size, chunk, n)
        if on_status:
            on_status("PROCESSING_UPLOAD", None)
        st = _poll(c, token, d["publish_id"], on_status=on_status)
    return {"publish_id": d["publish_id"], "status": st, "mode": mode, "privacy": "inbox" if mode == "inbox" else privacy}
