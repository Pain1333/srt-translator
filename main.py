import io
import os
import re
import json
import uuid
import time
import copy
import hashlib
import logging
import asyncio
import ipaddress
import contextlib
import tempfile
import unicodedata
import pysubs2
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from hmac import compare_digest
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote
from xml.sax.saxutils import escape as xml_escape

import sentry_sdk
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.logging import LoggingIntegration

from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request, Cookie
from fastapi.responses import HTMLResponse, StreamingResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from openai import AsyncOpenAI

from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from yookassa import Payment, Configuration

from database import init_db, get_db

# ============================================================
# .env + env helpers
# ============================================================
def _load_dotenv_file(path=".env"):
    try:
        if not os.path.exists(path):
            return
        with open(path, encoding="utf-8") as _f:
            for _line in _f:
                _line = _line.strip()
                if not _line or _line.startswith("#") or "=" not in _line:
                    continue
                _k, _v = _line.split("=", 1)
                _k, _v = _k.strip(), _v.strip().strip('"').strip("'")
                if _k and _v and os.environ.get(_k) in ("", None):
                    os.environ[_k] = _v
    except Exception:
        pass


_load_dotenv_file()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
log = logging.getLogger("app")


def _clean_env(name: str, default: str = "") -> str:
    v = os.getenv(name)
    if v is None:
        return default
    v = v.strip().strip('"').strip("'").strip()
    return v or default


# ============================================================
# Templates stubs (создаются только если файла нет)
# ============================================================
os.makedirs("templates", exist_ok=True)
os.makedirs("static", exist_ok=True)

_STUB_BASE = """<!DOCTYPE html>
<html lang="ru"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{% block title %}Переводчик{% endblock %}</title>
<style>
:root{--bg:#f5f7fb;--card:#fff;--text:#1b2430;--muted:#6b7785;--accent:#2563eb;--border:#e3e8ef}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,sans-serif;background:var(--bg);color:var(--text);line-height:1.6;padding:16px}
.wrap{max-width:760px;margin:0 auto}
header{padding:24px 0;text-align:center}
header h1{font-size:24px;margin-bottom:8px}
header p{color:var(--muted);font-size:15px}
.card{background:var(--card);border:1px solid var(--border);border-radius:16px;padding:22px;margin-top:16px}
input,select,textarea{width:100%;padding:12px 14px;font-size:15px;border:1px solid var(--border);border-radius:10px;margin-top:8px;font-family:inherit;background:#fff}
button{width:100%;padding:14px;font-size:16px;font-weight:700;color:#fff;background:var(--accent);border:none;border-radius:12px;cursor:pointer;margin-top:18px}
button:disabled{opacity:.5;cursor:not-allowed}
#progress{margin-top:12px;font-size:13px;color:var(--muted);text-align:center}
footer{text-align:center;padding:20px 0;color:var(--muted);font-size:13px}
footer a{color:var(--muted);text-decoration:none}
footer a:hover{color:var(--accent)}
</style></head>
<body><div class="wrap">{% block content %}{% endblock %}
<footer><a href="/info">Информация</a></footer>
</div>{% block scripts %}{% endblock %}</body></html>"""

_STUB_INFO = """{% extends "base.html" %}
{% block title %}Информация{% endblock %}
{% block content %}
<header><h1>Информация</h1><p>Контактные данные владельца сервиса</p></header>
<div class="card">
<p style="margin-bottom:12px"><strong>Email:</strong> <a href="mailto:Super-megapuper@yandex.ru" style="color:var(--accent);word-break:break-all">Super-megapuper@yandex.ru</a></p>
<p><strong>ИНН:</strong> 246011631514</p>
</div>
{% endblock %}"""

_STUB_INDEX = """{% extends "base.html" %}
{% block title %}Переводчик субтитров{% endblock %}
{% block content %}
<header><h1>Переводчик субтитров</h1><p>SRT, ASS/SSA, VTT, SUB, LRC</p></header>
<div class="card">
<p style="font-size:14px"><strong>Услуга:</strong> онлайн-перевод субтитров и текста, распознавание речи из видео/аудио.</p>
<p style="font-size:15px;font-weight:700;margin-top:8px">Подписка «Безлимит на 30 дней» — 299 ₽</p>
</div>
<div class="card">
<form id="form" enctype="multipart/form-data">
<input type="file" name="files" id="file" accept=".srt,.ass,.ssa,.vtt,.sub,.lrc" multiple required>
<select name="target_lang" id="lang">
{% for code, name in languages.items() %}<option value="{{ code }}" {% if code=='en' %}selected{% endif %}>{{ name }}</option>{% endfor %}
</select>
<select name="engine" id="engine">
<option value="yandexgpt">YandexGPT</option>
<option value="gigachat">GigaChat</option>
<option value="hybrid">Гибрид</option>
</select>
<select name="output_format" id="output_format">
<option value="original">Как в оригинале</option>
<option value="txt">Только текст</option>
</select>
<button type="submit" id="btn">Перевести</button>
</form>
<div id="progress"></div>
</div>
{% endblock %}"""

_STUB_TRANSLATE = """{% extends "base.html" %}
{% block title %}{{ page.title }}{% endblock %}
{% block content %}
<header><h1>{{ page.h1 }}</h1><p>{{ page.lead }}</p></header>
<div class="card"><p style="font-size:14px;color:var(--muted)">{{ page.intro }}</p></div>
<div class="card">
<form id="form" enctype="multipart/form-data">
<input type="file" name="files" id="file" accept="{{ page.format_ext }}" multiple required>
<select name="target_lang" id="lang">
{% for code, name in languages.items() %}<option value="{{ code }}" {% if code=='en' %}selected{% endif %}>{{ name }}</option>{% endfor %}
</select>
<select name="engine" id="engine">
<option value="yandexgpt">YandexGPT</option>
<option value="gigachat">GigaChat</option>
<option value="hybrid">Гибрид</option>
</select>
<select name="output_format" id="output_format">
<option value="original">Как в оригинале</option>
<option value="txt">Только текст</option>
</select>
<button type="submit" id="btn">Перевести</button>
</form>
</div>
{% endblock %}"""

_STUB_SUCCESS = """<!DOCTYPE html><html><head><meta charset="UTF-8"><title>Оплата</title>
<style>body{font-family:sans-serif;text-align:center;padding:40px}</style></head>
<body><h1>{% if unlimited %}Подписка активирована!{% else %}Оплата обрабатывается{% endif %}</h1>
<p><a href="/">Вернуться к переводчику</a></p></body></html>"""

for _path, _content in [
    ("templates/base.html", _STUB_BASE),
    ("templates/info.html", _STUB_INFO),
    ("templates/index.html", _STUB_INDEX),
    ("templates/translate_format.html", _STUB_TRANSLATE),
    ("templates/success.html", _STUB_SUCCESS),
]:
    if not os.path.exists(_path):
        with open(_path, "w", encoding="utf-8") as _f:
            _f.write(_content)
        log.warning("Created STUB %s", _path)

# ============================================================
# Regexes
# ============================================================
ASS_TAG_RE = re.compile(r"\{\\[^}]*\}")
BRACE_RE = re.compile(r"\{[^}]*\}")
ASS_SECTION_RE = re.compile(r"^\[([A-Za-z0-9+]+)\]$")
_UNTRANSLATED_WHITELIST_RE = re.compile(
    r"\b(?:Wi-?Fi|COVID|iPhone|iPad|Android|URL|HTTP|HTTPS|API|PDF|USB|HTML|CSS|JS|SEO|GPS|VPN|OK|DVD|TV|PC|ID|IT)\b",
    re.I,
)
_SRT_TS_DOT_RE = re.compile(r"(\d{2}:\d{2}:\d{2})\.(\d{3})")
_SPEAKER_PREFIX_RE = re.compile(r"^([A-ZА-ЯЁ][A-ZА-ЯЁ0-9 _\-]{1,30}):\s*(.+)$")
_SPEAKER_BRACKET_RE = re.compile(r"^\[([A-ZА-ЯЁ][A-ZА-ЯЁ0-9 _\-]{1,30})\]\s*(.+)$")

# ============================================================
# Sentry
# ============================================================
SENTRY_DSN = _clean_env("SENTRY_DSN")
if SENTRY_DSN:
    sentry_sdk.init(
        dsn=SENTRY_DSN,
        integrations=[FastApiIntegration(), LoggingIntegration(level=logging.INFO, event_level=logging.ERROR)],
        traces_sample_rate=0.1,
        profiles_sample_rate=0.0,
        environment=_clean_env("ENV", "production"),
        send_default_pii=False,
    )

# ============================================================
# Config
# ============================================================
SHOP_ID = _clean_env("YOOKASSA_SHOP_ID")
SECRET_KEY = _clean_env("YOOKASSA_SECRET_KEY")
YOOKASSA_WEBHOOK_SECRET = _clean_env("YOOKASSA_WEBHOOK_SECRET")
BASE_URL = _clean_env("BASE_URL", "http://localhost:8000").rstrip("/")
PAYMENTS_ENABLED = bool(SHOP_ID and SECRET_KEY)
IS_HTTPS = BASE_URL.startswith("https://")

if PAYMENTS_ENABLED:
    Configuration.account_id = SHOP_ID
    Configuration.secret_key = SECRET_KEY

# ============================================================
# YandexGPT (OpenAI-compatible endpoint)
# ============================================================
YC_API_KEY = _clean_env("YC_API_KEY")
YC_FOLDER_ID = _clean_env("YC_FOLDER_ID")
_raw_yc_model = _clean_env("YC_MODEL", "yandexgpt-lite")
if "alice" in _raw_yc_model.lower() and _clean_env("ALLOW_ALICE", "0") != "1":
    log.warning("YC_MODEL=%s is slow; using yandexgpt-lite (set ALLOW_ALICE=1 to keep Alice).", _raw_yc_model)
    YC_MODEL = "yandexgpt-lite"
else:
    YC_MODEL = _raw_yc_model

log.info(
    "YandexGPT env: key_len=%d key_prefix=%r folder=%r model=%r",
    len(YC_API_KEY), YC_API_KEY[:4], YC_FOLDER_ID, YC_MODEL,
)

yandexgpt_client = None
if YC_API_KEY and YC_FOLDER_ID:
    yandexgpt_client = AsyncOpenAI(
        api_key=YC_API_KEY,
        base_url=_clean_env("YC_BASE_URL", "https://ai.api.cloud.yandex.net/v1"),
        timeout=60.0,
        max_retries=0,
    )
else:
    log.warning("YandexGPT not configured: YC_API_KEY or YC_FOLDER_ID missing")


def _yc_model_uri() -> str:
    if YC_MODEL.startswith("gpt://"):
        return YC_MODEL
    if YC_FOLDER_ID:
        return f"gpt://{YC_FOLDER_ID}/{YC_MODEL}"
    return YC_MODEL


# ============================================================
# Cloud.ru (GigaChat)
# ============================================================
CLOUDRU_BASE_URL = _clean_env("CLOUDRU_BASE_URL", "https://foundation-models.api.cloud.ru/v1").rstrip("/")
CLOUDRU_API_KEY = _clean_env("CLOUDRU_API_KEY")
GIGACHAT_MODEL = _clean_env("GIGACHAT_MODEL", "GigaChat/GigaChat-4-708B-A41")
GIGACHAT_CONTEXT = int(_clean_env("GIGACHAT_CONTEXT", "3"))
GIGACHAT_SORT = _clean_env("GIGACHAT_SORT", "price")

cloudru_client = None
if CLOUDRU_API_KEY:
    cloudru_client = AsyncOpenAI(
        api_key=CLOUDRU_API_KEY,
        base_url=CLOUDRU_BASE_URL,
        timeout=45.0,
        max_retries=0,
    )
    log.info("GigaChat client: model=%s url=%s", GIGACHAT_MODEL, CLOUDRU_BASE_URL)

_gigachat_ok = True

# ============================================================
# Limits & tuning
# ============================================================
FREE_TRIALS = 3
UNLIMITED_DAYS = 30
PRICE_RUB = "299.00"
MAX_FILES_PER_REQUEST = 5
MAX_FILE_SIZE = 5 * 1024 * 1024
MAX_TOTAL_SIZE = 20 * 1024 * 1024
MAX_CONTENT_LENGTH = MAX_TOTAL_SIZE + 5 * 1024 * 1024
MAX_EDITS_SIZE = 2 * 1024 * 1024
ZIP_MAX_SIZE = 50 * 1024 * 1024
MAX_VIDEO_SIZE = 100 * 1024 * 1024
TASK_TTL = 600
MAX_TASKS = 3
MAX_INPUT_LINES = 3000
MAX_TRANSLATE_CALLS_PER_FILE = 1500
CACHE_TTL_DAYS = 60
_PAYMENT_LOCK_TTL = 300

# Скорость:
YANDEX_BATCH_SIZE = max(1, int(_clean_env("YANDEX_BATCH_SIZE", "20")))
GIGACHAT_BATCH_SIZE = max(1, int(_clean_env("GIGACHAT_BATCH_SIZE", "12")))
BATCH_CONCURRENCY = max(1, int(_clean_env("BATCH_CONCURRENCY", "4")))
YANDEX_CONCURRENCY = max(1, int(_clean_env("YANDEX_CONCURRENCY", "4")))
ENABLE_AUTO_GLOSSARY = _clean_env("ENABLE_AUTO_GLOSSARY", "0") == "1"

GLOSSARY_MAX_TERMS = 10
CPS_MAX = 20.0
CPS_MIN = 5.0
TARGET_CPS = 16.0
MIN_GAP_MS = 100
ENABLE_RETIMING = True
GLOSSARY_MIN_FREQ = 3

MAX_CHARS = {".srt": 42, ".vtt": 42, ".ass": 42, ".ssa": 42, ".sub": 42, ".lrc": 80}

LANGUAGES = {
    "ru": "Русский", "en": "English", "de": "Deutsch", "fr": "Français",
    "es": "Español", "it": "Italiano", "zh-CN": "中文", "ja": "日本語",
    "ko": "한국어", "tr": "Türkçe", "uk": "Українська", "pl": "Polski",
}
PYSUBS2_FORMATS = {".srt": "srt", ".ass": "ass", ".ssa": "ass", ".vtt": "vtt", ".sub": "microdvd"}
LRC_EXT = ".lrc"
SUPPORTED_EXT = set(PYSUBS2_FORMATS) | {LRC_EXT}

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}
VIDEO_AUDIO_EXTS = VIDEO_EXTS | AUDIO_EXTS

ENGINES = {"yandexgpt": "YandexGPT", "gigachat": "GigaChat", "hybrid": "Гибрид"}

