import json
import sqlite3
import time
import uuid
from contextlib import contextmanager

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  title TEXT,
  source_url TEXT,
  source_type TEXT NOT NULL,
  status TEXT NOT NULL,
  stage TEXT,
  progress INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  options TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS clips (
  id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  idx INTEGER NOT NULL,
  start REAL NOT NULL,
  "end" REAL NOT NULL,
  title TEXT,
  hook TEXT,
  reason TEXT,
  scores TEXT NOT NULL DEFAULT '{}',
  score REAL NOT NULL DEFAULT 0,
  video_path TEXT,
  thumb_path TEXT,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_clips_task ON clips(task_id);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS publications (
  id TEXT PRIMARY KEY,
  clip_id TEXT NOT NULL REFERENCES clips(id) ON DELETE CASCADE,
  platform TEXT NOT NULL,
  video_id TEXT,
  url TEXT,
  privacy TEXT,
  publish_at TEXT,
  status TEXT NOT NULL DEFAULT 'STARTING',
  error TEXT,
  updated_at REAL,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pub_clip ON publications(clip_id);
"""


@contextmanager
def conn():
    c = sqlite3.connect(config.DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA foreign_keys=ON")
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init():
    config.TASKS_DIR.mkdir(parents=True, exist_ok=True)
    with conn() as c:
        c.executescript(SCHEMA)
        cols = {r["name"] for r in c.execute("PRAGMA table_info(clips)")}
        if "merged" not in cols:
            c.execute("ALTER TABLE clips ADD COLUMN merged INTEGER NOT NULL DEFAULT 0")
        if "rev" not in cols:
            c.execute("ALTER TABLE clips ADD COLUMN rev INTEGER NOT NULL DEFAULT 0")
        pub_cols = {r["name"] for r in c.execute("PRAGMA table_info(publications)")}
        if "status" not in pub_cols:
            c.execute("ALTER TABLE publications ADD COLUMN status TEXT NOT NULL DEFAULT 'UNKNOWN'")
        if "error" not in pub_cols:
            c.execute("ALTER TABLE publications ADD COLUMN error TEXT")
        if "updated_at" not in pub_cols:
            c.execute("ALTER TABLE publications ADD COLUMN updated_at REAL")


def new_id() -> str:
    return uuid.uuid4().hex[:12]


def create_task(source_type, source_url, options, title=None) -> str:
    tid = new_id()
    now = time.time()
    with conn() as c:
        c.execute(
            "INSERT INTO tasks (id,title,source_url,source_type,status,stage,progress,options,created_at,updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (tid, title, source_url, source_type, "queued", "queued", 0, json.dumps(options), now, now),
        )
    return tid


def update_task(tid, **fields):
    if not fields:
        return
    fields["updated_at"] = time.time()
    cols = ", ".join(f"{k}=?" for k in fields)
    with conn() as c:
        c.execute(f"UPDATE tasks SET {cols} WHERE id=?", (*fields.values(), tid))


def add_clip(tid, idx, clip, video_path, thumb_path, merged=False) -> str:
    cid = new_id()
    with conn() as c:
        c.execute(
            'INSERT INTO clips (id,task_id,idx,start,"end",title,hook,reason,scores,score,video_path,thumb_path,created_at)'
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (cid, tid, idx, clip["start"], clip["end"], clip.get("title"), clip.get("hook"),
             clip.get("reason"), json.dumps(clip.get("scores", {})), clip.get("score", 0),
             str(video_path), str(thumb_path), time.time()),
        )
        if merged:
            c.execute("UPDATE clips SET merged=1 WHERE id=?", (cid,))
    update_task(tid)  # toca updated_at para o stream de eventos
    return cid


def _task_dict(r):
    d = dict(r)
    d["options"] = json.loads(d.get("options") or "{}")
    return d


def _clip_dict(r):
    d = dict(r)
    d["scores"] = json.loads(d.get("scores") or "{}")
    d["merged"] = bool(d.get("merged"))
    v = d.get("rev", 0)
    d["video_url"] = f"/api/clips/{d['id']}/video?v={v}"
    d["thumb_url"] = f"/api/clips/{d['id']}/thumb?v={v}"
    d["download_url"] = f"/api/clips/{d['id']}/video?download=1"
    d.pop("video_path", None)
    d.pop("thumb_path", None)
    return d


def get_task(tid, with_clips=True):
    with conn() as c:
        r = c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if not r:
            return None
        t = _task_dict(r)
        if with_clips:
            rows = c.execute("SELECT * FROM clips WHERE task_id=? ORDER BY score DESC, idx", (tid,)).fetchall()
            t["clips"] = [_clip_dict(x) for x in rows]
            for cl in t["clips"]:
                pubs = c.execute("SELECT platform,video_id,url,privacy,publish_at,status,error,created_at,updated_at FROM publications"
                                 " WHERE clip_id=? ORDER BY created_at", (cl["id"],)).fetchall()
                cl["publications"] = [dict(p) for p in pubs]
        return t


def list_tasks():
    with conn() as c:
        rows = c.execute("SELECT * FROM tasks ORDER BY created_at DESC LIMIT 100").fetchall()
        out = []
        for r in rows:
            t = _task_dict(r)
            n = c.execute("SELECT COUNT(*) FROM clips WHERE task_id=?", (t["id"],)).fetchone()[0]
            t["clip_count"] = n
            out.append(t)
        return out


def get_clip(cid):
    """Linha completa do clipe (inclui caminhos de arquivo; uso interno)."""
    with conn() as c:
        r = c.execute("SELECT * FROM clips WHERE id=?", (cid,)).fetchone()
        return dict(r) if r else None


def update_clip(cid, **fields):
    if "scores" in fields and not isinstance(fields["scores"], str):
        fields["scores"] = json.dumps(fields["scores"])
    cols = ", ".join(f"{k}=?" for k in fields)
    with conn() as c:
        c.execute(f"UPDATE clips SET {cols}, rev=rev+1 WHERE id=?", (*fields.values(), cid))
        tid = c.execute("SELECT task_id FROM clips WHERE id=?", (cid,)).fetchone()
    if tid:
        update_task(tid["task_id"])


def delete_clip(cid) -> bool:
    with conn() as c:
        r = c.execute("SELECT task_id FROM clips WHERE id=?", (cid,)).fetchone()
        cur = c.execute("DELETE FROM clips WHERE id=?", (cid,))
    if r:
        update_task(r["task_id"])
    return cur.rowcount > 0


def kv_get(key):
    with conn() as c:
        r = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(r["value"]) if r else None


def kv_set(key, value):
    with conn() as c:
        c.execute("INSERT INTO kv (key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, json.dumps(value)))


def kv_delete(key):
    with conn() as c:
        c.execute("DELETE FROM kv WHERE key=?", (key,))


def add_publication(clip_id, platform, video_id=None, url=None, privacy=None,
                    publish_at=None, status="STARTING"):
    pid = new_id()
    now = time.time()
    with conn() as c:
        c.execute("INSERT INTO publications (id,clip_id,platform,video_id,url,privacy,publish_at,status,created_at,updated_at)"
                  " VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (pid, clip_id, platform, video_id, url, privacy, publish_at, status, now, now))
        r = c.execute("SELECT task_id FROM clips WHERE id=?", (clip_id,)).fetchone()
    if r:
        update_task(r["task_id"])
    return pid


def update_publication(pid, **fields):
    if not fields:
        return
    fields["updated_at"] = time.time()
    cols = ", ".join(f"{k}=?" for k in fields)
    with conn() as c:
        row = c.execute("SELECT clip_id FROM publications WHERE id=?", (pid,)).fetchone()
        c.execute(f"UPDATE publications SET {cols} WHERE id=?", (*fields.values(), pid))
        task = c.execute("SELECT task_id FROM clips WHERE id=?", (row["clip_id"],)).fetchone() if row else None
    if task:
        update_task(task["task_id"])


def get_clip_paths(cid):
    with conn() as c:
        r = c.execute("SELECT video_path, thumb_path, title FROM clips WHERE id=?", (cid,)).fetchone()
        return dict(r) if r else None


def delete_task(tid) -> bool:
    with conn() as c:
        cur = c.execute("DELETE FROM tasks WHERE id=?", (tid,))
        return cur.rowcount > 0


def requeue_stale():
    """No boot: tarefas em processamento viram 'failed'; as enfileiradas são devolvidas."""
    with conn() as c:
        c.execute("UPDATE tasks SET status='failed', error='Interrompida por reinício do servidor', updated_at=?"
                  " WHERE status='processing'", (time.time(),))
        rows = c.execute("SELECT id FROM tasks WHERE status='queued'").fetchall()
    return [r["id"] for r in rows]
