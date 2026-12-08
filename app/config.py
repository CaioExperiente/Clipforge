import os
from pathlib import Path

def _env(name, default=""):
    return os.getenv(name, default).strip()

DATA_DIR = Path(_env("DATA_DIR", "./data")).resolve()
TASKS_DIR = DATA_DIR / "tasks"
DB_PATH = DATA_DIR / "clipforge.db"

TRANSCRIPTION_PROVIDER = _env("TRANSCRIPTION_PROVIDER", "assemblyai").lower()
ASSEMBLY_AI_API_KEY = _env("ASSEMBLY_AI_API_KEY")
WHISPER_MODEL = _env("WHISPER_MODEL", "small")
TRANSCRIPTION_LANGUAGE = _env("TRANSCRIPTION_LANGUAGE")

LLM_PROVIDER = _env("LLM_PROVIDER", "anthropic").lower()
LLM_MODEL = _env("LLM_MODEL", "claude-sonnet-4-6")
ANTHROPIC_API_KEY = _env("ANTHROPIC_API_KEY")
OPENAI_API_KEY = _env("OPENAI_API_KEY")
OPENAI_BASE_URL = _env("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")

LLM_TIMEOUT = int(_env("LLM_TIMEOUT_SECONDS", "600") or 600)
# Esforço de raciocínio (APIs compatíveis com OpenAI). No Gemini, "low" reduz muito a demora.
LLM_REASONING_EFFORT = _env("LLM_REASONING_EFFORT") or (
    "low" if "generativelanguage.googleapis.com" in OPENAI_BASE_URL else "")

WORKERS = int(_env("WORKERS", "1") or 1)
MAX_UPLOAD_BYTES = int(_env("MAX_UPLOAD_BYTES", "4000000000") or 4000000000)
CAPTION_FONT = _env("CAPTION_FONT", "DejaVu Sans")
FONTS_DIR = _env("FONTS_DIR")

GOOGLE_CLIENT_ID = _env("GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET = _env("GOOGLE_CLIENT_SECRET")
PUBLIC_URL = _env("PUBLIC_URL", "http://localhost:8000").rstrip("/")
TIKTOK_CLIENT_KEY = _env("TIKTOK_CLIENT_KEY")
TIKTOK_CLIENT_SECRET = _env("TIKTOK_CLIENT_SECRET")

OUT_W, OUT_H = 1080, 1920

# Estilos de legenda (cores ASS em BGR: &HBBGGRR&)
CAPTION_STYLES = {
    "classic": {"size": 82, "bold": 1, "outline": 6, "shadow": 2, "words": 3,
                "highlight": "&H00E5FF&", "uppercase": True, "marginv": 520},
    "bold":    {"size": 96, "bold": 1, "outline": 8, "shadow": 0, "words": 2,
                "highlight": "&H3CFF3C&", "uppercase": True, "marginv": 520},
    "minimal": {"size": 64, "bold": 0, "outline": 3, "shadow": 1, "words": 5,
                "highlight": "&HFFFFFF&", "uppercase": False, "marginv": 380},
}