YOOKASSA_ALLOWED_NETS = [
    ipaddress.ip_network("185.71.76.0/27"),
    ipaddress.ip_network("185.71.77.0/27"),
    ipaddress.ip_network("77.75.153.0/25"),
    ipaddress.ip_network("77.75.154.128/25"),
    ipaddress.ip_network("77.75.156.11/32"),
    ipaddress.ip_network("77.75.156.35/32"),
    ipaddress.ip_network("2a02:5180::/32"),
]

SEO_PAGES = {
    "srt": {
        "path": "/translate-srt", "title": "Перевод SRT субтитров онлайн",
        "description": "Перевод SRT с сохранением тайм-кодов.", "h1": "Перевод SRT субтитров",
        "lead": "С сохранением тайм-кодов", "format_ext": ".srt",
        "intro": "SRT — самый популярный формат субтитров.",
        "how_to": [], "benefits": [], "faq": [], "seo_text": "SRT — стандарт де-факто для видео.",
    },
    "ass": {
        "path": "/translate-ass", "title": "Перевод ASS/SSA",
        "description": "Перевод ASS с сохранением стилей.", "h1": "Перевод ASS/SSA",
        "lead": "Стили сохраняются", "format_ext": ".ass",
        "intro": "ASS — формат с настоящими стилями.",
        "how_to": [], "benefits": [], "faq": [], "seo_text": "ASS — единственный формат с настоящими стилями.",
    },
    "vtt": {
        "path": "/translate-vtt", "title": "Перевод VTT",
        "description": "Перевод VTT для YouTube.", "h1": "Перевод VTT",
        "lead": "Для YouTube и HTML5", "format_ext": ".vtt",
        "intro": "VTT — стандарт для веба.",
        "how_to": [], "benefits": [], "faq": [], "seo_text": "VTT — стандарт для веба.",
    },
    "lrc": {
        "path": "/translate-lrc", "title": "Перевод LRC",
        "description": "Перевод LRC для караоке.", "h1": "Перевод LRC",
        "lead": "Миллисекунды сохраняются", "format_ext": ".lrc",
        "intro": "LRC — формат для караоке.",
        "how_to": [], "benefits": [], "faq": [], "seo_text": "LRC — формат для караоке.",
    },
}

# ============================================================
# Async primitives, breakers
# ============================================================
limiter = Limiter(key_func=get_remote_address)
TRANSLATE_SEM = asyncio.Semaphore(5)
_payment_locks: Dict[str, float] = {}
_payment_lock_obj = asyncio.Lock()

_giga_sem = asyncio.Semaphore(4)
_yandex_sem = asyncio.Semaphore(YANDEX_CONCURRENCY)
_yandex_fatal_until = 0.0


class TaskCancelled(Exception):
    pass


class CircuitBreaker:
    def __init__(self, threshold=15, cooldown=60):
        self.failures = 0
        self.threshold = threshold
        self.cooldown = cooldown
        self.open_until = 0.0

    def is_open(self):
        return time.time() < self.open_until

    def record_failure(self):
        self.failures += 1
        if self.failures >= self.threshold:
            self.open_until = time.time() + self.cooldown

    def record_success(self):
        self.failures = 0
        self.open_until = 0.0


_breaker_yandex = CircuitBreaker(threshold=40, cooldown=15)
_breaker_gigachat = CircuitBreaker(threshold=15, cooldown=60)
_breaker_hybrid = CircuitBreaker(threshold=15, cooldown=60)


# ============================================================
# Background tasks
# ============================================================
async def _keepalive_loop() -> None:
    while True:
        await asyncio.sleep(45)
        try:
            import urllib.request as _ur
            await asyncio.to_thread(_ur.urlopen, BASE_URL + "/health", 3)
        except Exception:
            pass


async def _probe_gigachat() -> None:
    global _gigachat_ok
    if not cloudru_client:
        _gigachat_ok = False
        return
    try:
        await asyncio.wait_for(
            cloudru_client.chat.completions.create(
                model=GIGACHAT_MODEL,
                messages=[{"role": "user", "content": "ping"}],
                max_tokens=1,
                temperature=0,
                timeout=12.0,
            ),
            timeout=15.0,
        )
        _gigachat_ok = True
        log.info("GigaChat probe: OK (model=%s)", GIGACHAT_MODEL)
    except Exception as e:
        _gigachat_ok = False
        log.warning("GigaChat probe FAILED (%s) — YandexGPT работает", e)


async def _periodic_cache_cleanup():
    while True:
        await asyncio.sleep(6 * 3600)
        try:
            cutoff = (datetime.now() - timedelta(days=CACHE_TTL_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
            with get_db() as conn:
                conn.execute("DELETE FROM translation_cache WHERE created_at < ?", (cutoff,))
        except Exception as e:
            log.warning("Cache cleanup: %s", e)


async def _cleanup_payment_locks():
    while True:
        await asyncio.sleep(60)
        now = time.time()
        for k in [k for k, exp in _payment_locks.items() if exp < now]:
            _payment_locks.pop(k, None)


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    log.info(
        "DB init. Yandex=%s (model=%s), Giga=%s, Pay=%s, batch=%d, concurrency=%d",
        bool(yandexgpt_client), YC_MODEL, bool(cloudru_client), PAYMENTS_ENABLED,
        YANDEX_BATCH_SIZE, YANDEX_CONCURRENCY,
    )
    tasks = [
        asyncio.create_task(_periodic_cache_cleanup()),
        asyncio.create_task(_cleanup_payment_locks()),
        asyncio.create_task(_probe_gigachat()),
        asyncio.create_task(_keepalive_loop()),
    ]
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await t


app = FastAPI(title="Subtitle Translator", lifespan=lifespan)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
templates = Jinja2Templates(directory="templates")
app.mount("/static", StaticFiles(directory="static"), name="static")


# ============================================================
# DB helpers
# ============================================================
def get_or_create_user(session_id: str) -> dict:
    today = datetime.now().date().isoformat()
    with get_db() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (session_id, files_today, day, free_trials_used) VALUES (?, 0, ?, 0)",
            (session_id, today),
        )
        row = conn.execute("SELECT * FROM users WHERE session_id = ?", (session_id,)).fetchone()
        return dict(row)


def trials_left_for(sid: Optional[str]) -> Optional[int]:
    if not sid:
        return None
    try:
        if is_unlimited(sid):
            return FREE_TRIALS
        return max(0, FREE_TRIALS - get_or_create_user(sid)["free_trials_used"])
    except Exception:
        return None


def is_unlimited(session_id: Optional[str]) -> bool:
    if not session_id:
        return False
    user = get_or_create_user(session_id)
    if not user["unlimited_until"]:
        return False
    try:
        return datetime.fromisoformat(user["unlimited_until"]) > datetime.now()
    except ValueError:
        return False


def try_consume_trial(session_id: str) -> bool:
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT OR IGNORE INTO users (session_id, files_today, day, free_trials_used) VALUES (?, 0, ?, 0)",
            (session_id, datetime.now().date().isoformat()),
        )
        cur = conn.execute(
            "UPDATE users SET free_trials_used = free_trials_used + 1 WHERE session_id = ? AND free_trials_used < ?",
            (session_id, FREE_TRIALS),
        )
        return cur.rowcount == 1


def activate_unlimited(session_id: str):
    until = (datetime.now() + timedelta(days=UNLIMITED_DAYS)).isoformat()
    today = datetime.now().date().isoformat()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT unlimited_until FROM users WHERE session_id = ?", (session_id,)).fetchone()
        if row and row["unlimited_until"]:
            try:
                if datetime.fromisoformat(row["unlimited_until"]) > datetime.now():
                    conn.execute("UPDATE users SET files_today = 0 WHERE session_id = ?", (session_id,))
                    return
            except ValueError:
                pass
        conn.execute(
            """INSERT INTO users (session_id, unlimited_until, files_today, day, free_trials_used)
               VALUES (?, ?, 0, ?, 0)
               ON CONFLICT(session_id) DO UPDATE SET
               unlimited_until = excluded.unlimited_until, files_today = 0""",
            (session_id, until, today),
        )
    log.info("Unlimited activated for %s", session_id)


def _has_active_payment(session_id: str) -> bool:
    cutoff = (datetime.now() - timedelta(minutes=5)).isoformat()
    with get_db() as conn:
        row = conn.execute(
            "SELECT 1 FROM payments WHERE session_id = ? AND created_at > ? AND status = 'pending' LIMIT 1",
            (session_id, cutoff),
        ).fetchone()
        return row is not None


# ============================================================
# Cache
# ============================================================
def cache_key(text, source, target, engine):
    h = hashlib.sha256(f"{source}:{target}:{text}".encode("utf-8")).hexdigest()
    return f"{engine}:{h}"


def cache_get(text, source, target, engine):
    with get_db() as conn:
        row = conn.execute(
            "SELECT translated FROM translation_cache WHERE text_hash = ?",
            (cache_key(text, source, target, engine),),
        ).fetchone()
        return row["translated"] if row else None


def cache_set(text, source, target, engine, translated):
    with get_db() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO translation_cache (text_hash, source_lang, target_lang, engine, translated) VALUES (?, ?, ?, ?, ?)",
            (cache_key(text, source, target, engine), source, target, engine, translated),
        )


# ============================================================
# Parser numbered lines
# ============================================================
def _parse_numbered_lines(text: str, expected: int) -> Optional[List[str]]:
    if not text:
        return None
    text = re.sub(r"```[a-zA-Z0-9_-]*", "", text).replace("```", "")
    raw_lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    if not raw_lines:
        return None

    by_num: Dict[int, str] = {}
    order_plain: List[str] = []
    last_num = 0
    started_numbered = False

    for ln in raw_lines:
        s = ln.strip()
        m = re.match(r"^\s*[\[\(]?(\d+)[\]\)]?\s*[\.\)\:\]\-–—]?\s+(.+)$", s)
        if not m:
            m = re.match(r"^\s*(\d+)\s*[\.\)\:\]\-–—]\s*(.+)$", s)
        if m:
            num = int(m.group(1))
            body = m.group(2).strip()
            if 1 <= num <= expected and num not in by_num and body:
                by_num[num] = body
                last_num = num
                started_numbered = True
                continue
        if started_numbered and last_num and last_num in by_num:
            low = s.lower()
            if not re.match(r"^(вот|перевод|итого|примечан|note|translation|here)", low):
                by_num[last_num] = (by_num[last_num] + " " + s).strip()
            continue
        if not started_numbered:
            order_plain.append(s)

    if len(by_num) == expected:
        return [by_num[i] for i in range(1, expected + 1)]
    if not by_num and len(order_plain) == expected:
        return order_plain
    return None


# ============================================================
# YandexGPT
# ============================================================
async def translate_yandexgpt(text: str, target_lang: str, glossary: Optional[Dict[str, str]] = None) -> str:
    if not yandexgpt_client or not text.strip():
        return text
    cached = cache_get(text, "auto", target_lang, "yandexgpt")
    if cached is not None:
        return cached
    if _breaker_yandex.is_open() or time.time() < _yandex_fatal_until:
        return text

    glossary_block = ""
    if glossary:
        rules = "\n".join(f"- «{k}» → «{v}»" for k, v in glossary.items())
        glossary_block = f"\n\nОБЯЗАТЕЛЬНЫЙ ГЛОССАРИЙ:\n{rules}"

    system_prompt = (
        f"Ты профессиональный переводчик субтитров на {LANGUAGES.get(target_lang, target_lang)}. "
        f"Сохраняй стиль, имена, термины. Верни только перевод без пояснений.{glossary_block}"
    )
    try:
        async with _yandex_sem:
            resp = await asyncio.wait_for(
                yandexgpt_client.chat.completions.create(
                    model=_yc_model_uri(),
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": text},
                    ],
                    temperature=0.2,
                    max_tokens=2000,
                ),
                timeout=45.0,
            )
        out = (resp.choices[0].message.content or "").strip()
        if out:
            _breaker_yandex.record_success()
            cache_set(text, "auto", target_lang, "yandexgpt", out)
            return out
    except Exception as e:
        status = getattr(e, "status_code", None)
        if status in (401, 402, 403, 404):
            global _yandex_fatal_until
            _yandex_fatal_until = time.time() + 120.0
            log.error("YandexGPT auth/fatal error status=%s: %s", status, e)
        else:
            _breaker_yandex.record_failure()
            log.warning("YandexGPT failed: %s", e)
    return text


async def translate_yandexgpt_batch(
    texts: List[str],
    target_lang: str,
    context: List[str] = None,
    glossary: Optional[Dict[str, str]] = None,
    retries: int = 1,
) -> List[str]:
    if not yandexgpt_client or not texts:
        return texts

    # cache + dedup
    _d_cache: Dict[str, str] = {}
    _d_uniq: List[str] = []
    _d_pos: List[int] = []
    _d_map: Dict[str, int] = {}
    for _t in texts:
        if not _t.strip():
            _d_pos.append(-1)
            continue
        if not re.search(r"[A-Za-zА-Яа-яЁё]", _t):
            _d_pos.append(-3)
            continue
        _ck = cache_get(_t, "auto", target_lang, "yandexgpt")
        if _ck is not None:
            _d_cache[_t] = _ck
            _d_pos.append(-2)
            continue
        if _t in _d_map:
            _d_pos.append(_d_map[_t])
            continue
        _d_map[_t] = len(_d_uniq)
        _d_pos.append(len(_d_uniq))
        _d_uniq.append(_t)

    if not _d_uniq:
        return [_d_cache.get(t, t) for t in texts]

    glossary_block = ""
    if glossary:
        rules = "\n".join(f"- «{k}» → «{v}»" for k, v in glossary.items())
        glossary_block = f"\n\nГЛОССАРИЙ:\n{rules}\n"

    async def _translate_chunk(chunk: List[str]) -> List[str]:
        global _yandex_fatal_until
        if not chunk:
            return []
        if _breaker_yandex.is_open() or time.time() < _yandex_fatal_until:
            return list(chunk)

        numbered = "\n".join(f"{i+1}. {t}" for i, t in enumerate(chunk))
        prompt = f"{glossary_block}\n{numbered}" if glossary_block else numbered
        _force_ru = False

        for attempt in range(retries + 1):
            if _breaker_yandex.is_open() or time.time() < _yandex_fatal_until:
                return list(chunk)

            force_note = ""
            if _force_ru:
                force_note = (
                    " ВАЖНО: предыдущая попытка вернула исходный текст без перевода. "
                    "ОБЯЗАТЕЛЬНО переведи каждую строку на целевой язык."
                )
            system_prompt = (
                f"Ты профессиональный переводчик субтитров на {LANGUAGES.get(target_lang, target_lang)}. "
                f"Верни строго пронумерованные строки «1. <текст>», без пояснений. "
                f"Переводи все строки на целевой язык; если строка уже на целевом языке — верни без изменений."
                f"{force_note}"
            )
            try:
                max_tokens = min(4000, max(1200, len(chunk) * 150))
                async with _yandex_sem:
                    resp = await asyncio.wait_for(
                        yandexgpt_client.chat.completions.create(
                            model=_yc_model_uri(),
                            messages=[
                                {"role": "system", "content": system_prompt},
                                {"role": "user", "content": prompt},
                            ],
                            temperature=0.2,
                            max_tokens=max_tokens,
                        ),
                        timeout=60.0,
                    )
                content = resp.choices[0].message.content or ""
                out = _parse_numbered_lines(content, len(chunk))
                if out is not None:
                    noop_pct = sum(1 for a, b in zip(chunk, out) if a.strip() == b.strip()) / max(1, len(chunk))
                    if noop_pct > 0.9 and attempt < retries:
                        log.warning("YandexGPT chunk noop %d%%, retry with forced prompt", round(noop_pct * 100))
                        _force_ru = True
                        continue
                    _breaker_yandex.record_success()
                    cleaned_out = [(tr or "").strip() for tr in out]
                    for orig, tr in zip(chunk, cleaned_out):
                        if tr:
                            cache_set(orig, "auto", target_lang, "yandexgpt", tr)
                    return cleaned_out
                log.warning(
                    "YandexGPT parse failed %d/%d (attempt %d)",
                    len(out) if out is not None else 0, len(chunk), attempt + 1,
                )
            except asyncio.TimeoutError:
                _breaker_yandex.record_failure()
                log.warning("YandexGPT chunk timeout (len=%d, attempt=%d)", len(chunk), attempt + 1)
            except Exception as e:
                status = getattr(e, "status_code", None)
                if status in (401, 402, 403, 404):
                    _yandex_fatal_until = time.time() + 120.0
                    log.error("YandexGPT auth/fatal status=%s: %s", status, e)
                    return list(chunk)
                if status == 429:
                    log.warning("YandexGPT 429 (attempt %d), backoff", attempt + 1)
                    await asyncio.sleep(1.5)
                else:
                    _breaker_yandex.record_failure()
                    log.warning(
                        "YandexGPT chunk attempt %d failed (len=%d status=%s): %s",
                        attempt + 1, len(chunk), status, e,
                    )
            if attempt < retries:
                await asyncio.sleep(0.3)

        if len(chunk) <= 1:
            return list(chunk)

        mid = len(chunk) // 2
        log.warning("YandexGPT split batch %d -> %d + %d", len(chunk), mid, len(chunk) - mid)
        left = await _translate_chunk(chunk[:mid])
        right = await _translate_chunk(chunk[mid:])
        return left + right

    _work_results = await _translate_chunk(_d_uniq)
    _d_tr = dict(enumerate(_work_results))
    return [
        (_d_cache.get(t) if _d_pos[i] == -2
         else (t if _d_pos[i] in (-1, -3) else _d_tr.get(_d_pos[i], t)))
        for i, t in enumerate(texts)
    ]


# ============================================================
# GigaChat (Cloud.ru)
# ============================================================
async def translate_gigachat_batch(
    texts: List[str],
    target_lang: str,
    context: List[str] = None,
    glossary: Optional[Dict[str, str]] = None,
    retries: int = 1,
) -> List[str]:
    if not cloudru_client or not texts:
        return texts

    _d_cache: Dict[str, str] = {}
    _d_uniq: List[str] = []
    _d_pos: List[int] = []
    _d_map: Dict[str, int] = {}
    for _t in texts:
        if not _t.strip():
            _d_pos.append(-1)
            continue
        if not re.search(r"[A-Za-zА-Яа-яЁё]", _t):
            _d_pos.append(-3)
            continue
        _ck = cache_get(_t, "auto", target_lang, "gigachat")
        if _ck is not None:
            _d_cache[_t] = _ck
            _d_pos.append(-2)
            continue
        if _t in _d_map:
            _d_pos.append(_d_map[_t])
            continue
        _d_map[_t] = len(_d_uniq)
        _d_pos.append(len(_d_uniq))
        _d_uniq.append(_t)

    if not _d_uniq:
        return [_d_cache.get(t, t) for t in texts]

    if _breaker_gigachat.is_open():
        return [_d_cache.get(t, t) for t in texts]

    ctx_block = "\n".join(f"[контекст, не переводить] {c}" for c in (context or []) if c.strip())
    glossary_block = ""
    if glossary:
        rules = "\n".join(f"- «{k}» → «{v}»" for k, v in glossary.items())
        glossary_block = f"\n\nОБЯЗАТЕЛЬНЫЙ ГЛОССАРИЙ:\n{rules}\n"
    numbered = "\n".join(f"{i+1}. {t}" for i, t in enumerate(_d_uniq))
    _force_ru_g = False

    for attempt in range(retries + 1):
        _g_force = (
            " ВАЖНО: предыдущая попытка вернула исходник. ОБЯЗАТЕЛЬНО переведи каждую строку на целевой язык."
            if _force_ru_g else ""
        )
        prompt = (
            f"{ctx_block}{glossary_block}\n"
            f"Переведи реплики на язык «{LANGUAGES.get(target_lang, target_lang)}». "
            f"Сохраняй стиль, имена, термины. Английские и прочие не-русские строки обязательно переведи; "
            f"уже переведённые на целевой язык верни без изменений.{_g_force} "
            f"Отвечай строго «1. <текст>» без пояснений.\n\n{numbered}"
        )
        async with _giga_sem:
            try:
                resp = await cloudru_client.chat.completions.create(
                    model=GIGACHAT_MODEL,
                    messages=[
                        {"role": "system", "content": "Ты профессиональный переводчик субтитров."},
                        {"role": "user", "content": prompt},
                    ],
                    temperature=0.3,
                    max_tokens=2500,
                    extra_body={"provider": {"sort": GIGACHAT_SORT}},
                )
                content = resp.choices[0].message.content or ""
                out = _parse_numbered_lines(content, len(_d_uniq))
                if out is not None and len(out) == len(_d_uniq):
                    noop_pct = sum(1 for a, b in zip(_d_uniq, out) if a.strip() == b.strip()) / max(1, len(_d_uniq))
                    if noop_pct > 0.85 and attempt < retries:
                        _force_ru_g = True
                        continue
                    _breaker_gigachat.record_success()
                    for _t2, _tr in zip(_d_uniq, out):
                        if _tr:
                            cache_set(_t2, "auto", target_lang, "gigachat", _tr)
                    _d_tr = dict(enumerate(out))
                    return [
                        (_d_cache.get(t) if _d_pos[i] == -2
                         else (t if _d_pos[i] in (-1, -3) else _d_tr.get(_d_pos[i], t)))
                        for i, t in enumerate(texts)
                    ]
            except Exception as e:
                status = getattr(e, "status_code", None)
                if status == 402:
                    _breaker_gigachat.open_until = time.time() + 600.0
                    log.warning("GigaChat 402 Payment Required — отключаем движок на 10 минут")
                    break
                _breaker_gigachat.record_failure()
                log.warning("GigaChat attempt %d failed: %s", attempt + 1, e)
        if attempt < retries:
            await asyncio.sleep(1.0)

    log.error("GigaChat failed after %d attempts. Returning originals for %d lines.", retries + 1, len(_d_uniq))
    return [_d_cache.get(t, t) for t in texts]


async def translate_gigachat_polish_batch(
    originals: List[str],
    base_translations: List[str],
    target_lang: str,
    glossary: Optional[Dict[str, str]] = None,
    retries: int = 1,
) -> List[str]:
    if not cloudru_client or not base_translations:
        return base_translations
    if _breaker_hybrid.is_open() or _breaker_gigachat.is_open():
        return base_translations

    glossary_block = ""
    if glossary:
        rules = "\n".join(f"- «{k}» → «{v}»" for k, v in glossary.items())
        glossary_block = f"\nГлоссарий: {rules}"

    numbered = "\n".join(f"{i+1}. {b}" for i, b in enumerate(base_translations))
    prompt = (
        f"Отредактируй каждый перевод субтитра, сделай его естественным, сохрани смысл и имена."
        f"{glossary_block}\nВерни строго пронумерованные строки «1. <текст>» без пояснений.\n\n{numbered}"
    )

    for attempt in range(retries + 1):
        async with _giga_sem:
            try:
                resp = await cloudru_client.chat.completions.create(
                    model=GIGACHAT_MODEL,
                    messages=[
                        {"role": "system", "content": "Ты редактор субтитров."},
                        {"role": "user", "content": prompt},
                    ],
                    temperature=0.3,
                    max_tokens=2500,
                    extra_body={"provider": {"sort": GIGACHAT_SORT}},
                )
                content = resp.choices[0].message.content or ""
                out = _parse_numbered_lines(content, len(base_translations))
                if out is not None and len(out) == len(base_translations):
                    _breaker_hybrid.record_success()
                    return out
            except Exception as e:
                status = getattr(e, "status_code", None)
                if status == 402:
                    _breaker_gigachat.open_until = time.time() + 600.0
                    _breaker_hybrid.open_until = time.time() + 600.0
                    log.warning("Hybrid polish: 402 Payment Required — возвращаем черновик YandexGPT")
                    break
                _breaker_hybrid.record_failure()
                log.warning("Hybrid polish attempt %d failed: %s", attempt + 1, e)
        if attempt < retries:
            await asyncio.sleep(1.0)
    return base_translations


async def translate_gigachat_single(
    text: str,
    target_lang: str,
    context: Optional[List[str]] = None,
    glossary: Optional[Dict[str, str]] = None,
) -> str:
    if not text.strip():
        return text
    cached = cache_get(text, "auto", target_lang, "gigachat")
    if cached is not None:
        return cached
    if _breaker_gigachat.is_open():
        return text
    result = await translate_gigachat_batch([text], target_lang, context, glossary)
    out = result[0] if result else text
    if out and out != text:
        cache_set(text, "auto", target_lang, "gigachat", out)
    return out


async def translate_hybrid(
    text: str,
    target_lang: str,
    context: Optional[List[str]] = None,
    glossary: Optional[Dict[str, str]] = None,
) -> str:
    if not text.strip():
        return text
    cached = cache_get(text, "auto", target_lang, "hybrid")
    if cached is not None:
        return cached
    if _breaker_hybrid.is_open():
        return await translate_yandexgpt(text, target_lang, glossary)
    if yandexgpt_client and not _breaker_yandex.is_open():
        base = await translate_yandexgpt(text, target_lang, glossary)
    elif cloudru_client and not _breaker_gigachat.is_open():
        return await translate_gigachat_single(text, target_lang, context, glossary)
    else:
        return text
    if not cloudru_client or base == text or _breaker_gigachat.is_open():
        return base
    glossary_block = ""
    if glossary:
        rules = "\n".join(f"- «{k}» → «{v}»" for k, v in glossary.items())
        glossary_block = f"\nГлоссарий: {rules}"
    polish = (
        f"Отредактируй машинный перевод субтитра, сделай его естественным, сохрани смысл и стиль."
        f"{glossary_block}\nВерни только готовый текст, без пояснений.\n\n"
        f"Оригинал: {text}\nМашинный перевод: {base}"
    )
    async with _giga_sem:
        try:
            resp = await cloudru_client.chat.completions.create(
                model=GIGACHAT_MODEL,
                messages=[
                    {"role": "system", "content": "Ты редактор субтитров."},
                    {"role": "user", "content": polish},
                ],
                temperature=0.3,
                max_tokens=2500,
                extra_body={"provider": {"sort": GIGACHAT_SORT}},
            )
            polished = (resp.choices[0].message.content or "").strip()
            out = polished or base
            _breaker_hybrid.record_success()
            cache_set(text, "auto", target_lang, "hybrid", out)
            return out
        except Exception as e:
            status = getattr(e, "status_code", None)
            if status == 402:
                _breaker_gigachat.open_until = time.time() + 600.0
            _breaker_hybrid.record_failure()
            log.warning("Hybrid polish failed: %s", e)
            return base


async def _translate_one(text: str, target: str, engine: str, context: Optional[List[str]] = None,
                         glossary: Optional[Dict[str, str]] = None) -> str:
    if engine == "yandexgpt":
        return await translate_yandexgpt(text, target, glossary)
    if engine == "gigachat":
        return await translate_gigachat_single(text, target, context, glossary)
    if engine == "hybrid":
        return await translate_hybrid(text, target, context, glossary)
    return text


# ============================================================
# QC
# ============================================================
def calculate_cps(text: str, duration_ms: float) -> float:
    if duration_ms <= 0:
        return 0.0
    return len(text) / (duration_ms / 1000.0)


def detect_untranslated(text: str, target_lang: str) -> bool:
    if not text.strip():
        return False
    cleaned = _UNTRANSLATED_WHITELIST_RE.sub("", text)
    if target_lang == "ru":
        return bool(re.search(r"[a-zA-Z]{6,}", cleaned))
    if target_lang == "en":
        return bool(re.search(r"[\u0400-\u04FF\u3040-\u30FF\uAC00-\uD7AF]{2,}", cleaned))
    return bool(re.search(r"[\u0400-\u04FF\u3040-\u30FF\uAC00-\uD7AF]{3,}", cleaned))


def detect_duplicates(rows: List[dict]) -> Dict[str, List[int]]:
    same_translation_diff_origin: List[int] = []
    consecutive_duplicates: List[int] = []
    untranslated_literal: List[int] = []
    seen: Dict[str, str] = {}
    prev_translated = None
    for r in rows:
        t_key = r["translated"].strip().lower()
        o_key = (r.get("original") or "").strip().lower()
        if o_key and t_key and t_key == o_key and len(t_key) >= 3:
            untranslated_literal.append(r["index"])
        if t_key and t_key == prev_translated and len(t_key) >= 5:
            consecutive_duplicates.append(r["index"])
        if t_key and len(t_key) >= 5:
            if t_key in seen and seen[t_key] != o_key:
                same_translation_diff_origin.append(r["index"])
            else:
                seen[t_key] = o_key
        prev_translated = t_key
    return {
        "same_translation_diff_origin": same_translation_diff_origin,
        "consecutive_duplicates": consecutive_duplicates,
        "untranslated_literal": untranslated_literal,
    }


def _mark_duplicates(rows: List[dict]) -> None:
    dups = detect_duplicates(rows)
    s1 = set(dups["same_translation_diff_origin"])
    s2 = set(dups["consecutive_duplicates"])
    s3 = set(dups["untranslated_literal"])
    for r in rows:
        idx = r["index"]
        r["is_translation_dup"] = idx in s1
        r["is_consecutive_dup"] = idx in s2
        r["is_literal_dup"] = idx in s3
        r["duplicate"] = idx in (s1 | s2 | s3)


# ============================================================
# Utils
# ============================================================
def auto_wrap(text: str, max_chars: int = 42, is_ass: bool = False) -> str:
    visible = BRACE_RE.sub("", text)
    if len(visible) <= max_chars:
        return text
    words = visible.split()
    if len(words) < 2:
        return text
    best_split, best_diff = None, float("inf")
    for i in range(1, len(words)):
        p1, p2 = " ".join(words[:i]), " ".join(words[i:])
        if len(p1) <= max_chars and len(p2) <= max_chars:
            diff = abs(len(p1) - len(p2))
            if diff < best_diff:
                best_diff, best_split = diff, i
    if not best_split:
        return text
    word_count = 0
    in_word = False
    insert_pos = 0
    i = 0
    while i < len(text):
        m = BRACE_RE.match(text, i)
        if m:
            i = m.end()
            continue
        ch = text[i]
        if ch in " \t":
            if in_word:
                word_count += 1
                in_word = False
                if word_count == best_split:
                    insert_pos = i
                    break
        else:
            in_word = True
        i += 1
    if not insert_pos:
        return text
    sep = "\\N" if is_ass else "\n"
    return text[:insert_pos] + sep + text[insert_pos + 1:].lstrip()


def extract_glossary_terms(rows: List[dict]) -> Dict[str, int]:
    all_text = " ".join(r["original"] for r in rows if r.get("original"))
    candidates = re.findall(r"\b[A-ZА-ЯЁ][a-zA-Zа-яёА-ЯЁ\-]{4,}\b", all_text)
    counter = Counter(candidates)
    return {term: count for term, count in counter.items() if count >= GLOSSARY_MIN_FREQ}


def _strip_n(s):
    return s.replace(r"\N", " ") if isinstance(s, str) else s


def strip_ass_tags(t):
    return ASS_TAG_RE.sub("", t)


def count_ass_tags(t):
    return len(ASS_TAG_RE.findall(t))


def validate_ass_sections(text: str) -> List[str]:
    issues = []
    found = set()
    for line in text.splitlines():
        m = ASS_SECTION_RE.match(line.strip())
        if m:
            found.add(m.group(1))
    missing = {"Script Info", "V4+ Styles", "Events"} - found
    if missing:
        issues.append(f"Отсутствуют секции: {', '.join(sorted(missing))}")
    return issues


def protect_tags(text):
    tags = []

    def repl(m):
        tags.append(m.group(0))
        return f"[[T{len(tags)-1}]]"

    return BRACE_RE.sub(repl, text), tags


def restore_tags(text, tags):
    for i, tag in enumerate(tags):
        text = text.replace(f"[[T{i}]]", tag)
    return text


def extract_speaker(text: str) -> Tuple[Optional[str], str]:
    m = _SPEAKER_BRACKET_RE.match(text.strip())
    if m:
        return m.group(1).strip(), m.group(2).strip()
    m = _SPEAKER_PREFIX_RE.match(text.strip())
    if m:
        speaker = m.group(1).strip()
        if len(speaker) <= 25:
            return speaker, m.group(2).strip()
    return None, text.strip()


def apply_speakers_to_vtt(vtt_text: str, speaker_map: Dict[int, str]) -> str:
    if not speaker_map:
        return vtt_text
    out = []
    idx = -1
    for line in vtt_text.splitlines():
        if re.match(r"^\d+$", line.strip()):
            idx += 1
            out.append(line)
            continue
        if " --> " in line:
            out.append(line)
            continue
        speaker = speaker_map.get(idx)
        if speaker and line.strip():
            out.append(f"<v {speaker}>{line.strip()}</v>")
        else:
            out.append(line)
    return "\n".join(out)


def apply_speakers_to_ass(subs, speaker_map: Dict[int, str]) -> None:
    if not speaker_map:
        return
    events = [e for e in subs if e.text.strip()]
    for i, ev in enumerate(events):
        speaker = speaker_map.get(i)
        if speaker:
            ev.name = speaker


def _ensure_td(val, fps=25.0):
    if isinstance(val, timedelta):
        return val
    if isinstance(val, bool):
        return timedelta(seconds=int(val))
    if isinstance(val, (int, float)):
        return timedelta(milliseconds=int(val))
    return val


def _ev_to_ms(ev) -> None:
    s, e = ev.start, ev.end
    ev.start = int(s.total_seconds() * 1000) if isinstance(s, timedelta) else int(s)
    ev.end = int(e.total_seconds() * 1000) if isinstance(e, timedelta) else int(e)


def _subs_to_ms(subs):
    for ev in subs:
        _ev_to_ms(ev)
    return subs


def _ts_to_ms(m, s, frac):
    if not frac:
        return (m * 60 + s) * 1000
    return (m * 60 + s) * 1000 + int(frac.ljust(3, "0")[:3])


def _ms_to_lrc_ts(ms, precision=2):
    m = ms // 60000
    s = (ms % 60000) // 1000
    if precision == 3:
        return f"[{m:02d}:{s:02d}.{ms%1000:03d}]"
    return f"[{m:02d}:{s:02d}.{(ms%1000)//10:02d}]"


def _parse_ts_token(token):
    if not (token.startswith("[") and token.endswith("]")):
        return None
    inner = token[1:-1]
    if ":" not in inner:
        return None
    m_part, _, s_part = inner.partition(":")
    if not m_part.isdigit() or not s_part:
        return None
    if "." in s_part or ":" in s_part:
        sep = "." if "." in s_part else ":"
        s_str, _, frac = s_part.partition(sep)
    else:
        s_str, frac = s_part, ""
    if not s_str.isdigit() or (frac and not frac.isdigit()):
        return None
    return (_ts_to_ms(int(m_part), int(s_str), frac), len(frac) if frac else 0)


def parse_lrc(text):
    result = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line.startswith("["):
            continue
        times, precisions = [], []
        pos = 0
        while pos < len(line) and line[pos] == "[":
            end = line.find("]", pos)
            if end == -1:
                break
            p = _parse_ts_token(line[pos:end+1])
            if p is None:
                break
            times.append(p[0])
            precisions.append(p[1])
            pos = end + 1
        if times:
            result.append({"times": times, "precisions": precisions, "text": line[pos:].strip()})
    return result


def compose_lrc(lines, bilingual=False):
    out = []
    for it in lines:
        precs = it.get("precisions", [2] * len(it["times"]))
        if len(precs) < len(it["times"]):
            precs = list(precs) + [2] * (len(it["times"]) - len(precs))
        ts = "".join(_ms_to_lrc_ts(t, p) for t, p in zip(it["times"], precs))
        if bilingual and it.get("original"):
            out.append(f"{ts}{it['text']}")
            out.append(f"{ts}{it['original']}")
        else:
            out.append(f"{ts}{it['text']}")
    return "\n".join(out)


def decode_bytes_detailed(raw: bytes) -> Tuple[str, str, bool]:
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig"), "utf-8-sig", False
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16"), "utf-16-bom", False
    if len(raw) >= 4 and len(raw) % 2 == 0:
        odd_nuls = sum(1 for i in range(1, len(raw), 2) if raw[i] == 0)
        if odd_nuls > len(raw) // 4:
            try:
                return raw.decode("utf-16-le"), "utf-16-le", True
            except UnicodeDecodeError:
                pass
        even_nuls = sum(1 for i in range(0, len(raw), 2) if raw[i] == 0)
        if even_nuls > len(raw) // 4:
            try:
                return raw.decode("utf-16-be"), "utf-16-be", True
            except UnicodeDecodeError:
                pass
    for enc in ("utf-8", "cp1251"):
        try:
            return raw.decode(enc), enc, enc != "utf-8"
        except UnicodeDecodeError:
            continue
    raise ValueError("Не удалось определить кодировку")


def decode_bytes(raw):
    text, _, _ = decode_bytes_detailed(raw)
    return text


def normalize_srt_timestamps(text: str) -> str:
    return _SRT_TS_DOT_RE.sub(r"\1,\2", text)


def sanitize_filename(name):
    name = os.path.basename(name or "").strip()
    name = "".join(ch for ch in name if unicodedata.category(ch)[0] != "C")
    name = unicodedata.normalize("NFKC", name).lstrip("/\\.")
    name = name.replace("/", "_").replace("\\", "_").replace(":", "_").replace("..", "_")
    name = re.sub(r"[^\w\-.]", "_", name, flags=re.UNICODE)
    if not name or name in (".", "..") or not name.strip("._ "):
        return "file"
    if len(name) > 120:
        base, _, ext = name.rpartition(".")
        name = f"{base[:120-len(ext)-1]}.{ext}" if ext else name[:120]
    return name


def unique_name(name, used):
    if name not in used:
        used.add(name)
        return name
    base, ext = name.rsplit(".", 1) if "." in name else (name, "")
    i = 1
    while True:
        cand = f"{base}_{i}.{ext}" if ext else f"{base}_{i}"
        if cand not in used:
            used.add(cand)
            return cand
        i += 1


def check_line(text, max_chars, is_lrc=False):
    lines = text.split("\n")
    warnings = [f"Строка длиной {len(l)} > {max_chars}" for l in lines if len(l) > max_chars]
    if not is_lrc and len(lines) > 2:
        warnings.append(f"{len(lines)} строк (>2)")
    return {
        "too_long": any(len(l) > max_chars for l in lines),
        "max_line": max((len(l) for l in lines), default=0),
        "lines": len(lines),
        "warnings": warnings,
    }


def _bilingual_sep(ext):
    return "|" if ext == ".sub" else "\n"


def _fmt_td(td: timedelta):
    ms = int(td.total_seconds() * 1000)
    return f"{ms//3600000:02d}:{(ms%3600000)//60000:02d}:{(ms%60000)//1000:02d},{ms%1000:03d}"


def _cd_header(filename):
    ascii_name = re.sub(r"[^\w\-.]", "_", filename, flags=re.ASCII) or "file"
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(filename)}'


# ============================================================
# Task & tasks cleanup
# ============================================================
@dataclass
class Task:
    status: str = "pending"
    progress: int = 0
    total: int = 0
    message: str = ""
    output_path: str = ""
    filename: str = ""
    error: str = ""
    started_at: float = field(default_factory=time.time)
    ext: str = ""
    output_format: str = ""
    bilingual: bool = False
    engine: str = "yandexgpt"
    structured: List[dict] = field(default_factory=list)
    parsed_raw: Optional[object] = None
    sid: str = ""
    tags_before: int = 0
    tags_after: int = 0
    styles_preserved: bool = True
    qc_report: dict = field(default_factory=dict)
    cps_stats: dict = field(default_factory=dict)
    glossary: dict = field(default_factory=dict)
    auto_wrapped: int = 0
    retimed: int = 0
    encoding_info: dict = field(default_factory=dict)
    file_ranges: List[Tuple[str, int, int]] = field(default_factory=list)
    cancelled: bool = False
    eta_ticks: List[float] = field(default_factory=list)
    original_bytes: bytes = b""
    original_filename: str = ""
    progress_updated_at: float = field(default_factory=time.time)
    structured_total: int = 0

    def record_tick(self):
        now = time.time()
        self.eta_ticks.append(now)
        if len(self.eta_ticks) > 25:
            self.eta_ticks = self.eta_ticks[-25:]
        self.progress_updated_at = now

    def get_eta(self) -> str:
        if len(self.eta_ticks) < 3 or not self.total:
            return ""
        remaining = self.total - self.progress
        if remaining <= 0:
            return ""
        dt = self.eta_ticks[-1] - self.eta_ticks[0]
        dp = len(self.eta_ticks) - 1
        if dp <= 0 or dt <= 0:
            return ""
        sec = int(dt / dp * remaining)
        return f"{sec}s" if sec < 60 else f"{sec // 60}m{sec % 60:02d}s"

    def get_eta_smart(self) -> str:
        if not self.total or self.progress >= self.total:
            return ""
        if self.progress > 0 and len(self.eta_ticks) >= 3:
            return self.get_eta()
        elapsed = time.time() - self.started_at
        if elapsed < 3:
            return "меньше минуты"
        if self.progress > 0:
            rate = self.progress / elapsed
            est_sec = (self.total - self.progress) / rate
            if est_sec < 60:
                return "меньше минуты"
            if est_sec < 180:
                return "около 2 минут"
            return f"около {int(est_sec // 60)} минут"
        est_sec = self.total * 0.5
        return "меньше минуты" if est_sec < 60 else f"около {int(est_sec // 60)} минут"


TASKS: Dict[str, Task] = {}


def _cleanup_output(path: str):
    if path and os.path.exists(path):
        try:
            os.unlink(path)
        except Exception as e:
            log.warning("Failed to delete temp file %s: %s", path, e)


def cleanup_tasks():
    now = time.time()
    for k in [k for k, v in TASKS.items() if now - v.started_at > TASK_TTL]:
        _cleanup_output(TASKS[k].output_path)
        TASKS.pop(k, None)
    if len(TASKS) > MAX_TASKS:
        finished = sorted(
            [k for k, v in TASKS.items() if v.status in ("done", "error")],
            key=lambda k: TASKS[k].started_at,
        )
        for k in finished[:len(TASKS) - MAX_TASKS]:
            _cleanup_output(TASKS[k].output_path)
            TASKS.pop(k, None)


def _check_task(task_id, sid):
    if task_id not in TASKS:
        raise HTTPException(404, "Задача не найдена (истекла)")
    task = TASKS[task_id]
    if task.sid and sid != task.sid:
        raise HTTPException(403, "Нет доступа")
    return task


def _current_file_name(task: Task) -> str:
    if not task.file_ranges:
        return ""
    for name, start, end in task.file_ranges:
        if start <= task.progress < end:
            return name
    return task.file_ranges[-1][0] if task.file_ranges else ""


# ============================================================
# Parsing & retiming
# ============================================================
def parse_file_to_events(raw, name):
    ext = "." + name.rsplit(".", 1)[-1].lower()
    text, enc, converted = decode_bytes_detailed(raw)
    if ext == ".srt":
        text = normalize_srt_timestamps(text)
    if ext == LRC_EXT:
        lines = parse_lrc(text)
        if not lines:
            raise ValueError(f"{name}: нет строк LRC")
        if len(lines) > MAX_INPUT_LINES:
            raise ValueError(f"{name}: >{MAX_INPUT_LINES} строк")
        return ext, lines, len(lines), {"encoding": enc, "converted": converted}
    fmt = PYSUBS2_FORMATS[ext]
    try:
        subs = pysubs2.SSAFile.from_string(text, format_=fmt)
    except Exception as e:
        raise ValueError(f"{name}: ошибка парсинга: {e}")
    events = [e for e in subs if e.text.strip()]
    if not events:
        raise ValueError(f"{name}: нет субтитров")
    if len(events) > MAX_INPUT_LINES:
        raise ValueError(f"{name}: >{MAX_INPUT_LINES} строк")
    for ev in subs:
        ev.start = _ensure_td(ev.start)
        ev.end = _ensure_td(ev.end)
    return ext, subs, len(events), {"encoding": enc, "converted": converted}


def retime_events(events: list) -> Tuple[int, Dict[int, Tuple[float, float]]]:
    if not ENABLE_RETIMING or not events:
        return 0, {}
    for ev in events:
        ev.start = _ensure_td(ev.start)
        ev.end = _ensure_td(ev.end)
    sorted_events = sorted(events, key=lambda e: e.start)
    retimed = 0
    info: Dict[int, Tuple[float, float]] = {}
    for i, ev in enumerate(sorted_events):
        clean = strip_ass_tags(_strip_n(ev.text))
        if len(clean) < 5:
            continue
        dur_s = (ev.end - ev.start).total_seconds()
        if dur_s <= 0:
            continue
        cps = len(clean) / dur_s
        if cps <= CPS_MAX:
            continue
        target_dur_s = len(clean) / TARGET_CPS
        needed_extra_s = target_dur_s - dur_s
        if needed_extra_s <= 0:
            continue
        if i + 1 < len(sorted_events):
            next_start = sorted_events[i + 1].start
            max_extra_s = (next_start - ev.end).total_seconds() - (MIN_GAP_MS / 1000.0)
        else:
            max_extra_s = needed_extra_s
        extra_s = min(needed_extra_s, max(0, max_extra_s))
        if extra_s > 0.05:
            ev.end = ev.end + timedelta(seconds=extra_s)
            new_dur_s = (ev.end - ev.start).total_seconds()
            new_cps = len(clean) / new_dur_s if new_dur_s > 0 else 0
            info[id(ev)] = (round(cps, 1), round(new_cps, 1))
            retimed += 1
    return retimed, info


# ============================================================
# Translation core (parallel + dedup)
# ============================================================
async def translate_parsed(parsed, ext, target_lang, output_format, task, offset, grand_total,
                           bilingual, glossary: Optional[Dict[str, str]]):
    engine = task.engine
    max_chars = MAX_CHARS.get(ext, 42)
    rows = []
    log.info("Batch start: engine=%s target=%s ext=%s items=%d", engine, target_lang, ext, len(parsed))

    batch_size = (
        GIGACHAT_BATCH_SIZE if engine == "gigachat"
        else (YANDEX_BATCH_SIZE if engine == "yandexgpt" else GIGACHAT_BATCH_SIZE)
    )
    batch_sem = asyncio.Semaphore(BATCH_CONCURRENCY)

    if ext == LRC_EXT:
        originals = [_strip_n(item["text"]) for item in parsed]
        uniq_texts: List[str] = []
        text_to_uid: Dict[str, int] = {}
        item_uids: List[int] = []
        skipped = 0

        for orig in originals:
            if not orig.strip() or not re.search(r"[A-Za-zА-Яа-яЁё]", orig):
                item_uids.append(-1)
                skipped += 1
                continue
            if orig in text_to_uid:
                item_uids.append(text_to_uid[orig])
            else:
                uid = len(uniq_texts)
                text_to_uid[orig] = uid
                uniq_texts.append(orig)
                item_uids.append(uid)

        uid_weights = [0] * len(uniq_texts)
        for u in item_uids:
            if u >= 0:
                uid_weights[u] += 1

        local_done = skipped
        if local_done:
            task.progress = min(grand_total, offset + local_done)
            task.total = grand_total
            task.record_tick()

        uid_to_trans: Dict[int, str] = {}
        if uniq_texts:
            batches = [list(range(i, min(i + batch_size, len(uniq_texts))))
                       for i in range(0, len(uniq_texts), batch_size)]

            async def run_lrc_batch(uids):
                nonlocal local_done
                if task.cancelled:
                    raise TaskCancelled()
                chunk = [uniq_texts[u] for u in uids]
                if engine == "yandexgpt":
                    res = await translate_yandexgpt_batch(chunk, target_lang, None, glossary)
                elif engine == "gigachat":
                    res = await asyncio.wait_for(
                        translate_gigachat_batch(chunk, target_lang, None, glossary), timeout=120.0
                    )
                else:
                    base = await translate_yandexgpt_batch(chunk, target_lang, None, glossary)
                    res = await asyncio.wait_for(
                        translate_gigachat_polish_batch(chunk, base, target_lang, glossary), timeout=120.0
                    )
                for u, tr in zip(uids, res):
                    uid_to_trans[u] = tr
                local_done += sum(uid_weights[u] for u in uids)
                task.progress = min(grand_total, offset + local_done)
                task.total = grand_total
                task.message = f"Переводим LRC: {task.progress} из {task.total}"
                task.record_tick()
                if task.cancelled:
                    raise TaskCancelled()

            async def wrapped(uids):
                async with batch_sem:
                    return await run_lrc_batch(uids)

            tasks_list = [asyncio.create_task(wrapped(b)) for b in batches]
            try:
                await asyncio.gather(*tasks_list)
            except BaseException:
                for t in tasks_list:
                    t.cancel()
                raise

        for i, item in enumerate(parsed):
            orig = originals[i]
            u = item_uids[i]
            tr = orig if u < 0 else (uid_to_trans.get(u, orig) or orig)
            item["original"] = orig
            item["_fallback"] = (u >= 0 and tr.strip() == orig.strip())
            item["text"] = tr

        for i, item in enumerate(parsed):
            translated = item["text"]
            chk = check_line(translated, max_chars, is_lrc=True)
            precs = item.get("precisions", [2] * len(item["times"]))
            ts_strs = [_ms_to_lrc_ts(t, p) for t, p in zip(item["times"], precs)]
            duration = 3000
            cps = calculate_cps(translated, duration)
            gloss_applied = bool(glossary) and any(
                src.lower() in originals[i].lower() and tgt.lower() in translated.lower()
                for src, tgt in (glossary or {}).items()
            )
            rows.append({
                "index": offset + i,
                "time": ", ".join(s.strip("[]") for s in ts_strs),
                "original": originals[i],
                "translated": translated,
                "too_long": chk["too_long"],
                "max_line": chk["max_line"],
                "warnings": chk["warnings"],
                "cps": round(cps, 1),
                "cps_flag": "fast" if cps > CPS_MAX else ("slow" if cps < CPS_MIN else None),
                "cps_before": None,
                "cps_after": round(cps, 1),
                "untranslated": detect_untranslated(translated, target_lang),
                "fallback": item.get("_fallback", False),
                "duplicate": False,
                "is_literal_dup": False,
                "is_consecutive_dup": False,
                "is_translation_dup": False,
                "retimed": False,
                "glossary_applied": gloss_applied,
            })
        _mark_duplicates(rows)
        task.progress = offset + len(parsed)
        task.record_tick()

        if output_format == "txt":
            out = "\n".join(
                (f"{item.get('original','')}\n{item['text']}" if bilingual else item["text"])
                for item in parsed if item["text"].strip()
            )
        else:
            out = compose_lrc(parsed, bilingual=bilingual)
        return out, rows, parsed

    # SSA/SRT/VTT/SUB
    subs = parsed
    events = [e for e in subs if e.text.strip()]
    speaker_map: Dict[int, str] = {}
    originals: List[str] = []
    protected_texts: List[str] = []
    tags_per_event: List[List[str]] = []

    for i, ev in enumerate(events):
        sp, clean = extract_speaker(strip_ass_tags(ev.text))
        if sp:
            speaker_map[i] = sp
        originals.append(clean)
        p, tags = protect_tags(ev.text)
        protected_texts.append(p)
        tags_per_event.append(tags)

    task.tags_before += sum(len(t) for t in tags_per_event)

    uniq_texts: List[str] = []
    text_to_uid: Dict[str, int] = {}
    event_uids: List[int] = []
    skipped = 0

    for i, p in enumerate(protected_texts):
        clean_orig = originals[i]
        if not clean_orig.strip() or not re.search(r"[A-Za-zА-Яа-яЁё]", clean_orig):
            event_uids.append(-1)
            skipped += 1
            continue
        if p in text_to_uid:
            event_uids.append(text_to_uid[p])
        else:
            uid = len(uniq_texts)
            text_to_uid[p] = uid
            uniq_texts.append(p)
            event_uids.append(uid)

    uid_weights = [0] * len(uniq_texts)
    for u in event_uids:
        if u >= 0:
            uid_weights[u] += 1

    local_done = skipped
    if local_done:
        task.progress = min(grand_total, offset + local_done)
        task.total = grand_total
        task.record_tick()

    uid_to_trans: Dict[int, str] = {}
    if uniq_texts:
        batches = [list(range(i, min(i + batch_size, len(uniq_texts))))
                   for i in range(0, len(uniq_texts), batch_size)]

        async def run_sub_batch(uids):
            nonlocal local_done
            if task.cancelled:
                raise TaskCancelled()
            chunk = [uniq_texts[u] for u in uids]
            if engine == "yandexgpt":
                res = await translate_yandexgpt_batch(chunk, target_lang, None, glossary)
            elif engine == "gigachat":
                res = await asyncio.wait_for(
                    translate_gigachat_batch(chunk, target_lang, None, glossary), timeout=120.0
                )
            else:
                base = await translate_yandexgpt_batch(chunk, target_lang, None, glossary)
                res = await asyncio.wait_for(
                    translate_gigachat_polish_batch(chunk, base, target_lang, glossary), timeout=120.0
                )
            for u, tr in zip(uids, res):
                uid_to_trans[u] = tr
            local_done += sum(uid_weights[u] for u in uids)
            task.progress = min(grand_total, offset + local_done)
            task.total = grand_total
            task.message = f"Переводим: {task.progress} из {task.total}"
            task.record_tick()
            if task.cancelled:
                raise TaskCancelled()

        async def wrapped_sub(uids):
            async with batch_sem:
                return await run_sub_batch(uids)

        tasks_list = [asyncio.create_task(wrapped_sub(b)) for b in batches]
        try:
            await asyncio.gather(*tasks_list)
        except BaseException:
            for t in tasks_list:
                t.cancel()
            raise

    # map back to events
    for i, ev in enumerate(events):
        u = event_uids[i]
        p_orig = protected_texts[i]
        if u < 0:
            tr_protected = p_orig
            is_fb = False
        else:
            tr_protected = uid_to_trans.get(u, p_orig) or p_orig
            is_fb = (tr_protected.strip() == p_orig.strip())
        ev._fallback = is_fb
        restored = restore_tags(tr_protected, tags_per_event[i])
        ev.text = _strip_n(restored) if ext not in (".ass", ".ssa") else restored
        task.tags_after += count_ass_tags(ev.text)

    # auto-wrap
    for ev in events:
        clean = strip_ass_tags(_strip_n(ev.text))
        ev_start = _ensure_td(ev.start)
        ev_end = _ensure_td(ev.end)
        dur_ms = (ev_end - ev_start).total_seconds() * 1000
        cps = calculate_cps(clean, dur_ms)
        if cps > CPS_MAX and len(clean) > max_chars and ext in (".srt", ".vtt", ".ass", ".ssa"):
            new_full = auto_wrap(_strip_n(ev.text), max_chars, is_ass=(ext in (".ass", ".ssa")))
            if new_full != ev.text:
                ev.text = new_full
                task.auto_wrapped += 1

    if ext in (".srt", ".vtt", ".ass", ".ssa"):
        retimed_count, retimed_info = retime_events(events)
    else:
        retimed_count, retimed_info = 0, {}
    task.retimed += retimed_count

    for i, ev in enumerate(events):
        translated_clean = strip_ass_tags(_strip_n(ev.text))
        ev_start = _ensure_td(ev.start)
        ev_end = _ensure_td(ev.end)
        duration_ms = (ev_end - ev_start).total_seconds() * 1000
        cps = calculate_cps(translated_clean, duration_ms)
        chk = check_line(translated_clean, max_chars)
        rti = retimed_info.get(id(ev))
        gloss_applied = bool(glossary) and any(
            src.lower() in originals[i].lower() and tgt.lower() in translated_clean.lower()
            for src, tgt in (glossary or {}).items()
        )
        rows.append({
            "index": offset + i,
            "time": f"{_fmt_td(ev_start)} → {_fmt_td(ev_end)}",
            "original": originals[i],
            "translated": translated_clean,
            "too_long": chk["too_long"],
            "max_line": chk["max_line"],
            "warnings": chk["warnings"],
            "cps": round(cps, 1),
            "cps_flag": "fast" if cps > CPS_MAX else ("slow" if cps < CPS_MIN else None),
            "cps_before": rti[0] if rti else None,
            "cps_after": rti[1] if rti else round(cps, 1),
            "untranslated": detect_untranslated(translated_clean, target_lang),
            "fallback": getattr(ev, "_fallback", False),
            "duplicate": False,
            "is_literal_dup": False,
            "is_consecutive_dup": False,
            "is_translation_dup": False,
            "retimed": rti is not None,
            "glossary_applied": gloss_applied,
            "duration_ms": round(duration_ms),
        })
    _mark_duplicates(rows)
    task.progress = offset + len(events)
    task.record_tick()

    if output_format == "txt":
        out = "\n".join(
            (f"{r['original']}\n{r['translated']}" if bilingual else r["translated"])
            for r in rows
        )
        return out, rows, subs

    out_subs = None
    if bilingual:
        sep = _bilingual_sep(ext)
        out_subs = copy.deepcopy(subs)
        out_events = [e for e in out_subs if e.text.strip()]
        for i, ev in enumerate(out_events):
            ev.text = f"{rows[i]['original']}{sep}{rows[i]['translated']}"
        out_subs = _subs_to_ms(out_subs)
        out = out_subs.to_string(format_=PYSUBS2_FORMATS[ext])
    else:
        out = _subs_to_ms(subs).to_string(format_=PYSUBS2_FORMATS[ext])

    if ext == ".vtt" and speaker_map:
        out = apply_speakers_to_vtt(out, speaker_map)
    if ext in (".ass", ".ssa") and speaker_map:
        target_subs = out_subs if out_subs is not None else subs
        apply_speakers_to_ass(target_subs, speaker_map)
        out = _subs_to_ms(target_subs).to_string(format_=PYSUBS2_FORMATS[ext])

    return out, rows, subs


# ============================================================
# QC report
# ============================================================
def build_qc_report(task: Task) -> str:
    rows = task.structured
    lines = ["=" * 60, "ОТЧЁТ О КАЧЕСТВЕ ПЕРЕВОДА", "=" * 60]
    lines.append(f"Дата: {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    lines.append(f"Движок: {task.engine}")
    lines.append(f"Формат: {task.ext}")
    lines.append(f"Файл: {task.filename}")
    lines.append(f"Всего реплик: {len(rows)}")
    if task.encoding_info:
        enc = task.encoding_info.get("encoding", "?")
        conv = task.encoding_info.get("converted", False)
        lines.append(f"Кодировка исходника: {enc}" + (" (пересохранён в UTF-8)" if conv else ""))
    lines.append("")

    if task.file_ranges and len(task.file_ranges) > 1:
        lines.append("── ПАКЕТНЫЙ ОТЧЁТ ──")
        for fname, start, end in task.file_ranges:
            file_rows = [r for r in rows if start <= r["index"] < end]
            file_issues = sum(
                1 for r in file_rows
                if r.get("too_long") or r.get("untranslated") or r.get("fallback") or r.get("duplicate")
            )
            lines.append(f"  {fname}: {len(file_rows)} реплик, проблем: {file_issues}")
        lines.append("")

    cps_values = [r["cps"] for r in rows if r.get("cps", 0) > 0]
    if cps_values:
        avg_cps = sum(cps_values) / len(cps_values)
        fast = sum(1 for r in rows if r.get("cps_flag") == "fast")
        slow = sum(1 for r in rows if r.get("cps_flag") == "slow")
        lines.append("── TIMING DOCTOR (CPS) ──")
        lines.append(f"Средний CPS: {avg_cps:.1f}")
        lines.append(f"Слишком быстро (CPS > {CPS_MAX}): {fast}")
        lines.append(f"Слишком медленно (CPS < {CPS_MIN}): {slow}")
        if task.retimed > 0:
            lines.append(f"✓ Автоматически удлинено реплик: {task.retimed}")
        lines.append("")

    if task.auto_wrapped > 0:
        lines.append("── AUTO-WRAP ──")
        lines.append(f"Перенесено строк: {task.auto_wrapped}")
        lines.append("")

    untr = [r for r in rows if r.get("untranslated")]
    if untr:
        lines.append("── НЕПЕРЕВЕДЁННЫЕ (язык не совпал) ──")
        lines.append(f"Найдено: {len(untr)}")
        for r in untr[:10]:
            lines.append(f"  #{r['index']+1}: {r['translated'][:60]}")
        lines.append("")

    fb = [r for r in rows if r.get("fallback")]
    if fb:
        lines.append("── СБОЙ ДВИЖКА (отдан оригинал) ──")
        lines.append(f"Найдено: {len(fb)}")
        lines.append("  Попробуйте другой движок или повторите перевод.")
        for r in fb[:10]:
            lines.append(f"  #{r['index']+1}: {r['translated'][:60]}")
        lines.append("")

    cps = task.cps_stats or {}
    if cps.get("same_translation_diff_origin") or cps.get("consecutive_duplicates") or cps.get("untranslated_literal"):
        lines.append("── ДУБЛИКАТЫ ──")
        if cps.get("same_translation_diff_origin"):
            lines.append(f"Разные оригиналы → одинаковый перевод: {cps['same_translation_diff_origin']}")
        if cps.get("consecutive_duplicates"):
            lines.append(f"Подряд одинаковые: {cps['consecutive_duplicates']}")
        if cps.get("untranslated_literal"):
            lines.append(f"Оригинал == перевод: {cps['untranslated_literal']}")
        lines.append("")

    if task.tags_before > 0:
        lines.append("── ASS HEALTH CHECK ──")
        lines.append(f"Тегов до: {task.tags_before}, после: {task.tags_after}")
        lines.append("✓ Все теги сохранены" if task.styles_preserved else f"⚠ Потеряно тегов: {task.tags_before - task.tags_after}")
        lines.append("")

    long_lines = [r for r in rows if r.get("too_long")]
    if long_lines:
        lines.append("── ДЛИННЫЕ СТРОКИ ──")
        lines.append(f"Строк длиннее лимита: {len(long_lines)}")
        if task.ext == LRC_EXT:
            lines.append("  (LRC: длинные строки не переносятся автоматически — разбейте вручную)")
        for r in long_lines[:10]:
            lines.append(f"  #{r['index']+1}: {r['max_line']} симв. — {r['translated'][:50]}")
        lines.append("")

    if task.glossary:
        g_applied = cps.get("glossary_applied", 0)
        lines.append("── ГЛОССАРИЙ (применён) ──")
        lines.append(f"Строк с глоссарием: {g_applied}")
        for term, tr in list(task.glossary.items())[:15]:
            lines.append(f"  «{term}» → «{tr}»")
        lines.append("")

    lines.append("=" * 60)
    issue_idx = set()
    for r in rows:
        if r.get("too_long") or r.get("untranslated") or r.get("fallback") or r.get("duplicate"):
            issue_idx.add(r["index"])
    total_issues = len(issue_idx) + (0 if task.styles_preserved else 1)
    lines.append("✓ Серьёзных проблем не обнаружено" if total_issues == 0 else f"⚠ Найдено проблем: {total_issues}")
    lines.append("=" * 60)
    return "\n".join(lines)


def build_qc_html(task: Task) -> str:
    rows = task.structured
    cps = task.cps_stats or {}
    enc = task.encoding_info or {}
    issues = []
    if cps.get("same_translation_diff_origin"):
        issues.append(f"Разные оригиналы → одинаковый перевод: {cps['same_translation_diff_origin']}")
    if cps.get("consecutive_duplicates"):
        issues.append(f"Подряд одинаковые: {cps['consecutive_duplicates']}")
    if cps.get("untranslated_literal"):
        issues.append(f"Оригинал == перевод: {cps['untranslated_literal']}")
    if not task.styles_preserved:
        issues.append(f"Потеряно тегов ASS: {task.tags_before - task.tags_after}")
    if task.retimed:
        issues.append(f"Автоматически удлинено реплик: {task.retimed}")
    fb_count = sum(1 for r in rows if r.get("fallback"))
    if fb_count:
        issues.append(f"Сбой движка — отдан оригинал: {fb_count}")

    rows_html = []
    for r in rows:
        cls = ""
        if r.get("cps_flag") == "fast":
            cls = "row-fast"
        elif r.get("fallback"):
            cls = "row-fallback"
        elif r.get("is_literal_dup"):
            cls = "row-dup"
        elif r.get("untranslated"):
            cls = "row-untr"
        flags = []
        if r.get("retimed"):
            flags.append(f"<span class='b b-r'>retimed {r.get('cps_before')} → {r.get('cps_after')}</span>")
        if r.get("cps_flag") == "fast":
            flags.append(f"<span class='b b-r'>CPS {r['cps']}</span>")
        if r.get("fallback"):
            flags.append("<span class='b b-p'>сбой движка</span>")
        if r.get("is_literal_dup"):
            flags.append("<span class='b b-y'>не переведено</span>")
        if r.get("glossary_applied"):
            flags.append("<span class='b b-g'>глоссарий</span>")
        rows_html.append(
            f"<tr class='{cls}'><td>{r['index']+1}</td><td class='ts'>{r['time']}</td>"
            f"<td>{r['original'][:200]}</td><td>{r['translated'][:200]}<br>{' '.join(flags)}</td></tr>"
        )

    return f"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8"><title>QC — {task.filename}</title>
<style>
body{{font-family:-apple-system,sans-serif;background:#f7f8fb;padding:20px;color:#0f172a;max-width:1200px;margin:0 auto}}
h1{{font-size:22px;margin-bottom:12px}}
.summary{{background:#fff;border-radius:12px;padding:16px;margin-bottom:16px}}
.summary div{{font-size:14px;margin:6px 0}}
.summary .k{{color:#64748b;display:inline-block;min-width:220px}}
table{{width:100%;border-collapse:collapse;background:#fff;border-radius:12px;overflow:hidden;font-size:13px}}
th{{background:#f8fafc;padding:10px;text-align:left;border-bottom:1px solid #e2e8f0}}
td{{padding:8px 10px;border-bottom:1px solid #e2e8f0;vertical-align:top}}
.ts{{color:#64748b;font-family:monospace;font-size:11px;white-space:nowrap}}
.row-fast{{background:#fef2f2}}
.row-fallback{{background:#e0e7ff}}
.row-dup{{background:#fef3c7}}
.row-untr{{background:#fce7f3}}
.b{{display:inline-block;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:600;margin-right:4px}}
.b-r{{background:#fee2e2;color:#dc2626}}
.b-p{{background:#ddd6fe;color:#5b21b6}}
.b-y{{background:#fef3c7;color:#92400e}}
.b-g{{background:#d1fae5;color:#065f46}}
.issues{{background:#fff3cd;border:1px solid #ffc107;border-radius:8px;padding:10px;margin-bottom:16px}}
</style></head><body>
<h1>QC-отчёт: {task.filename}</h1>
<div class="summary">
<div><span class="k">Движок:</span><strong>{task.engine}</strong></div>
<div><span class="k">Формат:</span><strong>{task.ext}</strong></div>
<div><span class="k">Всего реплик:</span><strong>{len(rows)}</strong></div>
<div><span class="k">Средний CPS:</span><strong>{cps.get('avg', 0)}</strong></div>
<div><span class="k">Retimed:</span><strong>{cps.get('retimed', 0)}</strong></div>
<div><span class="k">Глоссарий:</span><strong>{cps.get('glossary_applied', 0)} строк</strong></div>
<div><span class="k">Кодировка:</span><strong>{enc.get('encoding', '?')}</strong>{' (UTF-8)' if enc.get('converted') else ''}</div>
<div><span class="k">Сбой движка:</span><strong>{fb_count} строк</strong></div>
</div>
{f"<div class='issues'>{'<br>'.join(issues)}</div>" if issues else ""}
<table><thead><tr><th>#</th><th>Тайм-код</th><th>Оригинал</th><th>Перевод</th></tr></thead>
<tbody>{''.join(rows_html)}</tbody></table>
</body></html>"""


# ============================================================
# Batch worker
# ============================================================
async def translate_batch(task_id, files_data, target_lang, output_format, bilingual, engine):
    task = TASKS[task_id]
    tmp_path = None
    try:
        cleanup_tasks()
        task.status = "preparing"
        task.engine = engine
        task.message = "Разбираем файл…"

        if len(files_data) == 1:
            task.original_bytes = files_data[0][0]
            task.original_filename = files_data[0][1]
        else:
            import zipfile
            buf = io.BytesIO()
            used = set()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for raw, name in files_data:
                    zf.writestr(unique_name(name, used), raw)
            task.original_bytes = buf.getvalue()
            task.original_filename = "originals.zip"

        parsed_all = []
        grand_total = 0
        failed = []
        for raw, name in files_data:
            try:
                ext, parsed, n, enc_info = await asyncio.to_thread(parse_file_to_events, raw, name)
                parsed_all.append((name, ext, parsed))
                grand_total += n
                if not task.encoding_info:
                    task.encoding_info = enc_info
            except ValueError as e:
                failed.append(str(e))
        if not parsed_all:
            raise ValueError("Ни один файл не удалось разобрать:\n" + "\n".join(failed))
        task.total = grand_total

        user_glossary = dict(task.glossary) if task.glossary else {}

        # Авто-глоссарий по умолчанию выключен ради скорости
        if ENABLE_AUTO_GLOSSARY and yandexgpt_client and (len(parsed_all) > 1 or grand_total > 20) and not task.cancelled:
            try:
                task.message = "Ищем повторяющиеся термины…"
                pseudo_rows = []
                for name, ext, parsed in parsed_all:
                    if ext == LRC_EXT:
                        for it in parsed:
                            pseudo_rows.append({"original": it.get("text", "")})
                    else:
                        for e in parsed:
                            if e.text.strip():
                                pseudo_rows.append({"original": strip_ass_tags(e.text)})
                total_chars = sum(len(r["original"]) for r in pseudo_rows)
                if total_chars <= 1_000_000 and len(pseudo_rows) <= 2000:
                    auto_terms = await asyncio.to_thread(extract_glossary_terms, pseudo_rows)
                    slots = GLOSSARY_MAX_TERMS - len(user_glossary)
                    terms_list = list(auto_terms.keys())[:slots] if slots > 0 else []
                    if terms_list and yandexgpt_client:
                        task.message = f"Глоссарий: {len(terms_list)} терминов…"
                        try:
                            translated_terms = await asyncio.wait_for(
                                translate_yandexgpt_batch(terms_list, target_lang, None, None, retries=0),
                                timeout=15.0,
                            )
                            for term, tr in zip(terms_list, translated_terms):
                                if tr and tr.strip() and tr.lower() != term.lower():
                                    user_glossary[term] = tr.strip()
                        except asyncio.TimeoutError:
                            log.warning("Глоссарий: таймаут 15 сек — пропускаем")
                        except Exception as e:
                            log.warning("Глоссарий: ошибка — %s", e)
            except Exception as e:
                log.warning("Glossary: fatal — %s", e)

        task.glossary = user_glossary
        task.status = "translating"
        task.message = "Переводим…"

        outputs = []
        all_rows = []
        offset = 0
        file_ranges: List[Tuple[str, int, int]] = []

        for name, ext, parsed in parsed_all:
            if task.cancelled:
                raise TaskCancelled()
            file_start = offset
            out_text, rows, _ = await translate_parsed(
                parsed, ext, target_lang, output_format, task, offset, grand_total, bilingual,
                user_glossary or None,
            )
            outputs.append((name, ext, out_text))
            all_rows.extend(rows)
            offset += len(rows)
            file_ranges.append((name, file_start, offset))
            # частичный предпросмотр по завершённым файлам
            task.structured = list(all_rows)
            task.structured_total = len(all_rows)
            task.progress = min(grand_total, offset)
            task.record_tick()

        task.file_ranges = file_ranges
        single_ext = parsed_all[0][1] if len(parsed_all) == 1 else ""
        ass_issues: List[str] = []
        if single_ext in (".ass", ".ssa") and outputs:
            ass_issues = validate_ass_sections(outputs[0][2])

        out_bytes: bytes
        if len(outputs) == 1:
            name, ext, out = outputs[0]
            base = name.rsplit(".", 1)[0]
            out_ext = ".txt" if output_format == "txt" else ext
            suffix = "_bilingual" if bilingual and output_format != "txt" else ""
            out_bytes = out.encode("utf-8")
            task.filename = f"{base}_{target_lang}_{engine}{suffix}{out_ext}"
        else:
            import zipfile
            buf = io.BytesIO()
            used = set()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for name, ext, out in outputs:
                    base = name.rsplit(".", 1)[0]
                    out_ext = ".txt" if output_format == "txt" else ext
                    suffix = "_bilingual" if bilingual and output_format != "txt" else ""
                    fname = unique_name(f"{base}_{target_lang}_{engine}{suffix}{out_ext}", used)
                    zf.writestr(fname, out)
            out_bytes = buf.getvalue()
            if len(out_bytes) > ZIP_MAX_SIZE:
                raise ValueError(f"Архив больше {ZIP_MAX_SIZE // (1024*1024)} МБ")
            task.filename = f"translated_{target_lang}_{engine}.zip"

        fd, tmp_path = tempfile.mkstemp(prefix=f"task_{task_id}_", suffix=".bin")
        with os.fdopen(fd, "wb") as f:
            f.write(out_bytes)
        task.output_path = tmp_path
        tmp_path = None

        task.structured = all_rows
        task.structured_total = len(all_rows)
        task.parsed_raw = parsed_all[0][2] if len(parsed_all) == 1 else None
        task.ext = single_ext
        task.output_format = output_format
        task.bilingual = bilingual
        if task.tags_before > 0:
            task.styles_preserved = (task.tags_before == task.tags_after)

        cps_values = [r["cps"] for r in all_rows if r.get("cps", 0) > 0]
        dup_stats = {
            "same_translation_diff_origin": sum(1 for r in all_rows if r.get("is_translation_dup")),
            "consecutive_duplicates": sum(1 for r in all_rows if r.get("is_consecutive_dup")),
            "untranslated_literal": sum(1 for r in all_rows if r.get("is_literal_dup")),
        }
        task.cps_stats = {
            "avg": round(sum(cps_values) / len(cps_values), 1) if cps_values else 0,
            "too_fast": sum(1 for r in all_rows if r.get("cps_flag") == "fast"),
            "too_slow": sum(1 for r in all_rows if r.get("cps_flag") == "slow"),
            "too_long": sum(1 for r in all_rows if r.get("too_long")),
            "auto_wrapped": task.auto_wrapped,
            "retimed": task.retimed,
            "glossary_applied": sum(1 for r in all_rows if r.get("glossary_applied")),
            "fallback_count": sum(1 for r in all_rows if r.get("fallback")),
            "ass_issues": ass_issues,
            **dup_stats,
        }
        task.progress = grand_total
        task.status = "done"
        task.message = "Готово" + (f" (ошибок: {len(failed)})" if failed else "")
        log.info(
            "Batch %s done: engine=%s, retimed=%d, fallback=%d, lines=%d",
            task_id, engine, task.retimed, task.cps_stats["fallback_count"], len(all_rows),
        )
    except TaskCancelled:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
        task.status = "error"
        task.error = "Отменено пользователем"
        task.message = "Отменено"
    except Exception as e:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
        task.status = "error"
        task.error = str(e)
        task.message = f"Ошибка: {e}"
        log.exception("Batch %s failed", task_id)


# ============================================================
# Webhook helpers
# ============================================================
def _check_yookassa_ip(request):
    fwd = request.headers.get("x-forwarded-for", "")
    ip_str = fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "")
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return any(ip in net for net in YOOKASSA_ALLOWED_NETS)


async def _verify_payment(pid):
    try:
        return await asyncio.to_thread(Payment.find_one, pid)
    except Exception as e:
        log.warning("Payment verify %s: %s", pid, e)
        return None


# ============================================================
# Endpoints
# ============================================================
@app.get("/health")
async def health():
    return {
        "status": "ok",
        "time": datetime.now().isoformat(),
        "payments": PAYMENTS_ENABLED,
        "engines": {"yandexgpt": bool(yandexgpt_client), "gigachat": bool(cloudru_client)},
        "model": YC_MODEL,
        "batch": YANDEX_BATCH_SIZE,
        "concurrency": YANDEX_CONCURRENCY,
    }


@app.get("/robots.txt", response_class=PlainTextResponse, include_in_schema=False)
async def robots_txt():
    return "\n".join([
        "User-agent: *",
        "Disallow: /health",
        "Disallow: /progress/",
        "Disallow: /download/",
        "Disallow: /download-with-edits/",
        "Disallow: /download-original/",
        "Disallow: /preview/",
        "Disallow: /yookassa-webhook/",
        "Disallow: /qc-report/",
        "Disallow: /cancel/",
        "",
        f"Sitemap: {BASE_URL}/sitemap.xml",
    ])


@app.get("/sitemap.xml", include_in_schema=False)
async def sitemap_xml():
    today = datetime.now().date().isoformat()
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
        f'<url><loc>{xml_escape(BASE_URL)}/</loc><lastmod>{today}</lastmod><priority>1.0</priority></url>',
    ]
    for p in SEO_PAGES.values():
        parts.append(
            f'<url><loc>{xml_escape(BASE_URL + p["path"])}</loc><lastmod>{today}</lastmod><priority>0.8</priority></url>'
        )
    parts.append('</urlset>')
    return Response(content="\n".join(parts), media_type="application/xml")


def ensure_sid(response, sid):
    if sid:
        return sid
    new_sid = uuid.uuid4().hex
    response.set_cookie("sid", new_sid, max_age=60 * 60 * 24 * 365, httponly=True, samesite="lax", secure=IS_HTTPS)
    return new_sid


@app.get("/", response_class=HTMLResponse)
async def index(request: Request, response: Response, sid: Optional[str] = Cookie(None)):
    sid = ensure_sid(response, sid)
    user = get_or_create_user(sid)
    return templates.TemplateResponse("index.html", {
        "request": request,
        "languages": LANGUAGES,
        "engines": ENGINES,
        "unlimited": is_unlimited(sid),
        "free_trials_used": user["free_trials_used"],
        "free_trials_total": FREE_TRIALS,
        "trials_left": max(0, FREE_TRIALS - user["free_trials_used"]),
        "canonical_url": f"{BASE_URL}/",
        "max_files": MAX_FILES_PER_REQUEST,
        "payments_enabled": PAYMENTS_ENABLED,
        "yandexgpt_available": bool(yandexgpt_client),
        "gigachat_available": bool(cloudru_client),
    })


@app.get("/info", response_class=HTMLResponse)
async def info_page(request: Request):
    return templates.TemplateResponse("info.html", {"request": request})


@app.get("/translate-{fmt}", response_class=HTMLResponse)
async def seo_landing(fmt: str, request: Request, response: Response, sid: Optional[str] = Cookie(None)):
    page = SEO_PAGES.get(fmt)
    if not page:
        raise HTTPException(404)
    sid = ensure_sid(response, sid)
    user = get_or_create_user(sid)
    return templates.TemplateResponse("translate_format.html", {
        "request": request,
        "languages": LANGUAGES,
        "engines": ENGINES,
        "unlimited": is_unlimited(sid),
        "free_trials_used": user["free_trials_used"],
        "free_trials_total": FREE_TRIALS,
        "trials_left": max(0, FREE_TRIALS - user["free_trials_used"]),
        "canonical_url": BASE_URL + page["path"],
        "page": page,
        "seo_pages": SEO_PAGES,
        "max_files": MAX_FILES_PER_REQUEST,
        "payments_enabled": PAYMENTS_ENABLED,
        "yandexgpt_available": bool(yandexgpt_client),
        "gigachat_available": bool(cloudru_client),
    })


@app.post("/start")
@limiter.limit("20/minute")
async def start(
    request: Request,
    response: Response,
    files: List[UploadFile] = File(...),
    target_lang: str = Form(...),
    output_format: str = Form("original"),
    bilingual: str = Form("0"),
    engine: str = Form("yandexgpt"),
    glossary_json: str = Form("{}"),
    sid: Optional[str] = Cookie(None),
):
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > MAX_CONTENT_LENGTH:
        raise HTTPException(413, detail={
            "message": f"Запрос больше {MAX_CONTENT_LENGTH // (1024*1024)} МБ",
            "action": "split_files",
        })

    sid = ensure_sid(response, sid)
    user = get_or_create_user(sid)

    if engine not in ENGINES:
        raise HTTPException(400, detail={"message": "Неизвестный движок", "action": "reload"})
    if engine == "yandexgpt" and not yandexgpt_client:
        raise HTTPException(503, detail={"message": "YandexGPT не настроен", "action": "switch_engine"})
    if engine == "gigachat" and not cloudru_client:
        raise HTTPException(503, detail={"message": "GigaChat не настроен", "action": "switch_engine"})
    if engine == "hybrid" and not (yandexgpt_client and cloudru_client):
        raise HTTPException(503, detail={"message": "Гибрид недоступен", "action": "switch_engine"})
    if not files:
        raise HTTPException(400, detail={"message": "Не выбрано ни одного файла", "action": "upload"})
    if len(files) > MAX_FILES_PER_REQUEST:
        raise HTTPException(400, detail={"message": f"Максимум {MAX_FILES_PER_REQUEST} файлов", "action": "split_files"})
    if target_lang not in LANGUAGES:
        raise HTTPException(400, detail={"message": "Неподдерживаемый язык", "action": "reload"})
    if output_format not in ("original", "txt"):
        raise HTTPException(400, detail={"message": "Некорректный формат", "action": "reload"})

    user_glossary: Dict[str, str] = {}
    try:
        parsed_g = json.loads(glossary_json) if glossary_json else {}
        if isinstance(parsed_g, dict):
            for k, v in parsed_g.items():
                k_s, v_s = str(k).strip()[:100], str(v).strip()[:200]
                if k_s and v_s and len(user_glossary) < GLOSSARY_MAX_TERMS:
                    user_glossary[k_s] = v_s
    except Exception:
        pass

    is_bilingual = bilingual in ("1", "true", "on")
    files_data = []
    total_size = 0
    for f in files:
        name = sanitize_filename(f.filename or "")
        if "." not in name:
            raise HTTPException(400, detail={"message": f"{name}: нет расширения", "action": "replace_file"})
        ext = "." + name.rsplit(".", 1)[-1].lower()
        if ext not in SUPPORTED_EXT:
            raise HTTPException(400, detail={"message": f"{name}: формат не поддерживается", "action": "replace_file"})
        raw = await f.read()
        if not raw:
            raise HTTPException(400, detail={"message": f"{name}: пустой файл", "action": "replace_file"})
        if len(raw) > MAX_FILE_SIZE:
            mb = len(raw) / (1024 * 1024)
            raise HTTPException(413, detail={
                "message": f"{name}: {mb:.1f} МБ, лимит {MAX_FILE_SIZE // (1024*1024)} МБ",
                "action": "replace_file",
            })
        total_size += len(raw)
        if total_size > MAX_TOTAL_SIZE:
            raise HTTPException(413, detail={"message": "Суммарно >20 МБ", "action": "split_files"})
        files_data.append((raw, name))

    # грубая проверка объёма без повторного тяжёлого парсинга
    rough_lines = sum(raw.count(b"\n") for raw, _ in files_data)
    if rough_lines > MAX_INPUT_LINES * 6 * len(files_data):
        raise HTTPException(400, detail={
            "message": "Слишком много строк. Разбейте на файлы поменьше.",
            "action": "split_files",
        })

    if not is_unlimited(sid):
        if not try_consume_trial(sid):
            if PAYMENTS_ENABLED:
                raise HTTPException(403, detail={
                    "message": "Бесплатные попытки исчерпаны. Оформите подписку за 299 ₽ на 30 дней.",
                    "note": "Ваш файл не потерян — он останется на этой странице.",
                    "action": "pay",
                    "payment_url": "/create-payment",
                })
            else:
                raise HTTPException(403, detail={
                    "message": "Бесплатные попытки исчерпаны. Платежи временно недоступны.",
                    "action": "wait",
                })

    cleanup_tasks()
    task_id = uuid.uuid4().hex
    new_task = Task(sid=sid)
    new_task.status = "preparing"
    new_task.message = "Разбираем файл…"
    if user_glossary:
        new_task.glossary = user_glossary
    TASKS[task_id] = new_task
    asyncio.create_task(translate_batch(task_id, files_data, target_lang, output_format, is_bilingual, engine))
    return {
        "task_id": task_id,
        "status": "preparing",
        "message": "Разбираем файл…",
        "files_count": len(files_data),
        "total_size_mb": round(total_size / (1024 * 1024), 1),
        "trials_left": trials_left_for(sid),
    }


@app.post("/start-video")
@limiter.limit("5/minute")
async def start_video(
    request: Request,
    response: Response,
    file: UploadFile = File(...),
    target_lang: str = Form(...),
    output_format: str = Form("original"),
    bilingual: str = Form("0"),
    engine: str = Form("yandexgpt"),
    sid: Optional[str] = Cookie(None),
):
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > MAX_VIDEO_SIZE + 5 * 1024 * 1024:
        raise HTTPException(413, detail={"message": "Видео слишком большое", "action": "replace_file"})
    sid = ensure_sid(response, sid)
    user = get_or_create_user(sid)

    if engine not in ENGINES:
        raise HTTPException(400, detail={"message": "Неизвестный движок", "action": "reload"})
    if engine == "yandexgpt" and not yandexgpt_client:
        raise HTTPException(503, detail={"message": "YandexGPT не настроен", "action": "switch_engine"})
    if engine == "gigachat" and not cloudru_client:
        raise HTTPException(503, detail={"message": "GigaChat не настроен", "action": "switch_engine"})
    if engine == "hybrid" and not (yandexgpt_client and cloudru_client):
        raise HTTPException(503, detail={"message": "Гибрид недоступен", "action": "switch_engine"})

    name = sanitize_filename(file.filename or "")
    ext = "." + name.rsplit(".", 1)[-1].lower()
    if ext not in VIDEO_AUDIO_EXTS:
        raise HTTPException(400, detail={"message": f"{name}: нужен видео- или аудиофайл", "action": "replace_file"})
    raw = await file.read()
    if not raw:
        raise HTTPException(400, detail={"message": "Пустой файл", "action": "replace_file"})
    if len(raw) > MAX_VIDEO_SIZE:
        raise HTTPException(413, detail={
            "message": f"{name}: больше {MAX_VIDEO_SIZE // (1024*1024)} МБ",
            "action": "replace_file",
        })

    try:
        from media_processing import video_to_srt
        srt_bytes, info = await video_to_srt(raw, name, target_lang)
    except Exception as e:
        raise HTTPException(400, detail={"message": f"Распознавание речи: {e}", "action": "replace_file"})

    if not is_unlimited(sid):
        if not try_consume_trial(sid):
            if PAYMENTS_ENABLED:
                raise HTTPException(403, detail={
                    "message": "Бесплатные попытки исчерпаны.",
                    "note": "Ваш файл не потерян.",
                    "action": "pay",
                    "payment_url": "/create-payment",
                })
            else:
                raise HTTPException(403, detail={"message": "Бесплатные попытки исчерпаны.", "action": "wait"})

    cleanup_tasks()
    task_id = uuid.uuid4().hex
    base = name.rsplit(".", 1)[0]
    files_data = [(srt_bytes, f"{base}.srt")]
    new_task = Task(sid=sid)
    new_task.status = "preparing"
    new_task.message = "Разбираем файл…"
    TASKS[task_id] = new_task
    asyncio.create_task(
        translate_batch(task_id, files_data, target_lang, output_format, bilingual in ("1", "true", "on"), engine)
    )
    return {
        "task_id": task_id,
        "source": "whisper",
        "info": info,
        "status": "preparing",
        "message": "Распознано, разбираем…",
        "trials_left": trials_left_for(sid),
    }


@app.get("/progress/{task_id}")
async def progress(task_id: str, sid: Optional[str] = Cookie(None)):
    task = _check_task(task_id, sid)

    async def stream():
        last_sent = None
        last_ping = time.time()
        while True:
            now = time.time()
            if now - last_ping >= 10.0:
                yield ": ping\n\n"
                last_ping = now
            trials_now = trials_left_for(sid)
            cur = (task.progress, task.total, task.status, task.message, task.error, trials_now)
            if cur != last_sent:
                last_sent = cur
                payload = {
                    "type": "update",
                    "status": task.status,
                    "progress": task.progress,
                    "total": task.total,
                    "message": task.message,
                    "error": task.error,
                    "eta": task.get_eta_smart(),
                    "current_file": _current_file_name(task),
                    "trials_left": trials_now,
                    "rows_done": task.structured_total or len(task.structured),
                }
                yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
            if task.status in ("done", "error"):
                break
            await asyncio.sleep(0.25)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/preview/{task_id}")
@limiter.limit("60/minute")
async def preview(task_id: str, request: Request, sid: Optional[str] = Cookie(None)):
    task = _check_task(task_id, sid)
    if task.status not in ("translating", "done"):
        raise HTTPException(400, "Не готово")

    packet_report = []
    if task.file_ranges and len(task.file_ranges) > 1:
        for n, s, e in task.file_ranges:
            packet_report.append({
                "name": n,
                "lines": e - s,
                "issues": sum(
                    1 for r in task.structured
                    if s <= r["index"] < e
                    and (r.get("too_long") or r.get("untranslated") or r.get("fallback") or r.get("duplicate"))
                ),
            })

    return {
        "task_id": task_id,
        "ext": task.ext,
        "bilingual": task.bilingual,
        "engine": task.engine,
        "filename": task.filename,
        "has_original": bool(task.original_bytes),
        "editable": task.parsed_raw is not None and task.status == "done",
        "status": task.status,
        "rows": task.structured[:200],
        "rows_total": task.structured_total or len(task.structured),
        "stats": {
            "total": len(task.structured),
            "warnings": sum(1 for r in task.structured if r.get("too_long")),
            "tags_before": task.tags_before,
            "tags_after": task.tags_after,
            "styles_preserved": task.styles_preserved,
            "lrc_precision": task.ext == LRC_EXT,
            "cps": task.cps_stats,
            "glossary": task.glossary,
            "encoding": task.encoding_info,
            "packet_report": packet_report,
        },
    }


@app.get("/qc-report/{task_id}")
@limiter.limit("20/minute")
async def qc_report(task_id: str, request: Request, fmt: str = "txt", sid: Optional[str] = Cookie(None)):
    task = _check_task(task_id, sid)
    if task.status != "done":
        raise HTTPException(400, "Не готово")
    if fmt == "html":
        return HTMLResponse(build_qc_html(task))
    report = build_qc_report(task)
    base = task.filename.rsplit(".", 1)[0]
    return StreamingResponse(
        io.BytesIO(report.encode("utf-8")),
        media_type="text/plain",
        headers={"Content-Disposition": _cd_header(f"QC_{base}.txt")},
    )


def _read_output(task: Task) -> bytes:
    if not task.output_path or not os.path.exists(task.output_path):
        raise HTTPException(404, "Результат не найден (истёк)")
    with open(task.output_path, "rb") as f:
        return f.read()


@app.get("/download/{task_id}")
@limiter.limit("30/minute")
async def download(task_id: str, request: Request, sid: Optional[str] = Cookie(None)):
    task = _check_task(task_id, sid)
    if task.status != "done":
        raise HTTPException(400, "Не готово")
    data = _read_output(task)
    return StreamingResponse(
        io.BytesIO(data),
        media_type="application/octet-stream",
        headers={"Content-Disposition": _cd_header(task.filename)},
    )


@app.get("/download-original/{task_id}")
@limiter.limit("30/minute")
async def download_original(task_id: str, request: Request, sid: Optional[str] = Cookie(None)):
    task = _check_task(task_id, sid)
    if not task.original_bytes:
        raise HTTPException(404, "Оригинал недоступен")
    return StreamingResponse(
        io.BytesIO(task.original_bytes),
        media_type="application/octet-stream",
        headers={"Content-Disposition": _cd_header(task.original_filename)},
    )


@app.post("/cancel/{task_id}")
@limiter.limit("30/minute")
async def cancel_task(task_id: str, request: Request, sid: Optional[str] = Cookie(None)):
    task = _check_task(task_id, sid)
    if task.status in ("done", "error"):
        raise HTTPException(400, "Задача уже завершена")
    task.cancelled = True
    return {"status": "cancelling"}


@app.post("/download-with-edits/{task_id}")
@limiter.limit("30/minute")
async def download_with_edits(task_id: str, request: Request, sid: Optional[str] = Cookie(None)):
    task = _check_task(task_id, sid)
    if task.status != "done":
        raise HTTPException(400, "Не готово")
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > MAX_EDITS_SIZE:
        raise HTTPException(413, "Правки слишком большие")
    if task.parsed_raw is None:
        data = _read_output(task)
        return StreamingResponse(
            io.BytesIO(data),
            media_type="application/octet-stream",
            headers={"Content-Disposition": _cd_header(task.filename)},
        )
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    raw_edits = body.get("edits", {})
    if not isinstance(raw_edits, dict):
        raise HTTPException(400, "edits должен быть объектом")
    edits = {str(k): str(v)[:2000] for k, v in raw_edits.items()}
    try:
        time_shift_ms = int(body.get("time_shift_ms", 0))
    except (TypeError, ValueError):
        time_shift_ms = 0
    time_shift_ms = max(-3600000, min(3600000, time_shift_ms))

    ext, parsed, rows, bilingual = task.ext, task.parsed_raw, task.structured, task.bilingual
    if ext == LRC_EXT:
        new_lines = []
        for i, item in enumerate(parsed):
            key = str(i)
            new_text = edits.get(key, rows[i]["translated"])
            times = list(item["times"])
            if time_shift_ms:
                times = [max(0, t + time_shift_ms) for t in times]
            new_lines.append({
                "times": times,
                "precisions": item.get("precisions", [2] * len(item["times"])),
                "text": new_text,
                "original": rows[i]["original"],
            })
        if task.output_format == "txt":
            out = "\n".join(
                (f"{it['original']}\n{it['text']}" if bilingual else it["text"])
                for it in new_lines if it["text"].strip()
            )
        else:
            out = compose_lrc(new_lines, bilingual=bilingual)
    else:
        out_subs = copy.deepcopy(parsed)
        events = [e for e in out_subs if e.text.strip()]
        sep = _bilingual_sep(ext)
        for i, ev in enumerate(events):
            key = str(i)
            new_text = edits[key] if key in edits else ev.text
            if bilingual:
                ev.text = f"{rows[i]['original']}{sep}{new_text}"
            else:
                ev.text = new_text
            if time_shift_ms:
                shift = timedelta(milliseconds=time_shift_ms)
                ev.start = max(timedelta(0), _ensure_td(ev.start) + shift)
                ev.end = max(timedelta(0), _ensure_td(ev.end) + shift)
                if ev.end < ev.start:
                    ev.end = ev.start + timedelta(milliseconds=500)
        for ev in events:
            ev.start = _ensure_td(ev.start)
            ev.end = _ensure_td(ev.end)
            _ev_to_ms(ev)
        if task.output_format == "txt":
            out = "\n".join(
                (f"{rows[i]['original']}\n{edits.get(str(i), rows[i]['translated'])}" if bilingual
                 else edits.get(str(i), rows[i]['translated']))
                for i in range(len(rows))
            )
        else:
            out = out_subs.to_string(format_=PYSUBS2_FORMATS[ext])

    base = task.filename.rsplit(".", 1)[0]
    ext_out = ".txt" if task.output_format == "txt" else ext
    suffix = f"_shift{time_shift_ms:+d}ms" if time_shift_ms else ""
    filename = f"{base}_edited{suffix}{ext_out}" if not task.filename.endswith(".zip") else task.filename
    return StreamingResponse(
        io.BytesIO(out.encode("utf-8")),
        media_type="application/octet-stream",
        headers={"Content-Disposition": _cd_header(filename)},
    )


@app.post("/create-payment")
@limiter.limit("5/minute")
async def create_payment(request: Request, response: Response, email: str = Form(""),
                         sid: Optional[str] = Cookie(None)):
    if not PAYMENTS_ENABLED:
        raise HTTPException(503, "Платежи не настроены")
    sid = ensure_sid(response, sid)
    if email:
        with get_db() as conn:
            conn.execute(
                """INSERT INTO users (session_id, email, files_today, day, free_trials_used)
                   VALUES (?, ?, 0, ?, 0)
                   ON CONFLICT(session_id) DO UPDATE SET email = excluded.email""",
                (sid, email.strip().lower(), datetime.now().date().isoformat()),
            )
    if is_unlimited(sid):
        raise HTTPException(400, "У вас уже есть подписка")
    if _has_active_payment(sid):
        raise HTTPException(429, "Незавершённый платёж")
    async with _payment_lock_obj:
        now = time.time()
        if _payment_locks.get(sid, 0) > now:
            raise HTTPException(429, "Подождите")
        _payment_locks[sid] = now + _PAYMENT_LOCK_TTL
        try:
            idempotence_key = f"{sid}:{datetime.now().date().isoformat()}"
            payment = await asyncio.to_thread(Payment.create, {
                "amount": {"value": PRICE_RUB, "currency": "RUB"},
                "confirmation": {"type": "redirect", "return_url": f"{BASE_URL}/payment-success"},
                "capture": True,
                "description": f"Подписка на {UNLIMITED_DAYS} дней",
                "metadata": {"session_id": sid},
                "receipt": {
                    "customer": {"email": email or "test@test.ru"},
                    "items": [{
                        "description": "Подписка",
                        "quantity": "1.00",
                        "amount": {"value": PRICE_RUB, "currency": "RUB"},
                        "vat_code": 1,
                    }],
                },
            }, idempotence_key)
            with get_db() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO payments (payment_id, session_id, status, amount) VALUES (?, ?, ?, ?)",
                    (payment.id, sid, payment.status, PRICE_RUB),
                )
            return {"confirmation_url": payment.confirmation.confirmation_url, "payment_id": payment.id}
        finally:
            _payment_locks.pop(sid, None)


@app.post("/yookassa-webhook/{token}")
async def yookassa_webhook(token: str, request: Request):
    if not PAYMENTS_ENABLED:
        raise HTTPException(503)
    if not _check_yookassa_ip(request):
        raise HTTPException(403, "IP not allowed")
    if not YOOKASSA_WEBHOOK_SECRET or not compare_digest(token, YOOKASSA_WEBHOOK_SECRET):
        raise HTTPException(403, "Invalid token")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400)
    if body.get("event") != "payment.succeeded":
        return {"status": "ignored"}
    pid = body.get("object", {}).get("id")
    if not pid:
        return {"status": "ignored"}
    with get_db() as conn:
        row = conn.execute("SELECT * FROM payments WHERE payment_id = ?", (pid,)).fetchone()
    if not row:
        return {"status": "ignored"}
    real = await _verify_payment(pid)
    if not real or real.status != "succeeded":
        return {"status": "not-succeeded"}
    real_amount = getattr(getattr(real, "amount", None), "value", None)
    real_currency = getattr(getattr(real, "amount", None), "currency", None)
    if real_amount is None:
        raise HTTPException(400, "No amount")
    try:
        if Decimal(str(real_amount)) != Decimal(PRICE_RUB):
            log.error("Amount mismatch: got %s, expected %s", real_amount, PRICE_RUB)
            raise HTTPException(400, "Amount mismatch")
    except (InvalidOperation, ValueError):
        raise HTTPException(400, "Amount validation error")
    if real_currency != "RUB":
        raise HTTPException(400, "Currency mismatch")
    meta_sid = (real.metadata or {}).get("session_id") if hasattr(real, "metadata") else None
    if meta_sid and meta_sid != row["session_id"]:
        raise HTTPException(400, "Metadata mismatch")
    activate_unlimited(row["session_id"])
    with get_db() as conn:
        conn.execute(
            "UPDATE payments SET status='succeeded', updated_at=CURRENT_TIMESTAMP WHERE payment_id=?",
            (pid,),
        )
    return {"status": "ok"}


@app.post("/recover-access")
async def recover_access(response: Response, email: str = Form(...)):
    email_clean = email.strip().lower()
    with get_db() as conn:
        row = conn.execute(
            "SELECT session_id FROM users WHERE email = ? AND unlimited_until > ?",
            (email_clean, datetime.now().isoformat()),
        ).fetchone()
    if row:
        response.set_cookie(
            "sid", row["session_id"], max_age=60 * 60 * 24 * 365,
            httponly=True, samesite="lax", secure=IS_HTTPS,
        )
        return {"status": "ok", "message": "Доступ восстановлен!"}
    raise HTTPException(404, "Подписка с таким email не найдена или истекла")


@app.get("/payment-success", response_class=HTMLResponse)
async def payment_success(request: Request, response: Response, sid: Optional[str] = Cookie(None)):
    sid = ensure_sid(response, sid)
    if PAYMENTS_ENABLED and not is_unlimited(sid):
        with get_db() as conn:
            pending = conn.execute(
                "SELECT payment_id FROM payments WHERE status='pending' AND session_id=? ORDER BY created_at DESC LIMIT 3",
                (sid,),
            ).fetchall()
        for row in pending:
            real = await _verify_payment(row["payment_id"])
            if real and real.status == "succeeded":
                real_amount = getattr(getattr(real, "amount", None), "value", None)
                if real_amount:
                    try:
                        if Decimal(str(real_amount)) == Decimal(PRICE_RUB):
                            activate_unlimited(sid)
                            break
                    except (InvalidOperation, ValueError):
                        pass
    return templates.TemplateResponse("success.html", {"request": request, "unlimited": is_unlimited(sid)})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=False)
