import io, os, re, json, uuid, time, copy, hashlib, logging, asyncio, ipaddress, types, socket
import shutil
import glob
import contextlib, tempfile, unicodedata, random, importlib.util
import sqlite3
import inspect
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from hmac import compare_digest
from typing import Dict, List, Optional, Tuple, Any
from urllib.parse import quote, urlsplit
from xml.sax.saxutils import escape as xml_escape
from html import escape as html_escape

import pysubs2
import sentry_sdk
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.logging import LoggingIntegration

from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request, Cookie
from fastapi.responses import HTMLResponse, StreamingResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from openai import AsyncOpenAI
import httpx

from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from yookassa import Payment, Configuration

from database import init_db, get_db
from subtitle_utils import (ASS_TAG_RE, BRACE_RE, _NUM_LINE_RE, _NUM_LINE_RE2, _NOISE_RE, _UNTRANSLATED_WHITELIST_RE, strip_ass_tags, count_ass_tags, protect_tags, restore_tags, _parse_numbered_lines, auto_wrap, _hard_wrap, detect_untranslated, sanitize_filename, unique_name, normalize_srt_timestamps, decode_bytes_detailed, decode_bytes, _strip_n, calculate_cps)



# redeem_code_atomic появился позже; старый database.py не должен ронять импорт
try:
    from database import redeem_code_atomic as _redeem_atomic_fs
    _REDEEM_ATOMIC_OK = True
except Exception:
    _redeem_atomic_fs = None
    _REDEEM_ATOMIC_OK = False


def redeem_code_atomic(code: str, sid: str, days: int):
    if not _REDEEM_ATOMIC_OK or _redeem_atomic_fs is None:
        raise RuntimeError("database.py не поддерживает атомарное погашение кода")
    return _redeem_atomic_fs(code, sid, days)


# --- reviews (database.py без таблицы reviews не должен ронять импорт) -----
try:
    from database import (
        add_review as _add_review_fs,
        get_review_for_task as _review_for_task_fs,
        review_stats as _review_stats_fs,
        list_reviews as _list_reviews_fs,
    )
    _REVIEWS_DB_OK = True
except Exception:
    _add_review_fs = None
    _review_for_task_fs = None
    _review_stats_fs = None
    _list_reviews_fs = None
    _REVIEWS_DB_OK = False

REVIEWS_ENABLED = _REVIEWS_DB_OK


def _review_add(task_id: str, sid: str, rating: int, text: str, engine: str, target_lang: str, rows: int) -> dict:
    if not _REVIEWS_DB_OK or _add_review_fs is None:
        return {"ok": False, "reason": "disabled"}
    try:
        return _add_review_fs(task_id, sid, rating, text, engine, target_lang, rows)
    except Exception as e:
        log.warning("review add: %s", e)
        return {"ok": False, "reason": "db"}


def _review_stats(by_engine: bool = False) -> dict:
    if not _REVIEWS_DB_OK or _review_stats_fs is None:
        return {"count": 0, "avg": 0.0, "dist": {}, "engines": []}
    try:
        return _review_stats_fs(by_engine=by_engine)
    except Exception:
        return {"count": 0, "avg": 0.0, "dist": {}, "engines": []}


def _review_list(limit: int = 50, offset: int = 0) -> list:
    if not _REVIEWS_DB_OK or _list_reviews_fs is None:
        return []
    try:
        return _list_reviews_fs(limit=limit, offset=offset)
    except Exception:
        return []


def _review_for_task(task_id: str):
    if not _REVIEWS_DB_OK or _review_for_task_fs is None:
        return None
    try:
        return _review_for_task_fs(task_id)
    except Exception:
        return None


try:
    from database import (
        create_access_code as _create_code_fs,
        find_access_code as _find_code_fs,
        mark_code_used as _mark_code_fs,
        get_code_for_session as _code_for_session_fs,
    )
    _ACCESS_CODE_DB_OK = True
except Exception:
    _create_code_fs = _find_code_fs = _mark_code_fs = _code_for_session_fs = None
    _ACCESS_CODE_DB_OK = False


def create_access_code(session_id: str, email: str = "", days: int = 30) -> str:
    if not _ACCESS_CODE_DB_OK or _create_code_fs is None:
        raise RuntimeError("database.py не поддерживает коды доступа")
    return _create_code_fs(session_id, email, days)


def find_access_code(code: str):
    if not _ACCESS_CODE_DB_OK or _find_code_fs is None:
        raise RuntimeError("database.py не поддерживает коды доступа")
    return _find_code_fs(code)


def mark_code_used(code: str, used_by: str = "") -> bool:
    if not _ACCESS_CODE_DB_OK or _mark_code_fs is None:
        raise RuntimeError("database.py не поддерживает коды доступа")
    return _mark_code_fs(code, used_by)


def get_code_for_session(session_id: str):
    if not _ACCESS_CODE_DB_OK or _code_for_session_fs is None:
        raise RuntimeError("database.py не поддерживает коды доступа")
    return _code_for_session_fs(session_id)
try:
    with open(__file__, encoding="utf-8") as _lines_f:
        _APP_LINES = sum(1 for _ in _lines_f)
except Exception:
    _APP_LINES = 0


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


os.makedirs("templates", exist_ok=True)
os.makedirs("static", exist_ok=True)

_STUB_BASE = """<!DOCTYPE html><html lang="ru"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>{% block title %}Переводчик{% endblock %}</title>
<style>:root{--bg:#f5f7fb;--card:#fff;--text:#1b2430;--muted:#6b7785;--accent:#2563eb;--border:#e3e8ef}*{box-sizing:border-box;margin:0;padding:0}body{font-family:-apple-system,sans-serif;background:var(--bg);color:var(--text);line-height:1.6;padding:16px}.wrap{max-width:760px;margin:0 auto}header{padding:24px 0;text-align:center}header h1{font-size:24px;margin-bottom:8px}header p{color:var(--muted);font-size:15px}.card{background:var(--card);border:1px solid var(--border);border-radius:16px;padding:22px;margin-top:16px}input,select,textarea{width:100%;padding:12px 14px;font-size:15px;border:1px solid var(--border);border-radius:10px;margin-top:8px;font-family:inherit;background:#fff}button{width:100%;padding:14px;font-size:16px;font-weight:700;color:#fff;background:var(--accent);border:none;border-radius:12px;cursor:pointer;margin-top:18px}button:disabled{opacity:.5;cursor:not-allowed}#progress{margin-top:12px;font-size:13px;color:var(--muted);text-align:center}footer{text-align:center;padding:20px 0;color:var(--muted);font-size:13px}footer a{color:var(--muted);text-decoration:none}</style></head>
<body><div class="wrap">{% block content %}{% endblock %}<footer><a href="/info">Информация</a></footer></div>{% block scripts %}{% endblock %}</body></html>"""

CONTACT_EMAIL = _clean_env("CONTACT_EMAIL")
INN = _clean_env("INN")
_STUB_INFO = """{% extends "base.html" %}{% block title %}Информация{% endblock %}{% block content %}<header><h1>Информация</h1><p>Контакты</p></header><div class="card"><p style="margin-bottom:12px"><strong>Email:</strong> <a href="mailto:{{ contact_email or "support@example.com" }}" style="color:var(--accent);word-break:break-all">{{ contact_email or "support@example.com" }}</a></p>{% if inn %}<p><strong>ИНН:</strong> {{ inn }}</p>{% endif %}</div>{% endblock %}"""

_STUB_INDEX = """{% extends "base.html" %}{% block title %}Переводчик{% endblock %}{% block content %}<header><h1>Переводчик субтитров</h1></header><div class="card"><p style="font-size:14px"><strong>Услуга:</strong> онлайн-перевод субтитров.</p><p style="font-size:15px;font-weight:700;margin-top:8px">Подписка «Безлимит на 30 дней» — 299 ₽</p></div><div class="card"><form id="form" enctype="multipart/form-data"><input type="file" name="files" multiple required><select name="target_lang">{% for code, name in languages.items() %}<option value="{{ code }}">{{ name }}</option>{% endfor %}</select><button type="submit">Перевести</button></form><div id="progress"></div></div>{% endblock %}"""

_STUB_TRANSLATE = """{% extends "base.html" %}{% block title %}{{ page.title }}{% endblock %}{% block content %}<header><h1>{{ page.h1 }}</h1><p>{{ page.lead }}</p></header><div class="card"><form id="form" enctype="multipart/form-data"><input type="file" name="files" accept="{{ page.format_ext }}" multiple required><select name="target_lang">{% for code, name in languages.items() %}<option value="{{ code }}">{{ name }}</option>{% endfor %}</select><button type="submit">Перевести</button></form></div>{% endblock %}"""

_STUB_SUCCESS = """<!DOCTYPE html><html><head><meta charset="UTF-8"><title>Оплата</title></head><body style="font-family:sans-serif;text-align:center;padding:40px"><h1>{% if unlimited %}Подписка активирована!{% else %}Оплата обрабатывается{% endif %}</h1><p><a href="/">На главную</a></p></body></html>"""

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

ASS_SECTION_RE = re.compile(r"^\[([^\]\r\n]{1,40})\]$")
_SRT_TS_DOT_RE = re.compile(r"(\d{2}:\d{2}:\d{2})\.(\d{3})")
_SPEAKER_PREFIX_RE = re.compile(r"^([A-ZА-ЯЁ][A-ZА-ЯЁ0-9 _\-]{1,30}):\s*(.+)$")
_SPEAKER_BRACKET_RE = re.compile(r"^\[([A-ZА-ЯЁ][A-ZА-ЯЁ0-9 _\-]{1,30})\]\s*(.+)$")

SENTRY_DSN = _clean_env("SENTRY_DSN")
if SENTRY_DSN:
    sentry_sdk.init(dsn=SENTRY_DSN, integrations=[FastApiIntegration(), LoggingIntegration(level=logging.INFO, event_level=logging.ERROR)], traces_sample_rate=0.1, profiles_sample_rate=0.0, environment=_clean_env("ENV", "production"), send_default_pii=False)

SHOP_ID = _clean_env("YOOKASSA_SHOP_ID")
SECRET_KEY = _clean_env("YOOKASSA_SECRET_KEY")
YOOKASSA_WEBHOOK_SECRET = _clean_env("YOOKASSA_WEBHOOK_SECRET")
DIAG_TOKEN = _clean_env("DIAG_TOKEN") or YOOKASSA_WEBHOOK_SECRET
BASE_URL = _clean_env("BASE_URL", "http://localhost:8000").rstrip("/")
PAYMENTS_ENABLED = bool(SHOP_ID and SECRET_KEY)
DIAG_ENABLED = _clean_env("DIAG_ENABLED", "0") == "1"
ALLOW_EMAIL_RECOVERY = _clean_env("ALLOW_EMAIL_RECOVERY", "0") == "1"
IS_HTTPS = BASE_URL.startswith("https://")

_BASE_HOST = ""
try:
    _BASE_HOST = (urlsplit(BASE_URL).hostname or "").strip().lower()
except Exception:
    _BASE_HOST = ""


def _cookie_domain() -> Optional[str]:
    """Домен cookie: один и тот же для yessnap.ru и www.yessnap.ru."""
    host = _BASE_HOST
    if not host or host == "localhost" or "." not in host:
        return None
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass
    return host

if PAYMENTS_ENABLED:
    Configuration.account_id = SHOP_ID
    Configuration.secret_key = SECRET_KEY

YC_API_KEY = _clean_env("YC_API_KEY")
YC_FOLDER_ID = _clean_env("YC_FOLDER_ID")
_raw_yc_model = _clean_env("YC_MODEL", "yandexgpt-lite")
if "alice" in _raw_yc_model.lower() and _clean_env("ALLOW_ALICE", "0") != "1":
    log.warning("YC_MODEL=%s is slow; using yandexgpt-lite", _raw_yc_model)
    YC_MODEL = "yandexgpt-lite"
else:
    YC_MODEL = _raw_yc_model

log.info("YandexGPT: key_len=%d folder=%r model=%r", len(YC_API_KEY), YC_FOLDER_ID, YC_MODEL)

_SHARED_HTTP_CLIENT = None
try:
    _SHARED_HTTP_CLIENT = httpx.AsyncClient(
        limits=httpx.Limits(max_connections=300, max_keepalive_connections=150, keepalive_expiry=30.0),
        timeout=httpx.Timeout(65.0, connect=10.0),
    )
except Exception as _e:
    log.warning("Shared http client: %s", _e)

yandexgpt_client = None
if YC_API_KEY and YC_FOLDER_ID:
    yandexgpt_client = AsyncOpenAI(api_key=YC_API_KEY, base_url=_clean_env("YC_BASE_URL", "https://ai.api.cloud.yandex.net/v1"), timeout=60.0, max_retries=0, http_client=_SHARED_HTTP_CLIENT)
else:
    log.warning("YandexGPT not configured")


def _yc_model_uri() -> str:
    if YC_MODEL.startswith("gpt://"):
        return YC_MODEL
    return f"gpt://{YC_FOLDER_ID}/{YC_MODEL}" if YC_FOLDER_ID else YC_MODEL


CLOUDRU_BASE_URL = _clean_env("CLOUDRU_BASE_URL", "https://foundation-models.api.cloud.ru/v1").rstrip("/")
CLOUDRU_API_KEY = _clean_env("CLOUDRU_API_KEY")

# === Провайдер GigaChat: cloudru (агрегатор) или sber (родной API) ===
GIGACHAT_PROVIDER = (_clean_env("GIGACHAT_PROVIDER", "cloudru").strip().lower() or "cloudru")
SBER_AUTH_KEY = _clean_env("SBER_AUTH_KEY", "")
SBER_OAUTH_URL = _clean_env("SBER_OAUTH_URL", "https://ngw.devices.sberbank.ru:9443/api/v2/oauth")
SBER_API_BASE = _clean_env("SBER_API_BASE", "https://api.giga.chat/v1").rstrip("/")
SBER_SCOPE = _clean_env("SBER_SCOPE", "GIGACHAT_API_PERS")
SBER_MODEL = _clean_env("SBER_MODEL", "GigaChat")
SBER_TOKEN_TTL_SEC = max(120, int(_clean_env("SBER_TOKEN_TTL_SEC", "1500")))
SBER_MIN_INTERVAL = max(0.0, float(_clean_env("SBER_MIN_INTERVAL", "0.4")))
SBER_429_RETRIES = max(0, int(_clean_env("SBER_429_RETRIES", "3")))
SBER_429_WAIT = max(0.5, float(_clean_env("SBER_429_WAIT", "2.0")))
# === SSL для GigaChat (Сбер): цепочка подписана Russian Trusted Root CA (Минцифры) ===
SBER_SSL_VERIFY = (_clean_env("SBER_SSL_VERIFY", "auto") or "auto").strip().lower()
_SBER_CA_URLS = (
    "https://gu-st.ru/content/lending/russian_trusted_root_ca_pem.crt",
    "https://gu-st.ru/content/lending/russian_trusted_sub_ca_pem.crt",
)
_sber_ca_path: Optional[str] = None
_sber_ca_tried = False


def _sber_ca_bundle() -> Optional[str]:
    """certifi + Russian Trusted CA. Скачивается один раз, кладётся рядом с БД."""
    global _sber_ca_path, _sber_ca_tried
    if _sber_ca_path and os.path.exists(_sber_ca_path):
        return _sber_ca_path
    if _sber_ca_tried:
        return None
    _sber_ca_tried = True
    try:
        import certifi
        with open(certifi.where(), "r", encoding="ascii", errors="ignore") as _f:
            _parts = [_f.read()]
        for _u in _SBER_CA_URLS:
            try:
                _r = httpx.get(_u, timeout=15.0, verify=False)
                if _r.status_code == 200 and "BEGIN CERTIFICATE" in _r.text:
                    _parts.append(_r.text)
            except Exception as e:
                log.warning("Sber CA: не скачался %s: %s", _u, e)
        if len(_parts) < 3:
            log.warning("Sber CA: корневые сертификаты Минцифры не получены")
            return None
        _dir = os.path.dirname(os.environ.get("DATABASE_PATH", "app.db")) or "."
        _path = os.path.join(_dir, "sber_ca_bundle.pem")
        with open(_path, "w", encoding="ascii") as _f:
            _f.write("\n".join(_parts))
        _sber_ca_path = _path
        log.info("Sber CA: бандл собран (%s)", _path)
        return _path
    except Exception as e:
        log.warning("Sber CA bundle: %s", e)
        return None


def _sber_verify():
    """True | путь к бандлу | False — для httpx(verify=...)."""
    if SBER_SSL_VERIFY in ("0", "false", "no", "off"):
        return False
    _p = _sber_ca_bundle()
    return _p if _p else True


async def _sber_verify_async():
    return await asyncio.to_thread(_sber_verify)

GIGACHAT_MODEL = _clean_env(
    "GIGACHAT_MODEL",
    SBER_MODEL if GIGACHAT_PROVIDER == "sber" else "GigaChat/GigaChat-2-Pro",
)
SBER_API_URL = SBER_API_BASE


def _normalize_gigachat_model(name: str) -> str:
    """Cloud.ru требует префикс провайдера: 'GigaChat/GigaChat-4-708B-A41'."""
    n = (name or "").strip()
    if not n or "/" in n or n.startswith("gpt://"):
        return n
    if GIGACHAT_PROVIDER == "sber":
        return n
    if n.lower().startswith("gigachat"):
        return f"GigaChat/{n}"
    return n



GIGACHAT_DISABLE_REASONING = _clean_env("GIGACHAT_DISABLE_REASONING", "0").strip().lower() in ("1", "true", "yes", "on")
GIGACHAT_EXTRA_BODY = _clean_env("GIGACHAT_EXTRA_BODY", "")
GIGACHAT_SORT = _clean_env("GIGACHAT_SORT", "")
_GIGA_EXTRA_USER: Dict[str, object] = {}
try:
    if GIGACHAT_EXTRA_BODY.strip():
        _parsed_extra = json.loads(GIGACHAT_EXTRA_BODY)
        if isinstance(_parsed_extra, dict):
            _GIGA_EXTRA_USER = _parsed_extra
        else:
            log.warning("GIGACHAT_EXTRA_BODY должен быть JSON-объектом")
except Exception as _e:
    log.warning("GIGACHAT_EXTRA_BODY не разобран: %s", _e)
_GIGA_EXTRA_OK = True


def _giga_extra_body() -> dict:
    """provider.sort + пользовательские параметры из GIGACHAT_EXTRA_BODY."""
    body: Dict[str, object] = {}
    if GIGACHAT_SORT:
        body["provider"] = {"sort": GIGACHAT_SORT}
    if _GIGA_EXTRA_OK and _GIGA_EXTRA_USER:
        for _k, _v in _GIGA_EXTRA_USER.items():
            body[_k] = _v
    if GIGACHAT_DISABLE_REASONING and "reasoning" not in body:
        body["reasoning"] = {"enabled": False}
    return body
GIGACHAT_TIMEOUT = max(5, int(_clean_env("GIGACHAT_TIMEOUT", "60")))
GIGACHAT_POLISH_TIMEOUT = max(5, int(_clean_env("GIGACHAT_POLISH_TIMEOUT", "60")))
GIGACHAT_MAX_TOKENS = max(400, int(_clean_env("GIGACHAT_MAX_TOKENS", "2500")))
POLISH_BACKOFF_SEC = max(30, int(_clean_env("POLISH_BACKOFF_SEC", "60")))
GIGACHAT_PROBE_TIMEOUT = max(5, int(_clean_env("GIGACHAT_PROBE_TIMEOUT", "25")))
GIGACHAT_PING_TIMEOUT    = max(3,   int(_clean_env("GIGACHAT_PING_TIMEOUT",    "45")))
GIGACHAT_FATAL_BLOCK_SEC = max(300, int(_clean_env("GIGACHAT_FATAL_BLOCK_SEC", "21600")))
GIGACHAT_REPROBE_SEC = max(0, int(_clean_env("GIGACHAT_REPROBE_SEC", "60")))

class _SberHTTPError(Exception):
    def __init__(self, status_code: int, body: str):
        super().__init__(f"GigaChat HTTP {status_code}: {body[:200]}")
        self.status_code = status_code
        self.body = body


_sber_token = ""
_sber_token_exp = 0.0
_sber_token_lock = asyncio.Lock()


async def _sber_get_token(force: bool = False) -> str:
    """OAuth: POST /api/v2/oauth, Basic-ключ + RqUID, токен живёт 30 минут."""
    global _sber_token, _sber_token_exp, _sber_token_lock
    if not force and _sber_token and time.time() < _sber_token_exp:
        return _sber_token
    async with _sber_token_lock:
        if not force and _sber_token and time.time() < _sber_token_exp:
            return _sber_token
        if not SBER_AUTH_KEY:
            raise RuntimeError("SBER_AUTH_KEY не задан")
        _headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json", "RqUID": str(uuid.uuid4()), "Authorization": f"Basic {SBER_AUTH_KEY}"}
        try:
            async with httpx.AsyncClient(timeout=25.0, verify=await _sber_verify_async()) as _cl:
                _r = await _cl.post(SBER_OAUTH_URL, headers=_headers, data={"scope": SBER_SCOPE})
        except httpx.TimeoutException as e:
            raise asyncio.TimeoutError("GigaChat sber oauth timeout") from e
        if _r.status_code >= 400:
            log.warning("GigaChat sber oauth HTTP %s: body=%r", _r.status_code, _r.text[:500])
            raise _SberHTTPError(_r.status_code, _r.text)
        _d = _r.json() or {}
        _tok = _d.get("access_token") or ""
        if not _tok:
            raise RuntimeError("GigaChat oauth: нет access_token в ответе")
        _ttl = float(SBER_TOKEN_TTL_SEC)
        _exp = _d.get("expires_at")
        if isinstance(_exp, (int, float)) and _exp > 0:
            _exp_sec = _exp / 1000.0 if _exp > 1e12 else float(_exp)
            _ttl = max(60.0, min(_ttl, _exp_sec - time.time() - 60.0))
        _sber_token = _tok
        _sber_token_exp = time.time() + _ttl
        log.info("GigaChat sber: токен получен, действует %d с", int(_ttl))
        return _tok


_sber_http = None
_sber_http_lock = asyncio.Lock()
_sber_throttle_lock = asyncio.Lock()
_sber_last_req = 0.0


async def _sber_http_client():
    """Один общий AsyncClient для Сбера: без нового TLS-рукопожатия на каждый батч."""
    global _sber_http
    if _sber_http is None or _sber_http.is_closed:
        async with _sber_http_lock:
            if _sber_http is None or _sber_http.is_closed:
                _sber_http = httpx.AsyncClient(
                    timeout=httpx.Timeout(float(GIGACHAT_TIMEOUT) + 10.0, connect=15.0),
                    verify=await _sber_verify_async(),
                )
    return _sber_http


async def _sber_throttle() -> None:
    """Пауза SBER_MIN_INTERVAL между запросами — чтобы не получать 429 от Сбера."""
    global _sber_last_req
    if SBER_MIN_INTERVAL <= 0:
        return
    async with _sber_throttle_lock:
        wait = SBER_MIN_INTERVAL - (time.time() - _sber_last_req)
        if wait > 0:
            await asyncio.sleep(wait)
        _sber_last_req = time.time()


class _SberCompletions:
    async def create(self, *, model=None, messages=None, temperature=None, max_tokens=None, timeout=None, extra_body=None, **kwargs):
        _use_model = model or SBER_MODEL
        _payload = {"model": _use_model, "messages": messages or []}
        if temperature is not None: _payload["temperature"] = temperature
        if max_tokens is not None: _payload["max_tokens"] = max_tokens
        _to = float(timeout or GIGACHAT_TIMEOUT)
        _cl = await _sber_http_client()
        _r = None
        for _att in range(SBER_429_RETRIES + 1):
            await _sber_throttle()
            _tok = await _sber_get_token()
            _hdr = {"Authorization": f"Bearer {_tok}", "Accept": "application/json"}
            try:
                _r = await _cl.post(f"{SBER_API_BASE}/chat/completions", headers=_hdr, json=_payload, timeout=_to)
                if _r.status_code == 401:
                    _tok = await _sber_get_token(force=True)
                    _hdr["Authorization"] = f"Bearer {_tok}"
                    _r = await _cl.post(f"{SBER_API_BASE}/chat/completions", headers=_hdr, json=_payload, timeout=_to)
            except httpx.TimeoutException as e:
                raise asyncio.TimeoutError(f"GigaChat sber timeout {_to}s") from e
            if _r.status_code == 429 and _att < SBER_429_RETRIES:
                _ra = _r.headers.get("Retry-After") or ""
                try:
                    _wait = min(30.0, max(0.5, float(_ra)))
                except Exception:
                    _wait = SBER_429_WAIT * (_att + 1)
                log.warning("GigaChat sber 429 — пауза %.1f с, попытка %d/%d", _wait, _att + 1, SBER_429_RETRIES)
                await asyncio.sleep(_wait)
                continue
            break
        if _r is None:
            raise RuntimeError("GigaChat sber: нет ответа")
        if _r.status_code >= 400:
            log.warning("GigaChat sber HTTP %s: model=%r payload_keys=%s body=%r", _r.status_code, _use_model, sorted(_payload.keys()), _r.text[:500])
            raise _SberHTTPError(_r.status_code, _r.text)
        _d = _r.json()
        try:
            _ch = _d["choices"][0]
            _content = ((_ch.get("message") or {}).get("content")) or ""
            _finish = _ch.get("finish_reason")
        except Exception:
            raise RuntimeError("GigaChat sber: неожиданный формат ответа")
        _usage = _d.get("usage")
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=_content), finish_reason=_finish, index=0)], model=_use_model, usage=types.SimpleNamespace(**_usage) if isinstance(_usage, dict) else None)


class _SberChat:
    def __init__(self): self.completions = _SberCompletions()


class _SberClient:
    def __init__(self): self.chat = _SberChat()


cloudru_client = None
if GIGACHAT_PROVIDER == "sber":
    if SBER_AUTH_KEY:
        cloudru_client = _SberClient()
        if not GIGACHAT_MODEL or "/" in GIGACHAT_MODEL:
            log.warning("provider=sber: GIGACHAT_MODEL=%r — использую %r", GIGACHAT_MODEL, SBER_MODEL)
            GIGACHAT_MODEL = SBER_MODEL
        GIGACHAT_SORT = ""
        log.info("GigaChat provider=sber: model=%s api=%s scope=%s", GIGACHAT_MODEL, SBER_API_BASE, SBER_SCOPE)
    else:
        log.warning("provider=sber, но SBER_AUTH_KEY не задан — движок выключен")
elif CLOUDRU_API_KEY:
    cloudru_client = AsyncOpenAI(api_key=CLOUDRU_API_KEY, base_url=CLOUDRU_BASE_URL, timeout=30.0, max_retries=0, http_client=_SHARED_HTTP_CLIENT)
    log.info("GigaChat provider=%s model=%s url=%s", GIGACHAT_PROVIDER, GIGACHAT_MODEL, CLOUDRU_BASE_URL)

_gigachat_ok = True
_gigachat_block_until = 0.0
_gigachat_fatal_reason = ""
_gigachat_last_error = ""
_gigachat_last_probe_ms = 0
_gigachat_last_probe_at = 0.0
_giga_consecutive_timeouts = 0


def _gigachat_available() -> bool:
    # _gigachat_ok больше не участвует: после таймаута он сбрасывался и движок не возвращался. Фатальные ошибки держит _gigachat_block_until (6 ч).
    return bool(cloudru_client) and time.time() >= _gigachat_block_until and not _breaker_gigachat.is_open()


def _mark_gigachat_dead(reason: str, block_sec: int = 3600):
    global _gigachat_ok, _gigachat_block_until
    _gigachat_ok = False
    _gigachat_block_until = time.time() + block_sec
    _breaker_gigachat.open_until = time.time() + block_sec
    _breaker_hybrid.open_until = time.time() + block_sec
    log.warning("GigaChat disabled: %s", reason)


_polish_block_until = 0.0


def _is_timeout_error(e: BaseException) -> bool:
    """openai бросает APITimeoutError (не asyncio.TimeoutError) — ловим оба."""
    if isinstance(e, (asyncio.TimeoutError, TimeoutError)):
        return True
    if "timeout" in type(e).__name__.lower():
        return True
    if getattr(e, "status_code", None) in (408, 504):
        return True
    txt = str(e).lower()
    return "timed out" in txt or "timeout" in txt


def _mark_polish_dead(reason: str, block_sec: int = POLISH_BACKOFF_SEC) -> None:
    """Отключает только «полировку» Гибрида: перевод идёт базовым движком."""
    global _polish_block_until
    _polish_block_until = time.time() + block_sec
    log.warning("GigaChat polish off %d s: %s", block_sec, reason)


_last_polish_skip_log = 0.0


def _log_polish_skip() -> None:
    global _last_polish_skip_log
    now = time.time()
    if now - _last_polish_skip_log > 60:
        _last_polish_skip_log = now
        log.warning("Гибрид: полировка сейчас недоступна — батч переведён только YandexGPT")


def _polish_available() -> bool:
    return _gigachat_available() and time.time() >= _polish_block_until


def _giga_max_tokens(n: int) -> int:
    """Чем меньше строк в запросе, тем меньше токенов — модель отвечает быстрее."""
    return int(min(GIGACHAT_MAX_TOKENS, max(300, n * 45)))


async def _giga_request(messages: list, *, max_tokens: int, timeout: float, temperature: float = 0.3):
    """Запрос к GigaChat с extra_body; при 400 повтор без пользовательских ключей."""
    extra = _giga_extra_body()
    try:
        return await cloudru_client.chat.completions.create(
            model=GIGACHAT_MODEL, messages=messages,
            temperature=temperature, max_tokens=max_tokens, extra_body=extra, timeout=timeout,
        )
    except Exception as e:
        status = getattr(e, "status_code", None)
        if status == 400 and _GIGA_EXTRA_OK and _GIGA_EXTRA_USER:
            globals()["_GIGA_EXTRA_OK"] = False
            log.warning("GigaChat 400 с GIGACHAT_EXTRA_BODY — параметр отклонён, повтор без него: %s", e)
            fallback = {"provider": {"sort": GIGACHAT_SORT}} if GIGACHAT_SORT else {}
            return await cloudru_client.chat.completions.create(
                model=GIGACHAT_MODEL, messages=messages,
                temperature=temperature, max_tokens=max_tokens, extra_body=fallback,
            )
        raise


FREE_TRIALS = 3
UNLIMITED_DAYS = 30
ACCESS_CODE_ENABLED = _ACCESS_CODE_DB_OK and _REDEEM_ATOMIC_OK and _clean_env("ACCESS_CODE_ENABLED", "1") == "1"
ACCESS_CODE_DAYS = max(1, int(_clean_env("ACCESS_CODE_DAYS", str(UNLIMITED_DAYS))))
ACCESS_CODE_PER_PAYMENT = _clean_env("ACCESS_CODE_PER_PAYMENT", "1") == "1"
ACCESS_CODE_DAYS_MODE = (_clean_env("ACCESS_CODE_DAYS_MODE", "remaining") or "remaining").strip().lower()
ACCESS_CODE_GRACE_LIMIT = max(0, int(_clean_env("ACCESS_CODE_GRACE_LIMIT", "1")))
PRICE_RUB = "299.00"
MAX_FILES_PER_REQUEST = 5
MAX_FILE_SIZE = 5 * 1024 * 1024
MAX_TOTAL_SIZE = 20 * 1024 * 1024
MAX_CONTENT_LENGTH = MAX_TOTAL_SIZE + 5 * 1024 * 1024
MAX_EDITS_SIZE = 2 * 1024 * 1024
ZIP_MAX_SIZE = 50 * 1024 * 1024
MAX_VIDEO_SIZE = 100 * 1024 * 1024
MAX_CONCURRENT_VIDEO_TASKS = max(1, int(_clean_env("MAX_CONCURRENT_VIDEO_TASKS", "1")))
TASK_TTL = max(60, int(_clean_env("TASK_TTL", "300") or 300))
TASK_TTL_DONE = max(60, int(_clean_env("TASK_TTL_DONE", "21600")))
MAX_TASKS = 200
MAX_CONCURRENT_TASKS_GLOBAL = max(1, int(_clean_env("MAX_CONCURRENT_TASKS_GLOBAL", "3") or 3))
MAX_TASK_SECONDS = max(60, int(_clean_env("MAX_TASK_SECONDS", "3600") or 3600))
CLAIM_ENABLED = _clean_env("CLAIM_ENABLED", "0") == "1"
MAX_INPUT_LINES = max(500, int(_clean_env("MAX_INPUT_LINES", "5000")))
PREVIEW_MAX_ROWS = max(500, int(_clean_env("PREVIEW_MAX_ROWS", "5000")))
MAX_TRANSLATE_CALLS_PER_FILE = 1500
CACHE_TTL_DAYS = 60
_PAYMENT_LOCK_TTL = 300
TRIAL_REFUND_FALLBACK_RATIO = min(1.0, max(0.0, float(_clean_env("TRIAL_REFUND_FALLBACK_RATIO", "0.9"))))

# === СКОРОСТЬ ===
YANDEX_BATCH_SIZE = max(1, int(_clean_env("YANDEX_BATCH_SIZE", "25")))
GIGACHAT_BATCH_SIZE = max(1, int(_clean_env("GIGACHAT_BATCH_SIZE", "8")))
BATCH_CONCURRENCY = max(1, int(_clean_env("BATCH_CONCURRENCY", "6")))
POLISH_BATCH_SIZE = max(1, int(_clean_env("POLISH_BATCH_SIZE", "48")))
YANDEX_CONCURRENCY = max(1, int(_clean_env("YANDEX_CONCURRENCY", "8")))
YANDEX_TIMEOUT = float(_clean_env("YANDEX_TIMEOUT", "35"))
YANDEX_TIMEOUT_SINGLE = float(_clean_env("YANDEX_TIMEOUT_SINGLE", "25"))
CACHE_MEM_MAX = 10000
USER_CACHE_TTL = 5.0

GLOSSARY_MAX_TERMS = 10


def _clean_term(value: str, limit: int = 200) -> str:
    """Убирает перевод строки и управляющие символы: глоссарий идёт в промпт."""
    v = "".join(ch for ch in str(value) if ch == " " or ch.isprintable() and ch not in "\r\n\t")
    v = re.sub(r"\s{2,}", " ", v).strip()
    return v[:limit]
FREE_TRIALS_PER_IP = 3
FREE_TRIALS_ANON_PER_DAY = max(1, int(_clean_env("FREE_TRIALS_ANON_PER_DAY", "30")))
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
CPS_MAX = 20.0
CPS_MIN = 5.0
TARGET_CPS = 16.0
MIN_GAP_MS = 100
ENABLE_RETIMING = True
GLOSSARY_MIN_FREQ = 3
ENABLE_SKIP_TARGET_LANG = _clean_env("SKIP_TARGET_LANG", "1") == "1"
SKIP_TARGET_LANG_ALL = _clean_env("SKIP_TARGET_LANG_ALL", "0") == "1"

MAX_CHARS = {".srt": 42, ".vtt": 42, ".ass": 42, ".ssa": 42, ".sub": 42, ".lrc": 80}
CJK_TARGETS = {"zh-CN", "ja", "ko"}
MAX_CHARS_CJK = {".srt": 20, ".vtt": 20, ".ass": 20, ".ssa": 20, ".sub": 20, ".lrc": 40}


def _max_chars_for(ext: str, target_lang: str) -> int:
    if target_lang in CJK_TARGETS:
        return MAX_CHARS_CJK.get(ext, 20)
    return MAX_CHARS.get(ext, 42)

LANGUAGES = {"ru": "Русский", "en": "English", "de": "Deutsch", "fr": "Français", "es": "Español", "it": "Italiano", "zh-CN": "中文", "ja": "日本語", "ko": "한국어", "tr": "Türkçe", "uk": "Українська", "pl": "Polski"}
PYSUBS2_FORMATS = {".srt": "srt", ".ass": "ass", ".ssa": "ass", ".vtt": "vtt", ".sub": "microdvd"}
LRC_EXT = ".lrc"
SUPPORTED_EXT = set(PYSUBS2_FORMATS) | {LRC_EXT}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}
VIDEO_AUDIO_EXTS = VIDEO_EXTS | AUDIO_EXTS
ENGINES = {"yandexgpt": "YandexGPT", "gigachat": "GigaChat", "hybrid": "Гибрид"}
BOT_USERNAME = _clean_env("TELEGRAM_BOT_USERNAME", "Yessnapbot").strip().lstrip("@")
BOT_URL = f"https://t.me/{BOT_USERNAME}" if BOT_USERNAME else ""
TONES = {
    "neutral": "",
    "formal": " Обращайся к зрителю на «вы», вежливый литературный стиль.",
    "informal": " Разговорный стиль, обращение на «ты», живее и короче.",
    "literary": " Художественный перевод: плавный, литературный, без кальки с оригинала.",
    "kids": " Для детской аудитории: простые слова, короткие фразы, без сложных конструкций.",
}

YOOKASSA_ALLOWED_NETS = [ipaddress.ip_network(x) for x in ["185.71.76.0/27", "185.71.77.0/27", "77.75.153.0/25", "77.75.154.128/25", "77.75.156.11/32", "77.75.156.35/32", "2a02:5180::/32"]]


# Доверенные прокси: только от них принимаем X-Forwarded-For.
# По умолчанию — loopback (безопасно). В Docker/Amvera peer обычно 10.244.x.x:
# чтобы включить по-клиентские лимиты, задайте TRUSTED_PROXIES=10.244.0.0/16.
_TRUSTED_PROXIES = [
    ipaddress.ip_network(x.strip())
    for x in _clean_env(
        "TRUSTED_PROXIES",
        "127.0.0.1/32,::1/128",
    ).split(",")
    if x.strip()
]
_PRIVATE_NETS = [
    ipaddress.ip_network(x)
    for x in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
]


def _parse_ip(value):
    """Разбирает IP-строку; None, если это не адрес (например, "unknown")."""
    if not isinstance(value, str):
        return None
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def _is_trusted_proxy(ip) -> bool:
    addr = ip if isinstance(ip, (ipaddress.IPv4Address, ipaddress.IPv6Address)) else _parse_ip(ip)
    if addr is None:
        return False
    return any(addr in net for net in _TRUSTED_PROXIES)


def _resolve_client_ip(request: Request) -> str:
    """Реальный IP клиента.

    X-Forwarded-For принимается только тогда, когда непосредственный сосед
    (request.client.host) — доверенный прокси из TRUSTED_PROXIES. Иначе
    заголовок целиком контролируется клиентом и игнорируется.

    Цепочка разбирается справа налево: правый элемент дописывает ближайший
    к нам прокси, всё левее мог дописать сам клиент. Возвращается первый
    недоверенный адрес, то есть реальный клиент, а не подставленный им IP.
    """
    peer = request.client.host if request.client else ""
    if not _is_trusted_proxy(peer):
        return peer
    xff = ", ".join(request.headers.getlist("x-forwarded-for"))
    chain = [p.strip() for p in xff.split(",") if p.strip()]
    for candidate in reversed(chain):
        addr = _parse_ip(candidate)
        if addr is None:
            continue
        if any(addr in net for net in _TRUSTED_PROXIES):
            continue
        return str(addr)
    # Вся цепочка — доверенные прокси (или нераспознанные значения).
    # Левый элемент контролируется клиентом, поэтому его брать нельзя:
    # ограничиваем по адресу ближайшего прокси.
    return peer


SEO_PAGES = {
    "srt": {
        "path": "/translate-srt",
        "title": "Перевод SRT субтитров онлайн — тайм-коды сохраняются",
        "description": "Перевести .srt субтитры на 12 языков с сохранением тайм-кодов. Проверка длины строки и CPS, автоперенос, 3 попытки бесплатно.",
        "h1": "Перевод SRT субтитров",
        "lead": "Сохранение тайм-кодов, проверка длины строк и скорости чтения",
        "format_ext": ".srt",
        "intro": "SRT — самый распространённый формат субтитров: его понимают YouTube, VLC, Plex, Premiere Pro и почти все плееры. Мы переводим .srt, не сдвигая тайм-коды и не меняя структуру файла: каждая реплика остаётся на своём месте, а текст проходит проверку длины и скорости чтения (CPS).",
        "how_to": [
            "Загрузите .srt — до 5 файлов за раз, каждый до 5 МБ.",
            "Выберите язык и движок перевода (YandexGPT, GigaChat или гибрид).",
            "Получите предпросмотр: длинные строки подсвечены, CPS и дубли отмечены.",
            "Скачайте готовый .srt — с переносами, ретаймингом и вашими правками.",
        ],
        "benefits": [
            "Тайм-коды не сдвигаются",
            "Проверка длины строки — 42 символа (стандарт Netflix)",
            "Автоперенос и удлинение тайминга при слишком быстрой речи",
            "UTF-8 — файл открывается в любом плеере и загружается в YouTube",
        ],
        "faq": [
            {"q": "Сохраняются ли тайм-коды?", "a": "Да, .srt перезаписывается с теми же временными метками — реплики остаются на своих местах."},
            {"q": "Можно ли переводить несколько файлов?", "a": "Да, до 5 файлов за раз; результат придёт одним архивом."},
            {"q": "Что если строка не влезает на экран?", "a": "Сервис переносит её на две строки до 42 символов и подсвечивает, если перенос не помог."},
            {"q": "Подходит ли файл для YouTube?", "a": "Да, UTF-8 .srt загружается как обычные субтитры."},
            {"q": "Есть ли бесплатная проверка?", "a": "Да, 3 бесплатные попытки без регистрации."},
        ],
        "seo_text": "Онлайн-перевод .srt подходит для фильмов, сериалов, лекций и YouTube-роликов. Для многоязычных релизов есть двуязычный режим — оригинал и перевод в одной реплике. Термины и имена можно закрепить в глоссарии до 10 пар, чтобы они переводились одинаково во всём файле.",
    },
    "ass": {
        "path": "/translate-ass",
        "title": "Перевод ASS/SSA субтитров — стили и теги сохраняются",
        "description": "Перевод .ass и .ssa субтитров с сохранением стилей, тегов и позиционирования. Проверка секций, ретайминг CPS, 3 попытки бесплатно.",
        "h1": "Перевод ASS/SSA субтитров",
        "lead": "Стили, теги и позиционирование остаются на месте",
        "format_ext": ".ass",
        "intro": "ASS/SSA — формат субтитров с оформлением: шрифты, цвета, позиции, курсив. Теги вида {\\i1} защищены от перевода и возвращаются в текст после него, поэтому оформление не теряется. Проверяются секции Script Info, V4+ Styles (V4 Styles для .ssa) и Events.",
        "how_to": [
            "Загрузите .ass или .ssa — стили и теги сохранятся.",
            "Выберите язык и движок.",
            "Проверьте предпросмотр: теги на месте, строки не длиннее 42 символов.",
            "Скачайте файл — стили и тайм-коды не изменены.",
        ],
        "benefits": [
            "Теги {\\...} защищены и проверяются после перевода",
            "Поддержка .ssa (V4 Styles)",
            "Проверка целостности секций ASS",
            "Двуязычный режим: оригинал + перевод",
        ],
        "faq": [
            {"q": "Не сломаются ли стили?", "a": "Нет: теги выносятся в плейсхолдеры до перевода и возвращаются после. Их число сравнивается до и после."},
            {"q": "Чем .ssa отличается от .ass?", "a": "Оба относятся к ASS-семейству; .ssa использует секцию V4 Styles, .ass — V4+ Styles. Сервис понимает оба."},
            {"q": "Сохраняется ли позиционирование?", "a": "Да, командные блоки {\\pos(…)} и {\\an…} не переводятся."},
            {"q": "Можно перевести несколько серий?", "a": "Да, до 5 файлов за раз — результат архивом."},
            {"q": "Сколько стоят бесплатные попытки?", "a": "3 попытки без оплаты и регистрации."},
        ],
        "seo_text": "Перевод ASS/SSA — задача для фансаб-команд и монтажёров, где важны шрифты, цвета и позиционирование. Сервис сохраняет всю разметку, проверяет длину строк и CPS и позволяет править перевод прямо в предпросмотре перед скачиванием.",
    },
    "vtt": {
        "path": "/translate-vtt",
        "title": "Перевод VTT (WebVTT) субтитров онлайн",
        "description": "Перевод .vtt субтитров для веб-плееров и YouTube. Тайминги, теги <v> и позиции сохраняются. 3 бесплатные попытки.",
        "h1": "Перевод VTT субтитров",
        "lead": "Формат WebVTT для HTML5-плееров и YouTube",
        "format_ext": ".vtt",
        "intro": "WebVTT (.vtt) — стандартный формат субтитров для HTML5-видео и YouTube. Сервис переводит .vtt с сохранением тайм-кодов и меток говорящих (<v Имя>), проверяет длину строк и скорость чтения.",
        "how_to": [
            "Загрузите .vtt.",
            "Выберите язык и движок перевода.",
            "Посмотрите предпросмотр и при необходимости поправьте строки.",
            "Скачайте .vtt для вашего плеера или YouTube.",
        ],
        "benefits": [
            "Тайминги и структура cue сохраняются",
            "Поддержка меток говорящих <v>",
            "Проверка длины строки и CPS",
            "Подходит для HTML5-плеера",
        ],
        "faq": [
            {"q": "Можно ли загрузить .vtt в YouTube?", "a": "Да, YouTube принимает WebVTT как субтитры."},
            {"q": "Сохраняются ли метки говорящих?", "a": "Да, для .vtt имена <v Имя> сохраняются."},
            {"q": "Что с заголовком WEBVTT?", "a": "Он остаётся в файле на первой строке."},
            {"q": "Сколько файлов за раз?", "a": "До 5 файлов, каждый до 5 МБ."},
            {"q": "Есть ли бесплатный тариф?", "a": "Да, 3 попытки без регистрации."},
        ],
        "seo_text": "Перевод .vtt нужен веб-разработчикам, онлайн-школам и видеоканалам: субтитры отображаются в HTML5-плеере и индексируются поисковиками. Сервис сохраняет структуру WebVTT и проверяет читаемость строк.",
    },
    "lrc": {
        "path": "/translate-lrc",
        "title": "Перевод LRC — субтитры для караоке и лирики",
        "description": "Перевод .lrc с точностью до миллисекунд. Синхронная лирика, двуязычный режим, 3 бесплатные попытки.",
        "h1": "Перевод LRC",
        "lead": "Миллисекундная точность для караоке и лирики",
        "format_ext": ".lrc",
        "intro": "LRC — формат синхронной лирики для караоке и музыкальных плееров. Сервис переводит .lrc, сохраняя метки времени с точностью до миллисекунд и поддерживая несколько временных меток в одной строке.",
        "how_to": [
            "Загрузите .lrc.",
            "Выберите язык и движок.",
            "Проверьте предпросмотр: длинные строки подсвечены.",
            "Скачайте .lrc с сохранёнными тайм-кодами.",
        ],
        "benefits": [
            "Миллисекундная точность [mm:ss.xx]",
            "Несколько меток времени в одной строке",
            "Двуязычный режим (оригинал + перевод)",
            "Ограничение строки — 80 символов",
        ],
        "faq": [
            {"q": "Сохранится ли синхронизация?", "a": "Да, все метки времени остаются на месте, включая формат с миллисекундами."},
            {"q": "Можно ли перевести караоке-текст?", "a": "Да, строки переводятся с сохранением синхронности."},
            {"q": "Что если в строке несколько тайм-кодов?", "a": "Они сохраняются: перевод дублируется под каждым временным тегом."},
            {"q": "Какой лимит длины строки?", "a": "80 символов для LRC."},
            {"q": "Есть ли бесплатные попытки?", "a": "Да, 3 бесплатные попытки."},
        ],
        "seo_text": "Перевод .lrc нужен для караоке, музыкальных плееров и лирики песен. Сервис сохраняет тайм-коды, поддерживает двуязычный вывод и проверяет длину строк, чтобы текст не обрезался на экране.",
    },
}

def _limiter_key(request: Request) -> str:
    try:
        return _resolve_client_ip(request)
    except Exception:
        return get_remote_address(request)


def _ip_is_private(value: str) -> bool:
    _a = _parse_ip(value)
    if _a is None:
        return True
    return any(_a in net for net in _PRIVATE_NETS)


def _rate_key(request) -> str:
    """Ключ rate-limit: реальный IP только от доверенного прокси,
    иначе — фингерпринт браузера (иначе все клиенты делят один приватный peer)."""
    try:
        ip = _resolve_client_ip(request)
    except Exception:
        return "fp:unknown"
    if not _ip_is_private(ip):
        return "ip:" + ip
    try:
        return "fp:" + _anon_bucket(request)
    except Exception:
        return "fp:unknown"


limiter = Limiter(key_func=_rate_key)
_payment_locks: Dict[str, float] = {}
_payment_lock_obj = asyncio.Lock()
_giga_sem = asyncio.Semaphore(6)
_video_sem = asyncio.Semaphore(MAX_CONCURRENT_VIDEO_TASKS)
_yandex_sem = asyncio.Semaphore(YANDEX_CONCURRENCY)
_yandex_fatal_until = 0.0
_yandex_rate_until: float = 0.0
_yandex_429_total: int = 0

_mem_cache: "OrderedDict[str, str]" = OrderedDict()
_user_cache: Dict[str, Tuple[dict, float]] = {}


class TaskCancelled(Exception):
    pass


class CircuitBreaker:
    def __init__(self, threshold=15, cooldown=60):
        self.failures = 0
        self.threshold = threshold
        self.cooldown = cooldown
        self.open_until = 0.0

    def is_open(self):
        now = time.time()
        if self.open_until and now >= self.open_until:
            # кулдаун прошёл: сбрасываем счётчик, иначе одиночный сбой снова открывает шлюз
            self.failures = 0
            self.open_until = 0.0
            return False
        return now < self.open_until

    def record_failure(self):
        self.failures += 1
        if self.failures >= self.threshold:
            self.open_until = time.time() + self.cooldown

    def record_success(self):
        self.failures = 0
        self.open_until = 0.0


_breaker_yandex = CircuitBreaker(threshold=40, cooldown=15)
_breaker_gigachat = CircuitBreaker(threshold=10, cooldown=60)
_breaker_hybrid = CircuitBreaker(threshold=10, cooldown=60)


def _has_letters(text: str) -> bool:
    return any(ch.isalpha() for ch in (text or ""))


def is_already_target(text: str, target_lang: str) -> bool:
    if not text.strip():
        return True
    if not ENABLE_SKIP_TARGET_LANG:
        return False
    has_lat = bool(re.search(r"[A-Za-z]", text))
    has_cyr = bool(re.search(r"[А-Яа-яЁё]", text))
    has_cjk = bool(re.search(r"[぀-ヿ㐀-䶿一-鿿가-힯]", text))
    if target_lang == "ru":
        return has_cyr and not has_lat and not has_cjk
    if target_lang == "en":
        if not SKIP_TARGET_LANG_ALL:
            return False
        return has_lat and not has_cyr and not has_cjk
    return False


async def _keepalive_loop():
    while True:
        await asyncio.sleep(45)
        try:
            if _SHARED_HTTP_CLIENT is not None and not _SHARED_HTTP_CLIENT.is_closed:
                await _SHARED_HTTP_CLIENT.get(BASE_URL + "/health", timeout=5.0)
            else:
                async with httpx.AsyncClient(timeout=5.0) as _c:
                    await _c.get(BASE_URL + "/health")
        except Exception:
            pass


async def _probe_gigachat():
    global _gigachat_ok, _gigachat_block_until, _gigachat_fatal_reason, _gigachat_last_error, _gigachat_last_probe_ms, _gigachat_last_probe_at, _giga_consecutive_timeouts
    if not cloudru_client:
        _gigachat_ok = False
        _gigachat_last_error = "CLOUDRU_API_KEY не задан"
        return
    started = time.time()
    try:
        await asyncio.wait_for(
            _giga_request(
                messages=[{"role": "user", "content": "Ответь одним словом: ок"}],
                max_tokens=64, temperature=0,
                timeout=float(GIGACHAT_PING_TIMEOUT),
            ),
            timeout=float(GIGACHAT_PING_TIMEOUT) + 2,
        )
        _gigachat_ok = True
        _breaker_gigachat.record_success()
        _giga_consecutive_timeouts = 0
        _breaker_hybrid.record_success()
        _gigachat_block_until = 0.0
        _gigachat_fatal_reason = ""
        _gigachat_last_error = ""
        _gigachat_last_probe_ms = int((time.time() - started) * 1000)
        _gigachat_last_probe_at = time.time()
        log.info("GigaChat probe OK: model=%s, %d мс", GIGACHAT_MODEL, _gigachat_last_probe_ms)
    except Exception as e:
        _gigachat_last_probe_ms = int((time.time() - started) * 1000)
        _gigachat_last_probe_at = time.time()
        _gigachat_last_error = f"{type(e).__name__}: {e}"[:200]
        status = getattr(e, "status_code", None)
        if status in (401, 402, 403, 404):
            _gigachat_ok = False
            _gigachat_fatal_reason = f"HTTP {status}: {e}"
            _gigachat_block_until = time.time() + GIGACHAT_FATAL_BLOCK_SEC
            log.error("GigaChat: ошибка конфигурации HTTP %s (model=%s) — движок выключен на %d мин: %s", status, GIGACHAT_MODEL, GIGACHAT_FATAL_BLOCK_SEC // 60, e)
        else:
            _gigachat_block_until = time.time() + 60
            log.warning("GigaChat probe failed через %d мс: %s (blocked 60s)", _gigachat_last_probe_ms, e)


async def _gigachat_reprobe_loop():
    global _gigachat_ok, _gigachat_block_until, _gigachat_fatal_reason, _gigachat_last_error, _gigachat_last_probe_at
    while True:
        await asyncio.sleep(max(30, GIGACHAT_REPROBE_SEC))
        if not cloudru_client or GIGACHAT_REPROBE_SEC <= 0:
            continue
        if _gigachat_fatal_reason and time.time() < _gigachat_block_until:
            continue
        if _gigachat_ok and not _gigachat_block_until:
            continue
        try:
            await asyncio.wait_for(
                cloudru_client.chat.completions.create(
                    model=GIGACHAT_MODEL,
                    messages=[{"role": "user", "content": "ping"}],
                    max_tokens=64, temperature=0,
                    extra_body=_giga_extra_body(),
                ),
                timeout=float(GIGACHAT_PING_TIMEOUT),
            )
            _gigachat_ok = True
            _gigachat_block_until = 0.0
            _gigachat_fatal_reason = ""
            _breaker_gigachat.open_until = 0.0
            _breaker_hybrid.open_until = 0.0
            _gigachat_last_error = ""
            _gigachat_last_probe_at = time.time()
            log.info("GigaChat reprobe OK — enabled again")
        except Exception as e:
            _gigachat_last_error = f"{type(e).__name__}: {e}"[:200]
            _gigachat_last_probe_at = time.time()
            status = getattr(e, "status_code", None)
            if status in (401, 402, 403, 404):
                _gigachat_ok = False
                _gigachat_fatal_reason = f"HTTP {status}: {e}"
                _gigachat_block_until = time.time() + GIGACHAT_FATAL_BLOCK_SEC
                log.error("GigaChat reprobe: конфигурация неверна (HTTP %s, model=%s) — следующая попытка через %d мин", status, GIGACHAT_MODEL, GIGACHAT_FATAL_BLOCK_SEC // 60)
            else:
                log.info("GigaChat reprobe still failing: %s", e)
                if time.time() >= _gigachat_block_until:
                    _gigachat_block_until = time.time() + 120
                    log.info("GigaChat: пауза 120 с, следующая проверка позже")


async def _periodic_cache_cleanup():
    while True:
        await asyncio.sleep(6 * 3600)
        try:
            await asyncio.to_thread(_sweep_temp_files)
        except Exception as e:
            log.warning("Temp sweep: %s", e)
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
    if not ACCESS_CODE_ENABLED:
        log.warning("database.py без таблицы access_codes — коды доступа отключены. Задеплойте новый database.py")
    _ensure_ip_trials_table()
    await asyncio.to_thread(_sweep_temp_files)
    log.info("DB init. Yandex=%s (model=%s), Giga=%s, Pay=%s, batch=%d, conc=%d", bool(yandexgpt_client), YC_MODEL, bool(cloudru_client), PAYMENTS_ENABLED, YANDEX_BATCH_SIZE, YANDEX_CONCURRENCY)
    tasks = [spawn(_periodic_cache_cleanup()), spawn(_cleanup_payment_locks()), spawn(_payments_reconcile_loop()), spawn(_keepalive_loop()), spawn(_probe_gigachat()), spawn(_gigachat_reprobe_loop()), spawn(_tasks_watchdog())]
    if os.getenv("TELEGRAM_BOT_TOKEN", "").strip():
        try:
            import telegram_bot
            _tg_task = spawn(telegram_bot.bot_loop())
            tasks.append(_tg_task)
            log.info("Telegram bot: polling started")
        except Exception as _tg_e:
            log.warning("Telegram bot not started: %s", _tg_e)
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await t
        if _SHARED_HTTP_CLIENT:
            with contextlib.suppress(Exception):
                await _SHARED_HTTP_CLIENT.aclose()
        if _sber_http is not None and not _sber_http.is_closed:
            with contextlib.suppress(Exception):
                await _sber_http.aclose()


app = FastAPI(title="Subtitle Translator", lifespan=lifespan)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
def _template_ok(path: str, quiet: bool = False) -> bool:
    """Целый ли шаблон: парсится Jinja и блоки сбалансированы."""
    try:
        if not os.path.exists(path):
            return False
        with open(path, "r", encoding="utf-8") as _f:
            src = _f.read()
        if not src.strip():
            return False
        _open_blocks = src.count("{% block")
        _close_blocks = src.count("{% endblock")
        if _open_blocks != _close_blocks:
            if not quiet:
                log.warning("шаблон %s: блоки не сбалансированы (%d открыто, %d закрыто)", path, _open_blocks, _close_blocks)
            return False
        import jinja2 as _j2
        _j2.Environment().parse(src)
        return True
    except Exception as e:
        if not quiet:
            log.warning("шаблон %s отклонён: %s", path, e)
        return False


# Пользователь заливает index.html в корень, а Jinja2Templates читает templates/.
# Подменяем заглушку загруженным шаблоном, но только если он целый.
def _sync_index_template() -> None:
    try:
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
        tpl = os.path.join("templates", "index.html")
        if os.path.exists(tpl) and not _template_ok(tpl, quiet=True):
            try:
                with open(tpl, "w", encoding="utf-8") as _f:
                    _f.write(_STUB_INDEX)
                log.error("templates/index.html был повреждён — восстановлена заглушка (%d байт)", len(_STUB_INDEX))
            except Exception as _e:
                log.warning("restore stub: %s", _e)
        if not os.path.exists(root):
            return
        root_size = os.path.getsize(root)
        tpl_size = os.path.getsize(tpl) if os.path.exists(tpl) else 0
        if root_size > tpl_size + 1000:
            if not _template_ok(root):
                log.error("index.html в корне повреждён или обрезан (%d байт) — в templates/ НЕ копирую. Главная останется на заглушке: перезалейте файл целиком.", root_size)
                return
            shutil.copyfile(root, tpl)
            log.info("templates/index.html обновлён из index.html (%d → %d байт)", tpl_size, root_size)
            for _name in ("translate_format.html", "base.html"):
                _r = os.path.join(os.path.dirname(os.path.abspath(__file__)), _name)
                _t = os.path.join("templates", _name)
                try:
                    if os.path.exists(_r):
                        _rs = os.path.getsize(_r)
                        _ts = os.path.getsize(_t) if os.path.exists(_t) else 0
                        if _rs > _ts + 500 and _template_ok(_r):
                            shutil.copyfile(_r, _t)
                            log.info("templates/%s обновлён из корня (%d → %d байт)", _name, _ts, _rs)
                except Exception as _e:
                    log.warning("sync %s: %s", _name, _e)
    except Exception as e:
        log.warning("sync index template: %s", e)




_sync_index_template()

templates = Jinja2Templates(directory="templates")
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    if IS_HTTPS:
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return resp


@app.middleware("http")
async def _canonical_host(request: Request, call_next):
    """www -> канонический хост. Схему не трогаем: TLS снимает прокси, а
    request.url.scheme внутри контейнера всегда 'http' -> редирект на себя
    давал ERR_TOO_MANY_REDIRECTS."""
    if _BASE_HOST and request.method in ("GET", "HEAD"):
        raw = (request.headers.get("host") or "").strip().lower()
        host = raw.split(":")[0]
        if host and host != _BASE_HOST and (host == "www." + _BASE_HOST or _BASE_HOST == "www." + host):
            url = BASE_URL + request.url.path
            if request.url.query:
                url += "?" + request.url.query
            return Response(status_code=301, headers={"Location": url, "Cache-Control": "no-store"})
    return await call_next(request)


def _get_user_readonly(session_id: Optional[str]) -> Optional[dict]:
    if not session_id:
        return None
    now = time.time()
    cached = _user_cache.get(session_id)
    if cached and cached[1] > now:
        return cached[0]
    try:
        with get_db() as conn:
            row = conn.execute("SELECT * FROM users WHERE session_id = ?", (session_id,)).fetchone()
        user = dict(row) if row else None
        _user_cache[session_id] = (user, now + USER_CACHE_TTL)
        if len(_user_cache) > 5000:
            for _k in list(_user_cache)[:1000]:
                _user_cache.pop(_k, None)
        return user
    except Exception:
        return None


def _invalidate_user(session_id: str):
    _user_cache.pop(session_id, None)


def get_or_create_user(session_id: str) -> dict:
    today = datetime.now().date().isoformat()
    with get_db() as conn:
        conn.execute("INSERT OR IGNORE INTO users (session_id, files_today, day, free_trials_used) VALUES (?, 0, ?, 0)", (session_id, today))
        row = conn.execute("SELECT * FROM users WHERE session_id = ?", (session_id,)).fetchone()
        return dict(row)


def trials_left_for(sid: Optional[str]) -> Optional[int]:
    if not sid:
        return None
    user = _get_user_readonly(sid)
    if not user:
        return FREE_TRIALS
    if user["unlimited_until"]:
        try:
            if datetime.fromisoformat(user["unlimited_until"]) > datetime.now():
                return FREE_TRIALS
        except ValueError:
            pass
    return max(0, FREE_TRIALS - (user.get("free_trials_used") or 0))


def is_unlimited(session_id: Optional[str]) -> bool:
    if not session_id:
        return False
    user = _get_user_readonly(session_id)
    if not user or not user.get("unlimited_until"):
        return False
    try:
        return datetime.fromisoformat(user["unlimited_until"]) > datetime.now()
    except ValueError:
        return False


def try_consume_trial(session_id: str) -> bool:
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT OR IGNORE INTO users (session_id, files_today, day, free_trials_used) VALUES (?, 0, ?, 0)", (session_id, datetime.now().date().isoformat()))
        cur = conn.execute("UPDATE users SET free_trials_used = free_trials_used + 1 WHERE session_id = ? AND free_trials_used < ?", (session_id, FREE_TRIALS))
        result = cur.rowcount == 1
    _invalidate_user(session_id)
    return result


def _activate_days_sync(session_id: str, days: int) -> str:
    now = datetime.now()
    base = now
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT unlimited_until FROM users WHERE session_id = ?", (session_id,)).fetchone()
        if row and row["unlimited_until"]:
            try:
                cur = datetime.fromisoformat(row["unlimited_until"])
                if cur > base:
                    base = cur
            except ValueError:
                pass
        until = (base + timedelta(days=days)).isoformat()
        conn.execute(
            "INSERT INTO users (session_id, unlimited_until, files_today, day, free_trials_used) "
            "VALUES (?, ?, 0, ?, 0) ON CONFLICT(session_id) DO UPDATE SET unlimited_until = excluded.unlimited_until",
            (session_id, until, now.date().isoformat()),
        )
    _invalidate_user(session_id)
    log.info("Access code: %s extended by %d days until %s", session_id, days, until)
    return until


def _claim_payment(pid: str, sid: str) -> bool:
    """Атомарно захватывает платёж: True только при первом захвате."""
    if not pid or not sid:
        return False
    try:
        with get_db() as conn:
            cur = conn.execute(
                "UPDATE payments SET status='succeeded', updated_at=CURRENT_TIMESTAMP, "
                "activated_at=datetime('now'), activated_session_id=? "
                "WHERE payment_id=? AND activated_at IS NULL", (str(sid), pid))
            return cur.rowcount == 1
    except Exception as e:
        log.warning("claim payment %s: %s", pid, e)
        return False


def _activate_for_payment(pid: str, sid: str, days: int = UNLIMITED_DAYS) -> bool:
    """Платёж захватывается один раз, подписка продлевается. Только для своего платежа."""
    if not sid:
        return False
    try:
        with get_db() as conn:
            prow = conn.execute("SELECT session_id FROM payments WHERE payment_id=?", (pid,)).fetchone()
    except Exception as e:
        log.warning("payment %s lookup failed: %s", pid, e)
        return False
    if prow is None or str(prow["session_id"] or "") != str(sid):
        log.warning("payment %s belongs to another session", pid)
        return False
    if not _claim_payment(pid, sid):
        log.info("payment %s already claimed, skip activation for %s", pid, sid)
        return False
    try:
        _activate_days_sync(sid, days)
    except Exception as e:
        log.warning("activate %s for %s: %s", pid, sid, e)
        return False
    _invalidate_user(sid)
    log.info("Unlimited +%d days for %s (payment %s)", days, sid, pid)
    return True


def _mask_email(e: str) -> str:
    e = (e or "").strip()
    if "@" not in e:
        return "***"
    a, _, b = e.partition("@")
    return (a[:1] + "***@" + b) if a else ("***@" + b)


def _remaining_days_sync(session_id: str) -> int:
    """Сколько дней подписки осталось у сессии (округление вверх, 0 если нет)."""
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT unlimited_until FROM users WHERE session_id = ?", (session_id,)
            ).fetchone()
        if not row or not row["unlimited_until"]:
            return 0
        try:
            left = (datetime.fromisoformat(row["unlimited_until"]) - datetime.now()).total_seconds()
        except ValueError:
            return 0
        if left <= 0:
            return 0
        days = int(left // 86400)
        if left % 86400 > 0:
            days += 1
        return max(1, days)
    except Exception as e:
        log.warning("remaining days %s: %s", session_id, e)
        return 0


def _code_budget_sync(session_id: str) -> tuple:
    """(оплачено, кодов выдано, льготных кодов) для сессии. (-1,-1,-1) при ошибке БД.

    «Льготные» — коды, созданные до первой успешной оплаты (например, при ручной
    активации через /diag/activate). Они не должны занимать слот оплаченного кода.
    """
    paid = created = grace = 0
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT COUNT(*), MIN(COALESCE(activated_at, updated_at, created_at)) FROM payments "
                "WHERE session_id = ? AND (status = 'succeeded' OR activated_at IS NOT NULL)",
                (session_id,),
            ).fetchone()
            paid = int(row[0]) if row else 0
            first_paid = (row[1] if row else None) or ""
            row = conn.execute(
                "SELECT COUNT(*), MIN(created_at) FROM access_codes WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            created = int(row[0]) if row else 0
            first_code = (row[1] if row else None) or ""
            if paid > 0 and first_code and first_paid and str(first_code) <= str(first_paid):
                row = conn.execute(
                    "SELECT COUNT(*) FROM access_codes WHERE session_id = ? AND created_at <= ?",
                    (session_id, first_paid),
                ).fetchone()
                grace = int(row[0]) if row else 0
    except Exception as e:
        log.warning("code budget %s: %s", session_id, e)
        return (-1, -1, -1)
    return (paid, created, grace)


def _ensure_code_sync(session_id: str) -> dict:
    try:
        info = get_code_for_session(session_id)
        if info and info.get("code"):
            return {"code": info.get("code"), "days": int(info.get("days") or ACCESS_CODE_DAYS), "used": bool(info.get("used_at"))}

        days = ACCESS_CODE_DAYS
        if ACCESS_CODE_DAYS_MODE != "fixed":
            left = _remaining_days_sync(session_id)
            if left > 0:
                days = left

        if ACCESS_CODE_PER_PAYMENT:
            paid, created, grace = _code_budget_sync(session_id)
            if paid >= 0:
                limit = (paid + grace) if paid > 0 else ACCESS_CODE_GRACE_LIMIT
                if limit > 0 and created >= limit:
                    return {"code": "", "days": days, "used": False, "reason": "no_payment",
                            "paid": paid, "codes_created": created, "grace": grace}

        email = ""
        with get_db() as conn:
            row = conn.execute("SELECT email FROM users WHERE session_id = ?", (session_id,)).fetchone()
            if row:
                email = row["email"] or ""
        code = create_access_code(session_id, email, days)
        used = False
        try:
            fresh = find_access_code(code)
            used = bool(fresh and fresh.get("used_at"))
        except Exception:
            pass
        return {"code": code, "days": days, "used": used}
    except Exception as e:
        log.warning("Access code issue failed for %s: %s", session_id, e)
        return {"code": "", "days": ACCESS_CODE_DAYS, "used": False}


def redeem_code_sync(code: str, target_sid: str) -> dict:
    if not ACCESS_CODE_ENABLED:
        return {"ok": False, "reason": "disabled"}
    if not target_sid:
        return {"ok": False, "reason": "no_session"}
    try:
        row = find_access_code(code)
    except Exception as e:
        log.warning("redeem lookup failed: %s", e)
        return {"ok": False, "reason": "db"}
    if not row:
        return {"ok": False, "reason": "not_found"}
    if row.get("used_at"):
        return {"ok": False, "reason": "used", "used_by": row.get("used_by")}
    days = int(row.get("days") or ACCESS_CODE_DAYS)
    try:
        until = redeem_code_atomic(row["code"], target_sid, days)
    except Exception as e:
        log.warning("redeem atomic failed: %s", e)
        return {"ok": False, "reason": "db"}
    if not until:
        return {"ok": False, "reason": "used"}
    log.info("Access code %s… redeemed by %s (+%d days)", str(row["code"])[:3], target_sid, days)
    return {"ok": True, "days": days, "until": until, "code": row["code"]}


def activate_unlimited(session_id: str):
    """Продлевает подписку на UNLIMITED_DAYS от текущего конца, не сбрасывая его."""
    return _activate_days_sync(session_id, UNLIMITED_DAYS)

def _pending_payment_recent(session_id: str) -> Optional[str]:
    """ID самого свежего pending-платежа за последние 15 минут (сравнение целиком в SQLite, без Python-часов)."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT payment_id FROM payments WHERE session_id = ? AND status = 'pending' AND created_at > datetime('now', '-15 minutes') ORDER BY created_at DESC LIMIT 1",
            (session_id,),
        ).fetchone()
    return row["payment_id"] if row else None


def _pending_payments_for_diag(limit: int = 20, sid: str = "") -> List[dict]:
    """Pending-платежи для /diag/verify-payments: свежие сверху, опционально по sid."""
    try:
        limit = max(1, min(int(limit or 20), 100))
    except (TypeError, ValueError):
        limit = 20
    with get_db() as conn:
        if sid:
            cur = conn.execute(
                "SELECT payment_id, session_id, status, amount, created_at FROM payments WHERE status = 'pending' AND session_id = ? ORDER BY created_at DESC LIMIT ?",
                (sid, limit),
            )
        else:
            cur = conn.execute(
                "SELECT payment_id, session_id, status, amount, created_at FROM payments WHERE status = 'pending' ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )
        return [dict(r) for r in cur.fetchall()]


def _has_active_payment(session_id: str) -> bool:
    return _pending_payment_recent(session_id) is not None


async def aget_user(session_id: Optional[str]) -> Optional[dict]:
    if not session_id:
        return None
    return await asyncio.to_thread(_get_user_readonly, session_id)


async def aget_or_create_user(session_id: str) -> dict:
    return await asyncio.to_thread(get_or_create_user, session_id)


async def ais_unlimited(session_id: Optional[str]) -> bool:
    return await asyncio.to_thread(is_unlimited, session_id)


async def atrials_left(session_id: Optional[str]) -> Optional[int]:
    return await asyncio.to_thread(trials_left_for, session_id)


async def atry_consume_trial(session_id: str) -> bool:
    return await asyncio.to_thread(try_consume_trial, session_id)


async def atry_refund_trial(session_id: str) -> bool:
    return await asyncio.to_thread(_refund_trial_sync, session_id)


async def aactivate_unlimited(session_id: str) -> None:
    await asyncio.to_thread(activate_unlimited, session_id)


async def ahas_active_payment(session_id: str) -> bool:
    return await asyncio.to_thread(_has_active_payment, session_id)


async def acache_get(text, source, target, engine, tone="neutral", glossary=None):
    return await asyncio.to_thread(cache_get, text, source, target, engine, tone, glossary)


async def acache_set(text, source, target, engine, translated, tone="neutral", glossary=None):
    await asyncio.to_thread(cache_set, text, source, target, engine, translated, tone, glossary)


def _refund_trial_sync(session_id: str) -> bool:
    if not session_id:
        return False
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute("UPDATE users SET free_trials_used = MAX(0, free_trials_used - 1) WHERE session_id = ? AND free_trials_used > 0", (session_id,))
            ok = cur.rowcount == 1
        _invalidate_user(session_id)
        return ok
    except Exception as e:
        log.warning("Refund trial %s: %s", session_id, e)
        return False


def _refund_trial_both(session_id: str, client_ip: str, client_bucket: str = "") -> None:
    if session_id:
        _refund_trial_sync(session_id)
    _refund_ip_trial(client_ip, client_bucket)


def _ensure_ip_trials_table() -> None:
    try:
        with get_db() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS ip_trials (ip TEXT PRIMARY KEY, day TEXT, used INTEGER DEFAULT 0)")
    except Exception as e:
        log.warning("ip_trials table: %s", e)


def _ip_trials_used_sync(ip: str) -> int:
    today = datetime.now().date().isoformat()
    try:
        with get_db() as conn:
            row = conn.execute("SELECT day, used FROM ip_trials WHERE ip = ?", (ip,)).fetchone()
        if not row or row["day"] != today:
            return 0
        return int(row["used"])
    except Exception:
        return 0


def _anon_bucket(request: Request) -> str:
    """Грубый идентификатор клиента, когда публичный IP недоступен (прокси Amvera).

    Инкогнито и чистка cookie дают новую сессию, но UA и язык остаются,
    поэтому общий бакет закрывает обход «новый sid = новые 3 попытки».
    """
    ua = (request.headers.get("user-agent") or "")[:160]
    al = (request.headers.get("accept-language") or "")[:60]
    if not ua and not al:
        return "fp:unknown"
    return "fp:" + hashlib.sha256(f"{ua}|{al}".encode("utf-8", "ignore")).hexdigest()[:24]


def _trial_bucket(ip: str, bucket: str = "") -> Tuple[str, int]:
    """(ключ, лимит) для попыток. Приватный/неизвестный IP — общий бакет с суточным лимитом."""
    try:
        addr = ipaddress.ip_address(ip)
        private = (addr.is_private or addr.is_loopback or addr.is_reserved
                   or addr.is_multicast or addr.is_link_local)
        if not private:
            return ip, FREE_TRIALS_PER_IP
    except ValueError:
        pass
    return (bucket or "fp:unknown"), FREE_TRIALS_ANON_PER_DAY


def _try_consume_ip_trial(ip: str, bucket: str = "") -> bool:
    key, limit = _trial_bucket(ip, bucket)
    today = datetime.now().date().isoformat()
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR IGNORE INTO ip_trials (ip, day, used) VALUES (?, ?, 0)", (key, today))
            conn.execute("UPDATE ip_trials SET day = ?, used = 0 WHERE ip = ? AND day != ?", (today, key, today))
            cur = conn.execute("UPDATE ip_trials SET used = used + 1 WHERE ip = ? AND used < ?", (key, limit))
            return cur.rowcount == 1
    except Exception as e:
        log.warning("Trial consume %s: %s", key, e)
        return False


def _refund_ip_trial(ip: str, bucket: str = "") -> None:
    key, _limit = _trial_bucket(ip, bucket)
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE ip_trials SET used = MAX(0, used - 1) WHERE ip = ? AND used > 0", (key,))
    except Exception as e:
        log.warning("Trial refund %s: %s", key, e)


def ip_trials_left(request: Request) -> int:
    ip = _resolve_client_ip(request)
    key, limit = _trial_bucket(ip, _anon_bucket(request))
    return max(0, limit - _ip_trials_used_sync(key))


async def aip_trials_left(request: Request) -> int:
    return await asyncio.to_thread(ip_trials_left, request)


def _glossary_fingerprint(glossary) -> str:
    if not glossary:
        return ""
    try:
        items = sorted((str(k), str(v)) for k, v in glossary.items())
        return hashlib.sha256(json.dumps(items, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]
    except Exception:
        return ""


def cache_key(text, source, target, engine, tone="neutral", glossary=None):
    gf = _glossary_fingerprint(glossary)
    raw = f"{source}:{target}:{tone}:{gf}:{text}"
    h = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"{engine}:{h}"


def cache_get(text, source, target, engine, tone="neutral", glossary=None):
    key = cache_key(text, source, target, engine, tone, glossary)
    if key in _mem_cache:
        _mem_cache.move_to_end(key)
        return _mem_cache[key]
    try:
        with get_db() as conn:
            row = conn.execute("SELECT translated FROM translation_cache WHERE text_hash = ?", (key,)).fetchone()
        val = row["translated"] if row else None
        if val is not None:
            _mem_cache[key] = val
            if len(_mem_cache) > CACHE_MEM_MAX:
                _mem_cache.popitem(last=False)
        return val
    except Exception:
        return None


def cache_set(text, source, target, engine, translated, tone="neutral", glossary=None):
    if not translated:
        if target and translated and not detect_untranslated(text, target) and detect_untranslated(translated, target):
            return
        return
    key = cache_key(text, source, target, engine, tone, glossary)
    _mem_cache[key] = translated
    _mem_cache.move_to_end(key)
    if len(_mem_cache) > CACHE_MEM_MAX:
        _mem_cache.popitem(last=False)
    try:
        with get_db() as conn:
            conn.execute("INSERT OR IGNORE INTO translation_cache (text_hash, source_lang, target_lang, engine, translated) VALUES (?, ?, ?, ?, ?)", (key, source, target, engine, translated))
    except Exception:
        pass




async def translate_yandexgpt(text: str, target_lang: str, glossary: Optional[Dict[str, str]] = None, tone: str = "neutral") -> str:
    global _yandex_fatal_until, _yandex_rate_until
    if not yandexgpt_client or not text.strip():
        return text
    if ENABLE_SKIP_TARGET_LANG and is_already_target(text, target_lang):
        return text
    cached = await acache_get(text, "auto", target_lang, "yandexgpt", tone, glossary)
    if cached is not None:
        return cached
    if _breaker_yandex.is_open() or time.time() < _yandex_fatal_until:
        return text
    glossary_block = ""
    if glossary:
        rules = "\n".join(f"- «{k}» → «{v}»" for k, v in glossary.items())
        glossary_block = f"\n\nОБЯЗАТЕЛЬНЫЙ ГЛОССАРИЙ:\n{rules}"
    system_prompt = f"Ты профессиональный переводчик субтитров на {LANGUAGES.get(target_lang, target_lang)}. Сохраняй стиль, имена, термины. Верни только перевод без пояснений.{TONES.get(tone, '')}{glossary_block}"
    try:
        async with _yandex_sem:
            resp = await asyncio.wait_for(yandexgpt_client.chat.completions.create(model=_yc_model_uri(), messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": text}], temperature=0.2, max_tokens=2000), timeout=YANDEX_TIMEOUT_SINGLE)
        out = (resp.choices[0].message.content or "").strip()
        if out:
            _breaker_yandex.record_success()
            _yandex_fatal_until = 0.0
            await acache_set(text, "auto", target_lang, "yandexgpt", out, tone, glossary)
            return out
    except Exception as e:
        status = getattr(e, "status_code", None)
        if status in (401, 402, 403, 404):
            _yandex_fatal_until = time.time() + 120.0
            log.error("YandexGPT auth/fatal status=%s: %s", status, e)
        elif status == 429:
            _yandex_rate_until = time.time() + 3.0
            log.warning("YandexGPT 429 single len=%d", len(text))
            await asyncio.sleep(3.0)
            return text
        else:
            _breaker_yandex.record_failure()
            log.warning("YandexGPT failed: %s", e)
    return text


PLACE_NAMES_HINT = " Названия игр, шоу и передач переводи на русский: Spelling Bee → Конкурс правописания, Trivial Pursuit → Викторина, Word Search → Поиск слов, Hangman → Виселица. Оригинал в скобках не дублируй."

async def translate_yandexgpt_batch(texts: List[str], target_lang: str, context: List[str] = None, glossary: Optional[Dict[str, str]] = None, retries: int = 1, tone: str = "neutral") -> List[str]:
    global _yandex_fatal_until
    if not yandexgpt_client or not texts:
        return texts
    if _breaker_yandex.is_open() or time.time() < _yandex_fatal_until:
        return texts

    _d_cache: Dict[str, str] = {}
    _d_uniq: List[str] = []
    _d_pos: List[int] = []
    _d_map: Dict[str, int] = {}
    for _t in texts:
        if not _t.strip():
            _d_pos.append(-1)
            continue
        if not _has_letters(_t):
            _d_pos.append(-3)
            continue
        _ck = await acache_get(_t, "auto", target_lang, "yandexgpt", tone, glossary)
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

    async def _chunk(chunk: List[str]) -> List[str]:
        global _yandex_fatal_until, _yandex_rate_until, _yandex_429_total
        if not chunk:
            return []
        if _breaker_yandex.is_open() or time.time() < _yandex_fatal_until:
            return list(chunk)
        wait = _yandex_rate_until - time.time()
        if wait > 0:
            await asyncio.sleep(min(wait, 5.0))
        numbered = "\n".join(f"{i+1}. {t}" for i, t in enumerate(chunk))
        prompt = f"{glossary_block}\n{numbered}" if glossary_block else numbered
        _force_ru = False
        rate_limited = False
        stop_split = False
        for attempt in range(retries + 1):
            if _breaker_yandex.is_open() or time.time() < _yandex_fatal_until:
                return list(chunk)
            force_note = " ВАЖНО: предыдущая попытка вернула исходник. ОБЯЗАТЕЛЬНО переведи каждую строку." if _force_ru else ""
            system_prompt = f"Ты профессиональный переводчик субтитров на {LANGUAGES.get(target_lang, target_lang)}. Верни строго пронумерованные строки «1. <текст>», без пояснений. Переводи все строки на целевой язык; если уже на целевом — верни без изменений.{force_note}{TONES.get(tone, '')}{PLACE_NAMES_HINT}"
            try:
                max_tokens = min(4000, max(1200, len(chunk) * 150))
                async with _yandex_sem:
                    resp = await asyncio.wait_for(yandexgpt_client.chat.completions.create(model=_yc_model_uri(), messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": prompt}], temperature=0.2, max_tokens=max_tokens), timeout=YANDEX_TIMEOUT)
                out = _parse_numbered_lines(resp.choices[0].message.content or "", len(chunk))
                if out is not None:
                    noop_pct = sum(1 for a, b in zip(chunk, out) if a.strip() == b.strip()) / max(1, len(chunk))
                    if noop_pct > 0.9 and attempt < retries:
                        _force_ru = True
                        continue
                    _breaker_yandex.record_success()
                    _yandex_fatal_until = 0.0
                    cleaned = [(tr or "").strip() for tr in out]
                    for orig, tr in zip(chunk, cleaned):
                        if tr and tr.strip() != (orig or "").strip():
                            await acache_set(orig, "auto", target_lang, "yandexgpt", tr, tone, glossary)
                    return cleaned
            except asyncio.TimeoutError:
                _breaker_yandex.record_failure()
                log.warning("YandexGPT timeout len=%d", len(chunk))
                stop_split = True
            except Exception as e:
                status = getattr(e, "status_code", None)
                if status in (401, 402, 403, 404):
                    _yandex_fatal_until = time.time() + 120.0
                    log.error("YandexGPT fatal status=%s: %s", status, e)
                    return list(chunk)
                if status == 429:
                    _yandex_429_total += 1
                    rate_limited = True
                    delay = min(2 ** attempt + random.random(), 8.0)
                    _yandex_rate_until = time.time() + delay
                    log.warning("YandexGPT 429 (total=%d) len=%d, pause %.1fs", _yandex_429_total, len(chunk), delay)
                    await asyncio.sleep(delay)
                else:
                    _breaker_yandex.record_failure()
                    log.warning("YandexGPT chunk fail status=%s: %s", status, e)
            if attempt < retries:
                await asyncio.sleep(0.3)
        if rate_limited:
            return list(chunk)
        if len(chunk) <= 1 or stop_split:
            return list(chunk)
        mid = len(chunk) // 2
        left = await _chunk(chunk[:mid])
        right = await _chunk(chunk[mid:])
        return left + right

    _res = await _chunk(_d_uniq)
    _d_tr = dict(enumerate(_res))
    return [(_d_cache.get(t) if _d_pos[i] == -2 else (t if _d_pos[i] in (-1, -3) else _d_tr.get(_d_pos[i], t))) for i, t in enumerate(texts)]


async def translate_gigachat_batch(texts: List[str], target_lang: str, context: List[str] = None, glossary: Optional[Dict[str, str]] = None, retries: int = 0, tone: str = "neutral") -> List[str]:
    global _polish_block_until, _giga_consecutive_timeouts
    if not texts:
        return texts
    if not cloudru_client:
        return texts
    if not _gigachat_available():
        if yandexgpt_client and not _breaker_yandex.is_open() and time.time() >= _yandex_fatal_until:
            log.warning("GigaChat unavailable — fallback YandexGPT (%d)", len(texts))
            return await translate_yandexgpt_batch(texts, target_lang, context, glossary, tone=tone)
        return texts

    _d_cache: Dict[str, str] = {}
    _d_uniq: List[str] = []
    _d_pos: List[int] = []
    _d_map: Dict[str, int] = {}
    for _t in texts:
        if not _t.strip():
            _d_pos.append(-1)
            continue
        if not _has_letters(_t):
            _d_pos.append(-3)
            continue
        _ck = await acache_get(_t, "auto", target_lang, "gigachat", tone, glossary)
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

    ctx_block = "\n".join(f"[контекст] {c}" for c in (context or []) if c.strip())
    glossary_block = ""
    if glossary:
        rules = "\n".join(f"- «{k}» → «{v}»" for k, v in glossary.items())
        glossary_block = f"\n\nГЛОССАРИЙ:\n{rules}\n"
    numbered = "\n".join(f"{i+1}. {t}" for i, t in enumerate(_d_uniq))
    _force_g = False

    for attempt in range(retries + 1):
        if not _gigachat_available():
            break
        force = " ВАЖНО: переведи каждую строку." if _force_g else ""
        prompt = f"{ctx_block}{glossary_block}\nПереведи на язык «{LANGUAGES.get(target_lang, target_lang)}». Сохраняй стиль.{TONES.get(tone, '')}{force} Отвечай строго «1. <текст>».\n\n{numbered}"
        async with _giga_sem:
            try:
                resp = await asyncio.wait_for(_giga_request(messages=[{"role": "system", "content": "Ты переводчик субтитров."}, {"role": "user", "content": prompt}], max_tokens=_giga_max_tokens(len(_d_uniq)), temperature=0.3, timeout=float(GIGACHAT_TIMEOUT)), timeout=float(GIGACHAT_TIMEOUT))
                out = _parse_numbered_lines(resp.choices[0].message.content or "", len(_d_uniq))
                if out is not None:
                    noop = sum(1 for a, b in zip(_d_uniq, out) if a.strip() == b.strip()) / max(1, len(_d_uniq))
                    if noop > 0.85 and attempt < retries:
                        _force_g = True
                        continue
                    _breaker_gigachat.record_success()
                    _giga_consecutive_timeouts = 0
                    _polish_block_until = 0.0
                    for o, t in zip(_d_uniq, out):
                        if t and t.strip() != (o or "").strip():
                            await acache_set(o, "auto", target_lang, "gigachat", t, tone, glossary)
                    _d_tr = dict(enumerate(out))
                    return [(_d_cache.get(t) if _d_pos[i] == -2 else (t if _d_pos[i] in (-1, -3) else _d_tr.get(_d_pos[i], t))) for i, t in enumerate(texts)]
            except asyncio.TimeoutError:
                _giga_consecutive_timeouts += 1
                _block = 600 if _giga_consecutive_timeouts >= 2 else 300
                _mark_gigachat_dead("batch timeout", _block)
                break
            except Exception as e:
                if _is_timeout_error(e):
                    _giga_consecutive_timeouts += 1
                    _block = 600 if _giga_consecutive_timeouts >= 2 else 300
                    _mark_gigachat_dead(f"batch timeout ({type(e).__name__})", _block)
                    break
                status = getattr(e, "status_code", None)
                if status in (401, 402, 403, 404):
                    _mark_gigachat_dead(f"HTTP {status}", 3600)
                    break
                if status == 429:
                    log.warning("GigaChat: 429 после повторов — батч без отключения движка")
                    break
                _breaker_gigachat.record_failure()
                log.warning("GigaChat fail: %s", e)
        if attempt < retries:
            await asyncio.sleep(0.5)
    if yandexgpt_client and not _breaker_yandex.is_open() and time.time() >= _yandex_fatal_until:
        log.warning("GigaChat failed — fallback YandexGPT (%d)", len(texts))
        return await translate_yandexgpt_batch(texts, target_lang, context, glossary, tone=tone)
    return [_d_cache.get(t, t) for t in texts]


async def translate_gigachat_polish_batch(originals: List[str], base_translations: List[str], target_lang: str, glossary: Optional[Dict[str, str]] = None, retries: int = 1, tone: str = "neutral") -> List[str]:
    global _giga_consecutive_timeouts
    if not cloudru_client or not base_translations or not _polish_available():
        return base_translations
    if originals and len(originals) == len(base_translations):
        _pc = [await acache_get(_o, "auto", target_lang, "hybrid", tone, glossary) for _o in originals]
        if all(_v is not None for _v in _pc):
            return list(_pc)
    glossary_block = ""
    if glossary:
        rules = "\n".join(f"- «{k}» → «{v}»" for k, v in glossary.items())
        glossary_block = f"\nГлоссарий: {rules}"
    numbered = "\n".join(f"{i+1}. {b}" for i, b in enumerate(base_translations))
    prompt = f"Отредактируй каждый перевод, сделай естественным, сохрани смысл и имена.{TONES.get(tone, '')}{PLACE_NAMES_HINT}{glossary_block}\nВерни строго «1. <текст>».\n\n{numbered}"
    for attempt in range(retries + 1):
        if not _gigachat_available():
            break
        async with _giga_sem:
            try:
                resp = await asyncio.wait_for(_giga_request(messages=[{"role": "system", "content": "Ты редактор субтитров."}, {"role": "user", "content": prompt}], max_tokens=min(GIGACHAT_MAX_TOKENS, max(600, len(base_translations) * 60)), temperature=0.3, timeout=float(GIGACHAT_POLISH_TIMEOUT)), timeout=float(GIGACHAT_POLISH_TIMEOUT))
                out = _parse_numbered_lines(resp.choices[0].message.content or "", len(base_translations))
                if out is None:
                    log.warning("Hybrid polish parse fail (%d строк): head=%r", len(base_translations), (resp.choices[0].message.content or "")[:300])
                if out is not None:
                    _breaker_hybrid.record_success()
                    _giga_consecutive_timeouts = 0
                    if originals and len(originals) == len(out):
                        for _o, _t in zip(originals, out):
                            if _t and _t.strip() != (_o or "").strip():
                                await acache_set(_o, "auto", target_lang, "hybrid", _t, tone, glossary)
                    return out
            except asyncio.TimeoutError:
                _giga_consecutive_timeouts += 1
                _block = 600 if _giga_consecutive_timeouts >= 2 else 300
                _mark_polish_dead("polish timeout", _block)
                break
            except Exception as e:
                if _is_timeout_error(e):
                    _mark_polish_dead(f"polish timeout ({type(e).__name__})")
                    break
                status = getattr(e, "status_code", None)
                if status in (401, 402, 403, 404):
                    _mark_gigachat_dead(f"polish HTTP {status}", 3600)
                    break
                if status == 429:
                    log.warning("Hybrid polish: 429 от Сбера — повтор через %.1f с", SBER_429_WAIT * (attempt + 1))
                    if attempt < retries:
                        await asyncio.sleep(SBER_429_WAIT * (attempt + 1))
                        continue
                    break
                _breaker_hybrid.record_failure()
                log.warning("Hybrid polish fail: %s", e)
        if attempt < retries:
            await asyncio.sleep(0.5)
    log.warning("Hybrid polish: не удалось — возвращён перевод YandexGPT (%d строк)", len(base_translations))
    if len(base_translations) > 4:
        _mid = len(base_translations) // 2
        _left = await translate_gigachat_polish_batch(
            originals[:_mid], base_translations[:_mid], target_lang, glossary, retries, tone)
        _right = await translate_gigachat_polish_batch(
            originals[_mid:], base_translations[_mid:], target_lang, glossary, retries, tone)
        return _left + _right
    return base_translations


async def translate_hybrid(text: str, target_lang: str, context: Optional[List[str]] = None, glossary: Optional[Dict[str, str]] = None, tone: str = "neutral") -> str:
    global _giga_consecutive_timeouts
    if not text.strip():
        return text
    cached = await acache_get(text, "auto", target_lang, "hybrid", tone, glossary)
    if cached is not None:
        return cached
    if not yandexgpt_client or _breaker_yandex.is_open():
        return await translate_yandexgpt(text, target_lang, glossary, tone=tone)
    base = await translate_yandexgpt(text, target_lang, glossary, tone=tone)
    if base == text or not _polish_available():
        return base
    glossary_block = ""
    if glossary:
        rules = "\n".join(f"- «{k}» → «{v}»" for k, v in glossary.items())
        glossary_block = f"\nГлоссарий: {rules}"
    polish = f"Отредактируй перевод субтитра, сделай естественным.{TONES.get(tone, '')}{glossary_block}\nОригинал: {text}\nМашинный перевод: {base}"
    async with _giga_sem:
        try:
            resp = await asyncio.wait_for(_giga_request(messages=[{"role": "system", "content": "Ты редактор субтитров."}, {"role": "user", "content": polish}], max_tokens=_giga_max_tokens(1), temperature=0.3, timeout=float(GIGACHAT_POLISH_TIMEOUT)), timeout=float(GIGACHAT_POLISH_TIMEOUT))
            out = (resp.choices[0].message.content or "").strip() or base
            _breaker_hybrid.record_success()
            _giga_consecutive_timeouts = 0
            await acache_set(text, "auto", target_lang, "hybrid", out, tone, glossary)
            return out
        except Exception as e:
            if _is_timeout_error(e):
                _giga_consecutive_timeouts += 1
                _block = 600 if _giga_consecutive_timeouts >= 2 else 300
                _mark_polish_dead(f"hybrid timeout ({type(e).__name__})", _block)
            else:
                _breaker_hybrid.record_failure()
                log.warning("Hybrid fail: %s", e)
            return base
def _orig_similar(a: str, b: str) -> bool:
    wa = set(re.findall(r"[a-zа-яё0-9]+", (a or "").lower()))
    wb = set(re.findall(r"[a-zа-яё0-9]+", (b or "").lower()))
    if not wa or not wb:
        return (a or "").strip() == (b or "").strip()
    return len(wa & wb) >= 0.5 * min(len(wa), len(wb))


def detect_duplicates(rows: List[dict]) -> Dict[str, List[int]]:
    same, consec, literal = [], [], []
    seen: Dict[str, str] = {}
    prev = None
    for r in rows:
        t_k = r["translated"].strip().lower()
        o_k = (r.get("original") or "").strip().lower()
        if r.get("already_target"):
            prev = t_k
            continue
        if o_k and t_k and t_k == o_k and len(t_k) >= 3:
            literal.append(r["index"])
        if t_k and t_k == prev and len(t_k) >= 10:
            consec.append(r["index"])
        if t_k and len(t_k) >= 14:
            if t_k in seen and seen[t_k] != o_k and not _orig_similar(seen[t_k], o_k):
                same.append(r["index"])
            else:
                seen[t_k] = o_k
        prev = t_k
    return {"same_translation_diff_origin": same, "consecutive_duplicates": consec, "untranslated_literal": literal}


def _mark_duplicates(rows: List[dict]) -> None:
    dups = detect_duplicates(rows)
    s1, s2, s3 = set(dups["same_translation_diff_origin"]), set(dups["consecutive_duplicates"]), set(dups["untranslated_literal"])
    for r in rows:
        idx = r["index"]
        if r.get("already_target"):
            r["is_translation_dup"] = False
            r["is_consecutive_dup"] = False
            r["is_literal_dup"] = False
            r["duplicate"] = False
            continue
        r["is_translation_dup"] = idx in s1
        r["is_consecutive_dup"] = idx in s2
        r["is_literal_dup"] = idx in s3
        r["duplicate"] = idx in (s1 | s2 | s3)












def validate_ass_sections(text: str) -> List[str]:
    issues = []
    found = set()
    for line in text.splitlines():
        m = ASS_SECTION_RE.match(line.strip())
        if m:
            found.add(m.group(1))
    found_norm = set()
    for _f in found:
        found_norm.add("V4+ Styles" if _f in ("V4+ Styles", "V4 Styles") else _f)
    missing = {"Script Info", "V4+ Styles", "Events"} - found_norm
    if missing:
        issues.append(f"Отсутствуют секции: {', '.join(sorted(missing))}")
    return issues






def extract_speaker(text: str) -> Tuple[Optional[str], str]:
    m = _SPEAKER_BRACKET_RE.match(text.strip())
    if m:
        return m.group(1).strip(), m.group(2).strip()
    m = _SPEAKER_PREFIX_RE.match(text.strip())
    if m:
        sp = m.group(1).strip()
        if len(sp) <= 25:
            return sp, m.group(2).strip()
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
        sp = speaker_map.get(idx)
        if sp and line.strip():
            out.append(f"<v {sp}>{line.strip()}</v>")
        else:
            out.append(line)
    return "\n".join(out)


def apply_speakers_to_ass(subs, speaker_map: Dict[int, str]) -> None:
    if not speaker_map:
        return
    events = [e for e in subs if e.text.strip()]
    for i, ev in enumerate(events):
        sp = speaker_map.get(i)
        if sp:
            ev.name = sp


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
        times, precs = [], []
        pos = 0
        while pos < len(line) and line[pos] == "[":
            end = line.find("]", pos)
            if end == -1:
                break
            p = _parse_ts_token(line[pos:end+1])
            if p is None:
                break
            times.append(p[0])
            precs.append(p[1])
            pos = end + 1
        if times:
            result.append({"times": times, "precisions": precs, "text": line[pos:].strip()})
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












def check_line(text, max_chars, is_lrc=False):
    lines = text.split("\n")
    warnings = [f"Строка длиной {len(l)} > {max_chars}" for l in lines if len(l) > max_chars]
    if not is_lrc and len(lines) > 2:
        warnings.append(f"{len(lines)} строк (>2)")
    return {"too_long": any(len(l) > max_chars for l in lines), "max_line": max((len(l) for l in lines), default=0), "lines": len(lines), "warnings": warnings}


def _bilingual_sep(ext):
    return "|" if ext == ".sub" else "\n"


def _fmt_td(td: timedelta):
    ms = int(td.total_seconds() * 1000)
    return f"{ms//3600000:02d}:{(ms%3600000)//60000:02d}:{(ms%60000)//1000:02d},{ms%1000:03d}"


def _cd_header(filename):
    ascii_name = re.sub(r"[^\w\-.]", "_", filename, flags=re.ASCII) or "file"
    return 'attachment; filename="{0}"; filename*=UTF-8\'\'{1}'.format(ascii_name, quote(filename))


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
    finished_at: float = 0.0
    translation_started_at: float = 0.0
    ext: str = ""
    output_format: str = ""
    target_lang: str = ""
    bilingual: bool = False
    engine: str = "yandexgpt"
    engine_requested: str = ""
    engine_substituted: bool = False
    tone: str = "neutral"
    structured: List[dict] = field(default_factory=list)
    parsed_raw: Optional[object] = None
    sid: str = ""
    tags_before: int = 0
    tags_after: int = 0
    styles_preserved: bool = True
    cps_stats: dict = field(default_factory=dict)
    glossary: dict = field(default_factory=dict)
    auto_wrapped: int = 0
    retimed: int = 0
    encoding_info: dict = field(default_factory=dict)
    file_ranges: List[Tuple[str, int, int]] = field(default_factory=list)
    cancelled: bool = False
    original_bytes: bytes = b""
    original_path: str = ""
    original_filename: str = ""
    structured_total: int = 0
    client_ip: str = ""
    client_bucket: str = ""
    trial_consumed: bool = False
    stage: str = "queued"
    batches_total: int = 0
    batches_done: int = 0
    files_total: int = 0
    files_done: int = 0

    def get_eta_smart(self) -> str:
        if not self.total or self.progress >= self.total or self.status != "translating":
            return ""
        now = time.time()
        start = self.translation_started_at or self.started_at
        elapsed = now - start
        if self.progress <= 0:
            return "первые строки — обычно 5–20 с" if elapsed < 3 else "меньше минуты"
        if elapsed < 3:
            return "меньше минуты"
        rate = self.progress / elapsed
        if rate <= 0:
            return ""
        sec = int((self.total - self.progress) / rate)
        if sec < 15:
            return "меньше 15 сек"
        if sec < 60:
            return f"~{sec} сек"
        if sec < 180:
            return "около 2 минут"
        return f"около {max(1, round(sec / 60))} мин"

    def get_eta_seconds(self) -> Optional[int]:
        if not self.total or self.progress >= self.total or self.status != "translating":
            return None
        start = self.translation_started_at or self.started_at
        elapsed = time.time() - start
        if self.progress <= 0 or elapsed <= 0:
            return None
        rate = self.progress / elapsed
        if rate <= 0:
            return None
        return max(0, int((self.total - self.progress) / rate))

    def elapsed_seconds(self) -> int:
        start = self.translation_started_at or self.started_at
        return max(0, int(time.time() - start))


TASKS: Dict[str, Task] = {}

_BG: "set" = set()

_TASK_HANDLES: Dict[str, "asyncio.Task"] = {}


def spawn(coro):
    """Запускает фоновую задачу, удерживая сильную ссылку (GC не убьёт)."""
    t = asyncio.create_task(coro)
    _BG.add(t)

    def _done(x):
        _BG.discard(x)
        if x.cancelled():
            return
        _exc = x.exception()
        if _exc is not None:
            log.error("Фоновая задача завершилась с ошибкой: %r", _exc)

    t.add_done_callback(_done)
    return t


def spawn_task(task_id: str, coro):
    """spawn() + запоминаем asyncio.Task, чтобы уметь убивать задачу по task_id."""
    t = spawn(coro)
    _TASK_HANDLES[task_id] = t
    t.add_done_callback(lambda _t: _TASK_HANDLES.pop(task_id, None))
    return t


async def _tasks_watchdog():
    """Снимает задачи, зависшие в работе: освобождает слот и возвращает попытку."""
    while True:
        await asyncio.sleep(30)
        _now = time.time()
        for _tid, _t in list(TASKS.items()):
            if _t.status in ("done", "error"):
                continue
            if _now - _t.started_at <= MAX_TASK_SECONDS:
                continue
            _t.cancelled = True
            _t.status = "error"
            _t.error = "Превышено время обработки"
            _t.message = "Превышено время обработки"
            if _t.trial_consumed:
                _t.trial_consumed = False
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        _refund_trial_both, _t.sid, getattr(_t, "client_ip", ""), getattr(_t, "client_bucket", "")
                    )
            log.warning("Watchdog: задача %s снята после %d с", _tid, int(_now - _t.started_at))


def _cleanup_output(path: str):
    if path and os.path.exists(path):
        try:
            os.unlink(path)
        except Exception:
            pass


def _save_original(task, data: bytes) -> None:
    try:
        fd, path = tempfile.mkstemp(prefix="orig_", suffix=".bin")
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        task.original_path = path
        task.original_bytes = b""
    except Exception as e:
        log.warning("save original failed: %s", e)
        task.original_path = ""
        task.original_bytes = data


def _sweep_temp_files(max_age_sec: int = 3600) -> int:
    """Удаляет наши временные файлы старше часа (после OOM/перезапуска)."""
    removed = 0
    now = time.time()
    for prefix in ("orig_", "task_", "vin_"):
        for path in glob.glob(os.path.join(tempfile.gettempdir(), prefix + "*")):
            try:
                if now - os.path.getmtime(path) > max_age_sec:
                    os.unlink(path)
                    removed += 1
            except Exception:
                pass
    if removed:
        log.info("Temp sweep: удалено %d файлов", removed)
    return removed


def _cleanup_task_files(task) -> None:
    _cleanup_output(getattr(task, "output_path", ""))
    _cleanup_output(getattr(task, "original_path", ""))
    task.original_bytes = b""


def cleanup_tasks():
    now = time.time()
    for k in [k for k, v in TASKS.items() if v.status in ("done", "error") and now - (v.finished_at or v.started_at) > TASK_TTL_DONE]:
        _cleanup_task_files(TASKS[k])
        TASKS.pop(k, None)
    if len(TASKS) > MAX_TASKS:
        finished = sorted([k for k, v in TASKS.items() if v.status in ("done", "error")], key=lambda k: TASKS[k].started_at)
        for k in finished[:len(TASKS) - MAX_TASKS]:
            _cleanup_task_files(TASKS[k])
            TASKS.pop(k, None)


def clear_all_tasks():
    for k, v in list(TASKS.items()):
        _cleanup_task_files(v)
    TASKS.clear()


def _check_task(task_id, sid):
    if task_id not in TASKS:
        raise HTTPException(404, "Задача не найдена")
    task = TASKS[task_id]
    if task.sid and sid != task.sid:
        raise HTTPException(403, "Нет доступа")
    return task


async def _stop_task(task_id: str, reason: str = "Заменено новым запросом") -> None:
    """Реально гасит задачу: отменяет asyncio.Task, освобождает память, возвращает попытку."""
    t = TASKS.get(task_id)
    if not t or t.status in ("done", "error"):
        return
    t.cancelled = True
    h = _TASK_HANDLES.pop(task_id, None)
    if h is not None and not h.done():
        h.cancel()
        with contextlib.suppress(BaseException):
            await h
    refund = bool(t.trial_consumed)
    t.trial_consumed = False
    t.status = "error"
    t.stage = "error"
    t.error = reason
    t.message = reason
    t.structured = []
    t.parsed_raw = None
    with contextlib.suppress(Exception):
        _cleanup_task_files(t)
    if refund:
        with contextlib.suppress(Exception):
            await asyncio.to_thread(
                _refund_trial_both, t.sid, getattr(t, "client_ip", ""), getattr(t, "client_bucket", "")
            )
    log.info("Task %s остановлена: %s", task_id, reason)


async def _acquire_task_slot(sid: str) -> None:
    cleanup_tasks()
    for _tid, v in list(TASKS.items()):
        if v.sid == sid and v.status not in ("done", "error"):
            await _stop_task(_tid, "Заменено новым запросом")
    active_global = sum(1 for v in TASKS.values() if v.status not in ("done", "error"))
    if active_global >= MAX_CONCURRENT_TASKS_GLOBAL:
        raise HTTPException(429, detail={"message": "Сервер занят, попробуйте через минуту", "action": "retry_later"})


def _current_file_name(task: Task) -> str:
    if not task.file_ranges:
        return ""
    for name, start, end in task.file_ranges:
        if start <= task.progress < end:
            return name
    return task.file_ranges[-1][0] if task.file_ranges else ""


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
        target_dur = len(clean) / TARGET_CPS
        needed = target_dur - dur_s
        if needed <= 0:
            continue
        if i + 1 < len(sorted_events):
            next_start = sorted_events[i+1].start
            max_extra = (next_start - ev.end).total_seconds() - (MIN_GAP_MS / 1000.0)
        else:
            max_extra = needed
        extra = min(needed, max(0, max_extra))
        if extra > 0.05:
            ev.end = ev.end + timedelta(seconds=extra)
            new_dur = (ev.end - ev.start).total_seconds()
            new_cps = len(clean) / new_dur if new_dur > 0 else 0
            info[id(ev)] = (round(cps, 1), round(new_cps, 1))
            retimed += 1
    return retimed, info


def _latin_ratio(s: str) -> float:
    _letters = [c for c in (s or "") if c.isalpha()]
    if not _letters:
        return 0.0
    return sum(1 for c in _letters if "a" <= c.lower() <= "z") / len(_letters)

async def translate_parsed(parsed, ext, target_lang, output_format, task, offset, grand_total, bilingual, glossary):
    engine = task.engine
    max_chars = _max_chars_for(ext, target_lang)
    rows = []
    log.info("Start: engine=%s target=%s ext=%s items=%d", engine, target_lang, ext, len(parsed))

    batch_size = GIGACHAT_BATCH_SIZE if engine == "gigachat" else (YANDEX_BATCH_SIZE if engine == "yandexgpt" else GIGACHAT_BATCH_SIZE)
    batch_sem = asyncio.Semaphore(BATCH_CONCURRENCY)

    async def run_batch(chunk_originals, uid_list, uid_to_tr):
        if task.cancelled:
            raise TaskCancelled()
        if engine == "yandexgpt":
            res = await translate_yandexgpt_batch(chunk_originals, target_lang, None, glossary, tone=task.tone)
        elif engine == "gigachat":
            res = await translate_gigachat_batch(chunk_originals, target_lang, None, glossary, tone=task.tone)
        else:
            base = list(await translate_yandexgpt_batch(chunk_originals, target_lang, None, glossary, tone=task.tone))
            _bad = [i for i, (o, b) in enumerate(zip(chunk_originals, base))
                    if (o or "").strip() and (b or "").strip() == (o or "").strip()]
            if _bad:
                log.warning("Hybrid: %d строк вернулись без перевода — повтор запроса", len(_bad))
                _retry = await translate_yandexgpt_batch([chunk_originals[i] for i in _bad], target_lang, None, glossary, tone=task.tone)
                for _j, _i in enumerate(_bad):
                    _cand = (_retry[_j] or "").strip()
                    if _cand and _cand != (chunk_originals[_i] or "").strip():
                        base[_i] = _retry[_j]
                _bad = [i for i in _bad if (base[i] or "").strip() == (chunk_originals[i] or "").strip()]
            _todo = [i for i in range(len(base)) if (base[i] or "").strip() != (chunk_originals[i] or "").strip()]
            if _polish_available() and _todo:
                res = list(base)
                for _s in range(0, len(_todo), POLISH_BATCH_SIZE):
                    _seg = _todo[_s:_s + POLISH_BATCH_SIZE]
                    _sub = await translate_gigachat_polish_batch([chunk_originals[i] for i in _seg], [base[i] for i in _seg], target_lang, glossary, tone=task.tone)
                    for _j, _i in enumerate(_seg):
                        _cand = (_sub[_j] or "").strip()
                        if not _cand:
                            continue
                        if _cand == (chunk_originals[_i] or "").strip():
                            continue
                        if _latin_ratio(_cand) > _latin_ratio(base[_i]) + 0.2:
                            continue
                        res[_i] = _sub[_j]
            else:
                _log_polish_skip()
                res = base
            if len(_todo) < len(base):
                log.warning("Гибрид: %d строк без перевода — полировка их пропустила", len(base) - len(_todo))
        for u, tr in zip(uid_list, res):
            uid_to_tr[u] = tr

    if ext == LRC_EXT:
        originals = [_strip_n(it["text"]) for it in parsed]
        uniq_texts: List[str] = []
        text_to_uid: Dict[str, int] = {}
        item_uids: List[int] = []
        already_flags: List[bool] = [False] * len(originals)
        skipped = 0
        for i, orig in enumerate(originals):
            if not orig.strip() or not _has_letters(orig):
                item_uids.append(-1)
                skipped += 1
                continue
            if ENABLE_SKIP_TARGET_LANG and is_already_target(orig, target_lang):
                already_flags[i] = True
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

        uid_to_trans: Dict[int, str] = {}
        if uniq_texts:
            batches = [list(range(i, min(i + batch_size, len(uniq_texts)))) for i in range(0, len(uniq_texts), batch_size)]
            task.batches_total += len(batches)

            async def wrapped(uids):
                nonlocal local_done
                async with batch_sem:
                    chunk = [uniq_texts[u] for u in uids]
                    await run_batch(chunk, uids, uid_to_trans)
                    task.batches_done += 1
                    local_done += sum(uid_weights[u] for u in uids)
                    task.progress = min(grand_total, offset + local_done)
                    task.total = grand_total
                    task.message = f"Переводим LRC: {task.progress} из {task.total} строк · батч {task.batches_done}/{task.batches_total}"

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
            cps = calculate_cps(translated, 3000)
            gloss_applied = bool(glossary) and any(s.lower() in originals[i].lower() and t.lower() in translated.lower() for s, t in (glossary or {}).items())
            rows.append({"index": offset + i, "time": ", ".join(s.strip("[]") for s in ts_strs), "original": originals[i], "translated": translated, "too_long": chk["too_long"], "max_line": chk["max_line"], "warnings": chk["warnings"], "cps": round(cps, 1), "cps_flag": "fast" if cps > CPS_MAX else ("slow" if cps < CPS_MIN else None), "cps_before": None, "cps_after": round(cps, 1), "untranslated": detect_untranslated(translated, target_lang) and not already_flags[i], "fallback": item.get("_fallback", False), "duplicate": False, "is_literal_dup": False, "is_consecutive_dup": False, "is_translation_dup": False, "retimed": False, "wrapped": False, "max_line_before": chk["max_line"], "max_line_after": chk["max_line"], "glossary_applied": gloss_applied, "already_target": already_flags[i]})
        _mark_duplicates(rows)
        task.progress = offset + len(parsed)

        if output_format == "txt":
            out = "\n".join((f"{item.get('original','')}\n{item['text']}" if bilingual else item["text"]) for item in parsed if item["text"].strip())
        else:
            out = compose_lrc(parsed, bilingual=bilingual)
        return out, rows, parsed

    subs = parsed
    events = [e for e in subs if e.text.strip()]
    speaker_map: Dict[int, str] = {}
    originals: List[str] = []
    protected: List[str] = []
    tags_per_event: List[List[str]] = []
    for i, ev in enumerate(events):
        sp, clean = extract_speaker(strip_ass_tags(ev.text))
        if sp:
            speaker_map[i] = sp
        originals.append(clean)
        p, tags = protect_tags(ev.text)
        protected.append(p)
        tags_per_event.append(tags)
    task.tags_before += sum(len(t) for t in tags_per_event)

    uniq_texts: List[str] = []
    text_to_uid: Dict[str, int] = {}
    event_uids: List[int] = []
    already_flags: List[bool] = [False] * len(protected)
    skipped = 0
    for i, p in enumerate(protected):
        if not originals[i].strip() or not _has_letters(originals[i]):
            event_uids.append(-1)
            skipped += 1
            continue
        if ENABLE_SKIP_TARGET_LANG and is_already_target(originals[i], target_lang):
            already_flags[i] = True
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

    uid_to_trans: Dict[int, str] = {}
    if uniq_texts:
        batches = [list(range(i, min(i + batch_size, len(uniq_texts)))) for i in range(0, len(uniq_texts), batch_size)]
        task.batches_total += len(batches)

        async def wrapped_sub(uids):
            nonlocal local_done
            if task.cancelled:
                raise TaskCancelled()
            async with batch_sem:
                chunk = [uniq_texts[u] for u in uids]
                await run_batch(chunk, uids, uid_to_trans)
                task.batches_done += 1
                local_done += sum(uid_weights[u] for u in uids)
                task.progress = min(grand_total, offset + local_done)
                task.total = grand_total
                task.message = f"Переводим: {task.progress} из {task.total} строк · батч {task.batches_done}/{task.batches_total}"

        tasks_list = [asyncio.create_task(wrapped_sub(b)) for b in batches]
        try:
            await asyncio.gather(*tasks_list)
        except BaseException:
            for t in tasks_list:
                t.cancel()
            raise

    for i, ev in enumerate(events):
        u = event_uids[i]
        p_orig = protected[i]
        tr_protected = p_orig if u < 0 else (uid_to_trans.get(u, p_orig) or p_orig)
        is_fb = (u >= 0 and tr_protected.strip() == p_orig.strip())
        ev._fallback = is_fb
        restored = restore_tags(tr_protected, tags_per_event[i])
        ev.text = _strip_n(restored) if ext not in (".ass", ".ssa") else restored
        task.tags_after += count_ass_tags(ev.text)
    for i, ev in enumerate(events):
        sp = speaker_map.get(i)
        if sp and ext in (".srt", ".sub", ".lrc") and not ev.text.startswith(f"{sp}:"):
            ev.text = f"{sp}: {ev.text}"

    for ev in events:
        clean = strip_ass_tags(_strip_n(ev.text))
        ev_start, ev_end = _ensure_td(ev.start), _ensure_td(ev.end)
        dur_ms = (ev_end - ev_start).total_seconds() * 1000
        cps = calculate_cps(clean, dur_ms)
        chk = check_line(clean, max_chars)
        if ext in (".srt", ".vtt", ".ass", ".ssa") and chk["too_long"]:
            new_full = auto_wrap(_strip_n(ev.text), max_chars, is_ass=(ext in (".ass", ".ssa")))
            if new_full != ev.text:
                before_max = max((len(l) for l in strip_ass_tags(_strip_n(ev.text)).split("\n")), default=0)
                ev.text = new_full
                after_max = max((len(l) for l in strip_ass_tags(_strip_n(ev.text)).split("\n")), default=0)
                ev._wrapped = (before_max, after_max)
                task.auto_wrapped += 1

    if ext in (".srt", ".vtt", ".ass", ".ssa"):
        retimed_count, retimed_info = retime_events(events)
    else:
        retimed_count, retimed_info = 0, {}
    task.retimed += retimed_count

    for i, ev in enumerate(events):
        clean_t = strip_ass_tags(_strip_n(ev.text))
        ev_start, ev_end = _ensure_td(ev.start), _ensure_td(ev.end)
        dur_ms = (ev_end - ev_start).total_seconds() * 1000
        cps = calculate_cps(clean_t, dur_ms)
        chk = check_line(clean_t, max_chars)
        rti = retimed_info.get(id(ev))
        gloss_applied = bool(glossary) and any(s.lower() in originals[i].lower() and t.lower() in clean_t.lower() for s, t in (glossary or {}).items())
        sp = speaker_map.get(i)
        row_translated = clean_t
        rows.append({"index": offset + i, "time": f"{_fmt_td(ev_start)} → {_fmt_td(ev_end)}", "original": originals[i], "translated": row_translated, "too_long": chk["too_long"], "max_line": chk["max_line"], "warnings": chk["warnings"], "cps": round(cps, 1), "cps_flag": "fast" if cps > CPS_MAX else ("slow" if cps < CPS_MIN else None), "cps_before": rti[0] if rti else None, "cps_after": rti[1] if rti else round(cps, 1), "untranslated": detect_untranslated(clean_t, target_lang) and not already_flags[i], "fallback": getattr(ev, "_fallback", False), "duplicate": False, "is_literal_dup": False, "is_consecutive_dup": False, "is_translation_dup": False, "retimed": rti is not None, "wrapped": getattr(ev, "_wrapped", None) is not None, "max_line_before": (getattr(ev, "_wrapped", None) or (chk["max_line"], chk["max_line"]))[0], "max_line_after": (getattr(ev, "_wrapped", None) or (chk["max_line"], chk["max_line"]))[1], "glossary_applied": gloss_applied, "already_target": already_flags[i], "duration_ms": round(dur_ms)})
    _mark_duplicates(rows)
    task.progress = offset + len(events)

    if output_format == "txt":
        out = "\n".join((f"{r['original']}\n{r['translated']}" if bilingual else r["translated"]) for r in rows)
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


def compute_quality(rows, task=None) -> dict:
    active = [r for r in rows if not r.get("already_target")]
    total = len(active) or len(rows)
    if not total:
        return {"score": 0, "grade": "—", "total": 0,
                "issues": {"too_long": 0, "cps_fast": 0, "untranslated": 0, "fallback": 0, "duplicates": 0}}
    too_long = sum(1 for r in active if r.get("too_long"))
    cps_fast = sum(1 for r in active if r.get("cps_flag") == "fast")
    untr = sum(1 for r in active if r.get("untranslated") or r.get("is_literal_dup"))
    fb = sum(1 for r in active if r.get("fallback"))
    dup = sum(1 for r in active if r.get("is_consecutive_dup") or r.get("is_translation_dup"))
    penalty = too_long * 1.0 + cps_fast * 0.7 + untr * 1.0 + fb * 1.2 + dup * 0.5
    score = max(0, 100 - round(penalty / max(1, total) * 100))
    if task is not None and not getattr(task, "styles_preserved", True):
        score = max(0, score - 5)
    grade = "отлично" if score >= 90 else "хорошо" if score >= 75 else "средне" if score >= 55 else "требует правки"
    return {"score": score, "grade": grade, "total": total,
            "issues": {"too_long": too_long, "cps_fast": cps_fast, "untranslated": untr,
                       "fallback": fb, "duplicates": dup}}


def build_qc_report(task: Task) -> str:
    rows = task.structured
    lines = ["=" * 60, "ОТЧЁТ О КАЧЕСТВЕ", "=" * 60, f"Дата: {datetime.now().strftime('%Y-%m-%d %H:%M')}", f"Движок: {task.engine}", f"Формат: {task.ext}", f"Файл: {task.filename}", f"Всего реплик: {len(rows)}"]
    if task.encoding_info:
        enc = task.encoding_info.get("encoding", "?")
        conv = task.encoding_info.get("converted", False)
        lines.append(f"Кодировка: {enc}" + (" (UTF-8)" if conv else ""))
    lines.append("")
    cps_values = [r["cps"] for r in rows if r.get("cps", 0) > 0]
    if cps_values:
        avg = sum(cps_values) / len(cps_values)
        fast = sum(1 for r in rows if r.get("cps_flag") == "fast")
        slow = sum(1 for r in rows if r.get("cps_flag") == "slow")
        lines += ["── TIMING ──", f"Средний CPS: {avg:.1f}", f"Быстро (>{CPS_MAX}): {fast}", f"Медленно (<{CPS_MIN}): {slow}"]
        if task.retimed > 0:
            lines.append(f"✓ Удлинено: {task.retimed}")
        lines.append("")
    if task.auto_wrapped > 0:
        lines += ["── AUTO-WRAP ──", f"Перенесено: {task.auto_wrapped}", ""]
    _fixed = []
    for _r in rows:
        if _r.get("wrapped"):
            _fixed.append(f"  #{_r['index'] + 1}: длина {_r.get('max_line_before')} → {_r.get('max_line_after')}")
        if _r.get("retimed"):
            _fixed.append(f"  #{_r['index'] + 1}: CPS {_r.get('cps_before')} → {_r.get('cps_after')}")
    if _fixed:
        lines.append("── ЧТО ИСПРАВЛЕНО ──")
        lines.extend(_fixed[:40])
        if len(_fixed) > 40:
            lines.append(f"  … и ещё {len(_fixed) - 40}")
        lines.append("")
    else:
        lines += ["── ЧТО ИСПРАВЛЕНО ──", "  (автоисправлений не было)", ""]
    untr = [r for r in rows if r.get("untranslated") and not r.get("already_target")]
    if untr:
        lines.append(f"── НЕПЕРЕВЕДЁННЫЕ: {len(untr)} ──")
        for r in untr[:10]:
            lines.append(f"  #{r['index']+1}: {r['translated'][:60]}")
        lines.append("")
    fb = [r for r in rows if r.get("fallback") and not r.get("already_target")]
    if fb:
        lines.append(f"── СБОЙ ДВИЖКА: {len(fb)} ──")
        for r in fb[:10]:
            lines.append(f"  #{r['index']+1}: {r['translated'][:60]}")
        lines.append("")
    if task.tags_before > 0:
        lines.append("── ASS HEALTH ──")
        lines.append(f"Тегов до: {task.tags_before}, после: {task.tags_after}")
        lines.append("✓ Все сохранены" if task.styles_preserved else f"⚠ Потеряно: {task.tags_before - task.tags_after}")
        lines.append("")
    lines.append("=" * 60)
    issue_idx = {r["index"] for r in rows if not r.get("already_target") and (r.get("too_long") or r.get("untranslated") or r.get("fallback") or r.get("duplicate"))}
    total = len(issue_idx) + (0 if task.styles_preserved else 1)
    lines.append("✓ Проблем нет" if total == 0 else f"⚠ Проблем: {total}")
    lines.append("=" * 60)
    return "\n".join(lines)


def _esc(v) -> str:
    """HTML-экранирование значения для вставки в разметку (защита от XSS)."""
    if v is None:
        return ""
    return html_escape(str(v), quote=True)


def build_qc_html(task: Task) -> str:
    rows = task.structured
    cps = task.cps_stats or {}
    enc = task.encoding_info or {}
    issues = []
    _ISSUE_NAMES = {"same_translation_diff_origin": "Дубль перевода при разных оригиналах",
                    "consecutive_duplicates": "Повтор подряд",
                    "untranslated_literal": "Совпал с оригиналом"}
    for _k, _nm in _ISSUE_NAMES.items():
        if cps.get(_k):
            issues.append(f"{_nm}: {_esc(cps[_k])}")
    if not task.styles_preserved:
        issues.append(f"Потеряно тегов ASS: {_esc(task.tags_before - task.tags_after)}")
    fb_count = sum(1 for r in rows if r.get("fallback") and not r.get("already_target"))
    if fb_count:
        issues.append(f"Сбой движка: {_esc(fb_count)}")
    rows_html = []
    for r in rows:
        cls = ""
        if r.get("already_target"):
            cls = ""
        elif r.get("cps_flag") == "fast":
            cls = "row-fast"
        elif r.get("fallback"):
            cls = "row-fallback"
        elif r.get("is_literal_dup"):
            cls = "row-dup"
        elif r.get("untranslated"):
            cls = "row-untr"
        flags = []
        if r.get("retimed") and not r.get("already_target"):
            flags.append(f"<span class='b b-r'>retimed {_esc(r.get('cps_before'))} → {_esc(r.get('cps_after'))}</span>")
        if r.get("cps_flag") == "fast" and not r.get("already_target"):
            flags.append(f"<span class='b b-r'>CPS {_esc(r.get('cps'))}</span>")
        if r.get("fallback") and not r.get("already_target"):
            flags.append("<span class='b b-p'>сбой</span>")
        if r.get("is_literal_dup") and not r.get("already_target"):
            flags.append("<span class='b b-y'>не переведено</span>")
        if r.get("glossary_applied"):
            flags.append("<span class='b b-g'>глоссарий</span>")
        rows_html.append(
            f"<tr class='{cls}'><td>{_esc(r['index'] + 1)}</td><td class='ts'>{_esc(r['time'])}</td>"
            f"<td>{_esc(r['original'][:200])}</td>"
            f"<td>{_esc(r['translated'][:200])}<br>{' '.join(flags)}</td></tr>"
        )
    safe_name = _esc(task.filename)
    return f"""<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8"><title>QC — {safe_name}</title>
<style>body{{font-family:-apple-system,sans-serif;background:#f7f8fb;padding:20px;color:#0f172a;max-width:1200px;margin:0 auto}}h1{{font-size:22px;margin-bottom:12px}}.summary{{background:#fff;border-radius:12px;padding:16px;margin-bottom:16px}}.summary div{{font-size:14px;margin:6px 0}}.summary .k{{color:#64748b;display:inline-block;min-width:220px}}table{{width:100%;border-collapse:collapse;background:#fff;border-radius:12px;overflow:hidden;font-size:13px}}th{{background:#f8fafc;padding:10px;text-align:left;border-bottom:1px solid #e2e8f0}}td{{padding:8px 10px;border-bottom:1px solid #e2e8f0;vertical-align:top}}.ts{{color:#64748b;font-family:monospace;font-size:11px;white-space:nowrap}}.row-fast{{background:#fef2f2}}.row-fallback{{background:#e0e7ff}}.row-dup{{background:#fef3c7}}.row-untr{{background:#fce7f3}}.b{{display:inline-block;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:600;margin-right:4px}}.b-r{{background:#fee2e2;color:#dc2626}}.b-p{{background:#ddd6fe;color:#5b21b6}}.b-y{{background:#fef3c7;color:#92400e}}.b-g{{background:#d1fae5;color:#065f46}}.issues{{background:#fff3cd;border:1px solid #ffc107;border-radius:8px;padding:10px;margin-bottom:16px}}</style></head><body>
<h1>QC: {safe_name}</h1>
<div class="summary"><div><span class="k">Движок:</span><strong>{_esc(task.engine)}</strong></div><div><span class="k">Формат:</span><strong>{_esc(task.ext)}</strong></div><div><span class="k">Всего реплик:</span><strong>{_esc(len(rows))}</strong></div><div><span class="k">Средний CPS:</span><strong>{_esc(cps.get('avg', 0))}</strong></div><div><span class="k">Retimed:</span><strong>{_esc(cps.get('retimed', 0))}</strong></div><div><span class="k">Кодировка:</span><strong>{_esc(enc.get('encoding', '?'))}</strong></div><div><span class="k">Сбой движка:</span><strong>{_esc(fb_count)}</strong></div></div>
{f"<div class='issues'>{'<br>'.join(issues)}</div>" if issues else ""}
<table><thead><tr><th>#</th><th>Тайм-код</th><th>Оригинал</th><th>Перевод</th></tr></thead><tbody>{''.join(rows_html)}</tbody></table></body></html>"""


def _row_skipped_intentionally(r: dict) -> bool:
    """True, если строка намеренно пропущена: уже на целевом языке или без букв."""
    if r.get("already_target"):
        return True
    orig = r.get("original") or ""
    return not orig.strip() or not _has_letters(orig)


def _should_refund_for_failure(rows: List[dict], fallback_count: int, ratio: float) -> bool:
    """True, если перевод фактически не удался и попытку надо вернуть."""
    if ratio <= 0:
        return False
    total = len(rows)
    if total == 0:
        return True
    return (fallback_count / total) >= ratio


async def translate_batch(task_id, files_data, target_lang, output_format, bilingual, engine):
    task = TASKS[task_id]
    tmp_path = None
    try:
        cleanup_tasks()
        task.status = "preparing"
        task.engine = engine
        task.target_lang = target_lang
        task.message = "Разбираем файл…"
        task.stage = "parsing"
        task.files_total = len(files_data)
        if len(files_data) == 1:
            await asyncio.to_thread(_save_original, task, files_data[0][0])
            task.original_filename = files_data[0][1]
        else:
            import zipfile
            buf = io.BytesIO()
            used = set()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for raw, name in files_data:
                    zf.writestr(unique_name(name, used), raw)
            await asyncio.to_thread(_save_original, task, buf.getvalue())
            task.original_filename = "originals.zip"
        parsed_all = []
        grand_total = 0
        failed = []
        for _fi, (raw, name) in enumerate(files_data, 1):
            task.message = f"Читаем файл {_fi} из {len(files_data)}: {name}"
            task.files_done = _fi - 1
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
        task.glossary = user_glossary
        task.status = "translating"
        task.translation_started_at = time.time()
        task.stage = "translating"
        task.message = f"Переводим {grand_total} строк…"
        outputs, all_rows = [], []
        offset = 0
        file_ranges = []
        for _i, (name, ext, parsed) in enumerate(parsed_all, 1):
            if task.cancelled:
                raise TaskCancelled()
            task.files_done = _i
            file_start = offset
            out_text, rows, _ = await translate_parsed(parsed, ext, target_lang, output_format, task, offset, grand_total, bilingual, user_glossary or None)
            outputs.append((name, ext, out_text))
            all_rows.extend(rows)
            offset += len(rows)
            file_ranges.append((name, file_start, offset))
        task.file_ranges = file_ranges
        task.stage = "building"
        task.message = "Собираем результат…"
        single_ext = parsed_all[0][1] if len(parsed_all) == 1 else ""
        ass_issues = []
        for _aname, _aext, _aout in outputs:
            if _aext in (".ass", ".ssa"):
                for _aissue in validate_ass_sections(_aout):
                    ass_issues.append(f"{_aname}: {_aissue}")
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
        task.cps_stats = {"avg": round(sum(cps_values) / len(cps_values), 1) if cps_values else 0, "too_fast": sum(1 for r in all_rows if r.get("cps_flag") == "fast"), "too_slow": sum(1 for r in all_rows if r.get("cps_flag") == "slow"), "too_long": sum(1 for r in all_rows if r.get("too_long")), "auto_wrapped": task.auto_wrapped, "retimed": task.retimed, "glossary_applied": sum(1 for r in all_rows if r.get("glossary_applied")), "fallback_count": sum(1 for r in all_rows if r.get("fallback")), "ass_issues": ass_issues, "same_translation_diff_origin": sum(1 for r in all_rows if r.get("is_translation_dup")), "consecutive_duplicates": sum(1 for r in all_rows if r.get("is_consecutive_dup")), "untranslated_literal": sum(1 for r in all_rows if r.get("is_literal_dup"))}
        already_count = sum(1 for r in all_rows if r.get("already_target"))
        skipped_count = sum(1 for r in all_rows if _row_skipped_intentionally(r))
        task.cps_stats["already_target"] = already_count
        all_skipped = bool(all_rows) and skipped_count == len(all_rows)
        if all_skipped:
            if task.trial_consumed:
                task.trial_consumed = False
                await asyncio.to_thread(_refund_trial_both, task.sid, task.client_ip, task.client_bucket)
            if already_count == len(all_rows):
                task.message = "Файл уже на целевом языке — перевод не требуется (попытка возвращена)."
            else:
                task.message = "Все строки не требуют перевода — попытка возвращена."
            log.info("Batch %s: all %d rows intentionally skipped (already_target=%d), trial refunded", task_id, skipped_count, already_count)
        fb_count = task.cps_stats.get("fallback_count", 0)
        if not all_skipped and _should_refund_for_failure(all_rows, fb_count, TRIAL_REFUND_FALLBACK_RATIO):
            # Движок не перевёл (вернул исходник) — попытку не списываем
            if task.trial_consumed:
                task.trial_consumed = False
                await asyncio.to_thread(_refund_trial_both, task.sid, task.client_ip, task.client_bucket)
            _cleanup_output(task.output_path)
            task.output_path = ""
            task.structured = all_rows
            task.structured_total = len(all_rows)
            task.progress = grand_total
            task.finished_at = time.time()
            task.status = "error"
            task.stage = "error"
            task.error = f"Движок не перевёл {fb_count} из {len(all_rows)} строк — попытка не списана. Попробуйте другой движок."
            task.message = task.error
            log.warning("Batch %s: engine produced no translation (%d/%d), trial refunded", task_id, fb_count, len(all_rows))
            return
        task.progress = grand_total
        task.files_done = task.files_total
        task.finished_at = time.time()
        task.status = "done"
        task.stage = "done"
        task.message = "Готово" + (f" (ошибок: {len(failed)})" if failed else "")
        if task.engine_substituted:
            task.message += f" (GigaChat недоступен — перевёл {task.engine})"
        log.info("Done %s: engine=%s retimed=%d fallback=%d lines=%d", task_id, engine, task.retimed, task.cps_stats["fallback_count"], len(all_rows))
    except asyncio.CancelledError:
        if tmp_path and os.path.exists(tmp_path):
            with contextlib.suppress(Exception):
                os.unlink(tmp_path)
        if task.trial_consumed:
            task.trial_consumed = False
            with contextlib.suppress(Exception):
                await asyncio.to_thread(_refund_trial_both, task.sid, getattr(task, "client_ip", ""), getattr(task, "client_bucket", ""))
        task.finished_at = time.time()
        task.status = "error"
        task.stage = "error"
        task.error = "Отменено"
        task.message = "Отменено"
        task.structured = []
        task.parsed_raw = None
        raise
    except TaskCancelled:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
        if task.trial_consumed:
            task.trial_consumed = False
            await asyncio.to_thread(_refund_trial_both, task.sid, task.client_ip, task.client_bucket)
        task.finished_at = time.time()
        task.status = "error"
        task.stage = "error"
        task.error = "Отменено"
        task.message = "Отменено"
    except Exception as e:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
        if task.trial_consumed:
            task.trial_consumed = False
            await asyncio.to_thread(_refund_trial_both, task.sid, task.client_ip, task.client_bucket)
        task.finished_at = time.time()
        task.status = "error"
        task.stage = "error"
        task.error = str(e)
        task.message = f"Ошибка: {e}"
        log.exception("Batch %s failed", task_id)


def _check_yookassa_ip(request) -> bool:
    """Проверяет только реального клиента (правый недоверенный адрес XFF).

    Перебор всей цепочки позволял обойти фильтр, подставив свой адрес в
    X-Forwarded-For: прокси дописывает настоящий IP справа, поэтому брать
    надо именно его, а не первый присланный клиентом.
    """
    ip_str = _resolve_client_ip(request)
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        log.warning("Webhook rejected: malformed client IP %r xff=%r", ip_str, request.headers.get("x-forwarded-for"))
        return False
    if any(ip in net for net in YOOKASSA_ALLOWED_NETS):
        return True
    # XFF не доверяем (peer приватный, TRUSTED_PROXIES не задан). Пробуем цепочку,
    # чтобы вебхук работал до настройки: токен и проверка платежа в ЮKassa
    # остаются обязательными, поэтому риск ограничен.
    _peer = _parse_ip(request.client.host if request.client else "")
    if _peer is not None and any(_peer in net for net in _PRIVATE_NETS):
        _xff = ", ".join(request.headers.getlist("x-forwarded-for"))
        for _cand in _xff.split(","):
            _a = _parse_ip(_cand)
            if _a is not None and any(_a in net for net in YOOKASSA_ALLOWED_NETS):
                log.warning("Webhook: TRUSTED_PROXIES не задан, принято по XFF")
                return True
    log.warning("Webhook rejected: client IP %s not in YooKassa nets", ip_str)
    return False


def _insert_payment_row(payment_id: str, session_id: str, status: str, confirmation_url: str = "") -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO payments (payment_id, session_id, status, amount, created_at, confirmation_url) "
            "VALUES (?, ?, ?, ?, datetime('now'), ?)",
            (payment_id, session_id, status, PRICE_RUB, confirmation_url or ""),
        )


def _store_payment_url(payment_id: str, confirmation_url: str) -> None:
    """Сохранить ссылку на оплату, чтобы /pay работал без запроса в ЮKassa."""
    if not payment_id or not confirmation_url:
        return
    try:
        with get_db() as conn:
            conn.execute(
                "UPDATE payments SET confirmation_url = ? WHERE payment_id = ? "
                "AND (confirmation_url IS NULL OR confirmation_url = '')",
                (confirmation_url, payment_id),
            )
    except Exception as e:
        log.warning("store payment url %s: %s", payment_id, e)


def _payment_url_stored(payment_id: str) -> str:
    """Ссылка на оплату из БД; пустая строка, если её нет или колонки нет."""
    if not payment_id:
        return ""
    try:
        row = _fetch_payment_row(payment_id)
    except Exception as e:
        log.warning("payment url lookup %s: %s", payment_id, e)
        return ""
    if row is None:
        return ""
    try:
        return str(row["confirmation_url"] or "")
    except Exception:
        return ""


def _fetch_payment_row(pid: str):
    with get_db() as conn:
        return conn.execute("SELECT * FROM payments WHERE payment_id = ?", (pid,)).fetchone()


def _pending_payment_ids(session_id: str) -> List[str]:
    with get_db() as conn:
        rows = conn.execute("SELECT payment_id FROM payments WHERE status='pending' AND session_id=? ORDER BY created_at DESC LIMIT 3", (session_id,)).fetchall()
    return [r["payment_id"] for r in rows]


def _find_session_by_email(email_clean: str):
    with get_db() as conn:
        return conn.execute("SELECT session_id FROM users WHERE email = ? AND unlimited_until > ?", (email_clean, datetime.now().isoformat())).fetchone()


def _mark_payment_succeeded(pid: str) -> None:
    with get_db() as conn:
        conn.execute("UPDATE payments SET status='succeeded', updated_at=CURRENT_TIMESTAMP WHERE payment_id=?", (pid,))


def _payments_by_email(email: str, limit: int = 20) -> List[dict]:
    """Платежи сессий, к которым привязан этот email (любой статус, свежие первыми)."""
    email = (email or "").strip().lower()
    if not email:
        return []
    with get_db() as conn:
        rows = conn.execute(
            "SELECT p.payment_id, p.session_id, p.status, p.amount, p.created_at "
            "FROM payments p JOIN users u ON u.session_id = p.session_id "
            "WHERE LOWER(u.email) = ? ORDER BY p.created_at DESC LIMIT ?",
            (email, int(limit)),
        ).fetchall()
    return [dict(r) for r in rows]


def _active_sessions_by_email(email: str) -> List[str]:
    """Сессии с этим email, у которых подписка активна сейчас."""
    email = (email or "").strip().lower()
    if not email:
        return []
    with get_db() as conn:
        rows = conn.execute(
            "SELECT session_id FROM users WHERE LOWER(email) = ? "
            "AND unlimited_until IS NOT NULL AND unlimited_until > ?",
            (email, datetime.now().isoformat()),
        ).fetchall()
    return [r["session_id"] for r in rows]


YOOKASSA_VERIFY_TIMEOUT = max(2.0, float(_clean_env("YOOKASSA_VERIFY_TIMEOUT", "20")))
PAYMENTS_RECONCILE_SEC = max(0, int(_clean_env("PAYMENTS_RECONCILE_SEC", "120")))


def _recent_pending_payments(limit: int = 20) -> List[dict]:
    """Свежие pending-платежи всех сессий (для автоперепроверки)."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT payment_id, session_id, amount, created_at FROM payments "
            "WHERE status = 'pending' AND created_at > datetime('now', '-2 days') "
            "ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


async def _api_get_payment(pid: str, timeout: Optional[float] = None):
    """GET /payments/{id} напрямую через httpx, с ретраями и ограниченным таймаутом.

    Раньше здесь была одна попытка: сеть из контейнера нестабильна, и проверка
    падала по таймауту, из-за чего оплата не подтверждалась. Теперь те же
    YOOKASSA_ATTEMPTS, что и у создания платежа.
    """
    if not PAYMENTS_ENABLED:
        return None
    limit = timeout if timeout is not None else YOOKASSA_VERIFY_TIMEOUT
    last_err = None
    for attempt in range(1, YOOKASSA_ATTEMPTS + 1):
        try:
            async with _yk_client() as client:
                r = await client.get(
                    f"{YOOKASSA_API}/payments/{pid}",
                    auth=(SHOP_ID, SECRET_KEY),
                    timeout=limit,
                )
        except (httpx.HTTPError, OSError) as e:
            last_err = e
            log.warning("Payment verify %s attempt %d/%d: %r", pid, attempt, YOOKASSA_ATTEMPTS, e)
            if attempt < YOOKASSA_ATTEMPTS:
                await asyncio.sleep(1.0 * attempt)
            continue
        if r.status_code >= 500:
            last_err = f"HTTP {r.status_code}"
            log.warning("Payment verify %s: HTTP %s attempt %d/%d", pid, r.status_code, attempt, YOOKASSA_ATTEMPTS)
            if attempt < YOOKASSA_ATTEMPTS:
                await asyncio.sleep(1.0 * attempt)
            continue
        if r.status_code >= 400:
            log.warning("Payment verify %s: HTTP %s", pid, r.status_code)
            return None
        try:
            data = r.json()
        except Exception as e:
            log.warning("Payment verify %s: bad JSON %s", pid, e)
            return None
        amount = data.get("amount") or {}
        return types.SimpleNamespace(
            id=data.get("id") or pid,
            status=data.get("status"),
            paid=data.get("paid"),
            amount=types.SimpleNamespace(value=amount.get("value"), currency=amount.get("currency")),
            metadata=data.get("metadata") or {},
            confirmation=data.get("confirmation") or {},
        )
    log.warning("Payment verify %s: недоступен после %d попыток: %r", pid, YOOKASSA_ATTEMPTS, last_err)
    return None


def _payment_matches(real, amount: str = PRICE_RUB) -> bool:
    """Платёж succeeded, сумма совпадает и валюта RUB."""
    try:
        if real is None or getattr(real, "status", None) != "succeeded":
            return False
        amount_obj = getattr(real, "amount", None)
        value = getattr(amount_obj, "value", None) if amount_obj is not None else None
        currency = getattr(amount_obj, "currency", None) if amount_obj is not None else None
        if value is None or str(currency or "").upper() != "RUB":
            return False
        return Decimal(str(value)) == Decimal(amount)
    except (InvalidOperation, ValueError):
        return False


async def _verify_payment(pid, raise_on_error: bool = False):
    """Запрос платежа в ЮKassa с ограниченным таймаутом (см. `_api_get_payment`)."""
    try:
        res = await _api_get_payment(pid)
        if res is None and raise_on_error:
            raise RuntimeError(f"payment {pid} unavailable")
        return res
    except Exception as e:
        log.warning("Payment verify %s: %s", pid, e)
        if raise_on_error:
            raise
        return None


async def _payments_reconcile_loop():
    """Самостоятельная сверка pending-платежей с ЮKassa.

    Работает даже если HTTP-уведомления ЮKassa не настроены: раз в
    PAYMENTS_RECONCILE_SEC проверяет свежие pending и активирует подписки.
    """
    while True:
        await asyncio.sleep(max(30, PAYMENTS_RECONCILE_SEC))
        if not PAYMENTS_ENABLED:
            continue
        try:
            rows = await asyncio.to_thread(_recent_pending_payments, 20)
        except Exception as e:
            log.warning("reconcile: БД %s", e)
            continue
        if not rows:
            continue
        for row in rows:
            pid = row.get("payment_id")
            sess_id = row.get("session_id") or ""
            if not pid or not sess_id:
                continue
            real = await _verify_payment(pid)
            if not _payment_matches(real):
                continue
            await asyncio.to_thread(_activate_for_payment, pid, sess_id)
            await asyncio.to_thread(_mark_payment_succeeded, pid)
            log.info("reconcile: платёж %s подтверждён, подписка активирована для %s", pid, sess_id)


@app.get("/health")
async def health():
    # Минимальный ответ: эндпоинт используется только keepalive-пингом
    # (_keepalive_loop) и не должен раскрывать конфигурацию/модель/задачи.
    return {"status": "ok"}


@app.get("/robots.txt", response_class=PlainTextResponse, include_in_schema=False)
async def robots_txt():
    return "\n".join(["User-agent: *", "Disallow: /health", "Disallow: /progress/", "Disallow: /download/", "Disallow: /download-with-edits/", "Disallow: /download-original/", "Disallow: /preview/", "Disallow: /yookassa-webhook/", "Disallow: /qc-report/", "Disallow: /cancel/", "Disallow: /pay", "Disallow: /my", "Disallow: /claim", "Disallow: /check", "Disallow: /payment-success", "Disallow: /access-code", "Disallow: /redeem-code", "Disallow: /diag/", "", f"Sitemap: {BASE_URL}/sitemap.xml"])


@app.get("/sitemap.xml", include_in_schema=False)
async def sitemap_xml():
    today = datetime.now().date().isoformat()
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">', f'<url><loc>{xml_escape(BASE_URL)}/</loc><lastmod>{today}</lastmod><priority>1.0</priority></url>']
    for p in SEO_PAGES.values():
        parts.append(f'<url><loc>{xml_escape(BASE_URL + p["path"])}</loc><lastmod>{today}</lastmod><priority>0.8</priority></url>')
    parts.append(f'<url><loc>{xml_escape(BASE_URL)}/about</loc><lastmod>{today}</lastmod><priority>0.5</priority></url>')
    parts.append(f'<url><loc>{xml_escape(BASE_URL)}/reviews</loc><lastmod>{today}</lastmod><priority>0.5</priority></url>')
    parts.append(f'<url><loc>{xml_escape(BASE_URL)}/info</loc><lastmod>{today}</lastmod><priority>0.5</priority></url>')
    parts.append('</urlset>')
    return Response(content="\n".join(parts), media_type="application/xml")


def ensure_sid(response, sid):
    if sid:
        return sid
    new_sid = uuid.uuid4().hex
    response.set_cookie("sid", new_sid, domain=_cookie_domain(), max_age=60 * 60 * 24 * 365, httponly=True, samesite="lax", secure=IS_HTTPS)
    return new_sid


def _apply_sid_cookie(resp, sid: str):
    """Выставляет cookie sid на фактически возвращаемый ответ (TemplateResponse)."""
    resp.set_cookie("sid", sid, domain=_cookie_domain(), max_age=60 * 60 * 24 * 365, httponly=True, samesite="lax", secure=IS_HTTPS)
    return resp


@app.get("/", response_class=HTMLResponse)
async def index(request: Request, response: Response, sid: Optional[str] = Cookie(None)):
    sid = sid or uuid.uuid4().hex
    user = await aget_user(sid) or await aget_or_create_user(sid)
    unlimited, code_info = await asyncio.gather(
        ais_unlimited(sid),
        (asyncio.to_thread(_ensure_code_sync, sid) if ACCESS_CODE_ENABLED else asyncio.sleep(0, result=None)),
    )
    code_info = code_info or {}
    _sid_left = trials_left_for(sid)
    _ip_left = await aip_trials_left(request)
    trials_left = _sid_left if _sid_left is None else min(_sid_left, _ip_left)
    resp = await asyncio.to_thread(
        templates.TemplateResponse, "index.html", {"request": request, "languages": LANGUAGES, "engines": ENGINES, "unlimited": unlimited, "free_trials_used": user["free_trials_used"], "free_trials_total": FREE_TRIALS, "trials_left": trials_left, "canonical_url": f"{BASE_URL}/", "max_files": MAX_FILES_PER_REQUEST, "payments_enabled": PAYMENTS_ENABLED, "yandexgpt_available": bool(yandexgpt_client), "gigachat_available": _gigachat_available(), "gigachat_reason": (_gigachat_fatal_reason or _gigachat_last_error), "gigachat_retry_in": max(0, int(_gigachat_block_until - time.time()))}
    )
    _apply_sid_cookie(resp, sid)
    if unlimited and ACCESS_CODE_ENABLED:
        code = ""
        reason = ""
        try:
            info = await asyncio.to_thread(_ensure_code_sync, sid) or {}
            code = str(info.get("code") or "").strip()
            reason = str(info.get("reason") or "")
        except Exception as e:
            log.warning("index access code: %s", e)
        block = ""
        if code:
            block = (
                '<div id="tgCodeBar" style="max-width:760px;margin:18px auto 0;padding:14px 16px;'
                'border:1px solid #c7d2fe;background:#eef2ff;border-radius:14px;text-align:center;'
                'font-family:-apple-system,BlinkMacSystemFont,sans-serif;font-size:15px;color:#1b2430">'
                '&#128273; <b>Код доступа для бота:</b> '
                '<span style="letter-spacing:.08em;font-size:18px;font-weight:700">' + code + '</span>'
                '<div style="font-size:13px;color:#4b5563;margin-top:6px">'
                'В Telegram отправьте: <code style="background:#fff;padding:2px 6px;border-radius:6px">/code ' + code + '</code>'
                ' &middot; <a href="/my" style="color:#2563eb;text-decoration:none">Моя подписка</a>'
                ' &middot; <a href="/pay" style="color:#2563eb;text-decoration:none">Оплата</a>'
                '</div></div>'
            )
        elif reason == "no_payment":
            block = (
                '<div id="tgCodeBar" style="max-width:760px;margin:18px auto 0;padding:14px 16px;'
                'border:1px solid #c7d2fe;background:#eef2ff;border-radius:14px;text-align:center;'
                'font-family:-apple-system,BlinkMacSystemFont,sans-serif;font-size:15px;color:#1b2430">'
                '<b>Код по этой оплате уже использован</b> &mdash; новый после новой оплаты'
                '<div style="font-size:13px;color:#4b5563;margin-top:6px">'
                '<a href="/my" style="color:#2563eb;text-decoration:none">Моя подписка</a>'
                ' &middot; <a href="/pay" style="color:#2563eb;text-decoration:none">Оплата</a>'
                '</div></div>'
            )
        if block:
            try:
                html_text = resp.body.decode("utf-8", "ignore")
                if "</body>" in html_text and "tgCodeBar" not in html_text:
                    html_text = html_text.replace("</body>", block + "</body>", 1)
                    resp.body = html_text.encode("utf-8")
                    resp.headers["content-length"] = str(len(resp.body))
            except Exception as e:
                log.warning("index inject: %s", e)
    try:
        price = str(PRICE_RUB).split(".")[0]
        nav = (
            '<div id="payNav" style="max-width:760px;margin:18px auto 0;padding:18px 20px;'
            'border:1px solid #e3e8ef;background:#fff;border-radius:16px;text-align:center;'
            'font-family:-apple-system,BlinkMacSystemFont,sans-serif;color:#1b2430;'
            'box-shadow:0 6px 20px rgba(37,99,235,.07)">'
        )
        if unlimited:
            nav += (
                '<div style="font-size:15px;color:#059669;font-weight:800;margin-bottom:12px">'
                '&#10003; Подписка активна</div>'
                '<a href="/my" style="display:inline-block;padding:12px 24px;border-radius:11px;'
                'background:#2563eb;color:#fff;font-weight:700;text-decoration:none;font-size:15px">'
                'Код для бота и моя подписка</a>'
            )
        elif PAYMENTS_ENABLED:
            nav += (
                '<div style="font-size:16px;font-weight:800;margin-bottom:6px">Безлимит на '
                + str(UNLIMITED_DAYS) + ' дней &mdash; ' + price + ' &#8381;</div>'
                '<div style="font-size:13px;color:#6b7785;margin-bottom:14px">'
                'Без счётчика попыток &middot; 6 форматов &middot; 3 движка &middot; бот в Telegram</div>'
                '<a href="/pay" style="display:inline-block;padding:13px 28px;border-radius:11px;'
                'background:#2563eb;color:#fff;font-weight:800;text-decoration:none;font-size:16px;'
                'box-shadow:0 4px 14px rgba(37,99,235,.28)">Оплатить ' + price + ' &#8381;</a>'
            )
        else:
            nav += (
                '<a href="/my" style="display:inline-block;padding:11px 22px;border-radius:11px;'
                'background:#2563eb;color:#fff;font-weight:700;text-decoration:none;font-size:15px">'
                'Моя подписка</a>'
            )
        nav += (
            '<div style="margin-top:14px;display:flex;gap:8px;justify-content:center;flex-wrap:wrap">'
            '<a href="/about" style="display:inline-block;padding:9px 18px;border-radius:10px;'
            'border:1px solid #e3e8ef;background:#f8fafc;color:#1b2430;font-weight:600;'
            'text-decoration:none;font-size:13px">Что входит в подписку</a>'
        )
        if BOT_URL:
            nav += (
                '<a href="' + BOT_URL + '" style="display:inline-block;padding:9px 18px;border-radius:10px;'
                'border:1px solid #e3e8ef;background:#f8fafc;color:#1b2430;font-weight:600;'
                'text-decoration:none;font-size:13px">@' + xml_escape(BOT_USERNAME) + ' в Telegram</a>'
            )
        nav += '</div></div>'
        html_text = resp.body.decode("utf-8", "ignore")
        if "</body>" in html_text and "payNav" not in html_text:
            html_text = html_text.replace("</body>", nav + "</body>", 1)
            resp.body = html_text.encode("utf-8")
            resp.headers["content-length"] = str(len(resp.body))
    except Exception as e:
        log.warning("index nav inject: %s", e)
    return resp


@app.post("/review")
@limiter.limit("10/minute")
async def submit_review(request: Request, response: Response, task_id: str = Form(""), rating: int = Form(0), comment: str = Form(""), sid: Optional[str] = Cookie(None)):
    sid = ensure_sid(response, sid)
    if not REVIEWS_ENABLED:
        raise HTTPException(503, detail={"message": "Отзывы пока недоступны", "action": "wait"})
    task = TASKS.get(str(task_id or ""))
    if not task or task.sid != sid:
        raise HTTPException(400, detail={"message": "Отзыв можно оставить только к своему завершённому переводу", "action": "reload"})
    if task.status != "done":
        raise HTTPException(400, detail={"message": "Перевод ещё не готов", "action": "wait"})
    res = await asyncio.to_thread(
        _review_add, str(task_id), sid, int(rating or 0), comment or "",
        getattr(task, "engine", ""), getattr(task, "target_lang", ""), len(task.structured or []),
    )
    if not res.get("ok"):
        _msg = {
            "rating": "Оценка — от 1 до 5 звёзд",
            "task": "Нет задачи",
            "disabled": "Отзывы недоступны",
            "db": "Ошибка базы, попробуйте позже",
        }.get(res.get("reason"), "Не удалось сохранить отзыв")
        raise HTTPException(400, detail={"message": _msg, "action": "review"})
    log.info("review: task=%s rating=%s published=%s", str(task_id)[:8], res.get("rating"), res.get("published"))
    return res


def _stars_html(rating) -> str:
    try:
        r = int(rating)
    except Exception:
        r = 0
    r = max(0, min(5, r))
    return "★" * r + "☆" * (5 - r)


@app.get("/reviews.json", include_in_schema=False)
async def reviews_json(limit: int = 30, offset: int = 0):
    st = await asyncio.to_thread(_review_stats, True)
    items = await asyncio.to_thread(_review_list, limit, offset)
    return {
        "enabled": REVIEWS_ENABLED,
        "count": st.get("count", 0),
        "avg": st.get("avg", 0.0),
        "dist": st.get("dist", {}),
        "by_engine": st.get("engines", []),
        "items": [
            {
                "rating": int(it.get("rating") or 0),
                "text": it.get("text") or "",
                "engine": it.get("engine") or "",
                "target_lang": it.get("target_lang") or "",
                "rows": int(it.get("rows") or 0),
                "created_at": str(it.get("created_at") or "")[:16],
            }
            for it in items
        ],
    }


@app.get("/reviews", response_class=HTMLResponse, include_in_schema=False)
async def reviews_page(request: Request, limit: int = 50, offset: int = 0):
    st = await asyncio.to_thread(_review_stats, True)
    items = await asyncio.to_thread(_review_list, limit, offset)
    count = int(st.get("count", 0) or 0)
    avg = float(st.get("avg", 0.0) or 0.0)
    cards = []
    for it in items:
        r = int(it.get("rating") or 0)
        txt = html_escape(str(it.get("text") or ""))
        if not txt.strip():
            txt = "<span style=\"color:#94a3b8\">без комментария</span>"
        meta = " · ".join(x for x in [
            str(it.get("engine") or ""),
            str(it.get("target_lang") or ""),
            (f"{int(it.get('rows') or 0)} строк" if it.get("rows") else ""),
            str(it.get("created_at") or "")[:10],
        ] if x)
        cards.append(
            "<div class='rv-card'>"
            f"<div class='rv-stars'>{_stars_html(r)}</div>"
            f"<div class='rv-text'>{txt}</div>"
            f"<div class='rv-meta'>{html_escape(meta)}</div>"
            "</div>"
        )
    engines = st.get("engines") or []
    eng_html = ""
    if engines:
        eng_html = "<div class='rv-engines'>" + " · ".join(
            f"{html_escape(str(e.get('engine')))}: <b>{e.get('avg')}</b> ({int(e.get('count') or 0)})"
            for e in engines
        ) + "</div>"
    if count > 0:
        summary = (
            f"<div class='rv-summary'><span class='rv-big'>{avg:.1f}</span> "
            f"<span class='rv-stars'>{_stars_html(int(round(avg)))}</span>"
            f"<span class='rv-cnt'>из 5 · {count} отзывов</span></div>"
        )
    else:
        summary = "<div class='rv-summary'><span class='rv-cnt'>Пока нет отзывов — оставьте первый после перевода.</span></div>"
    ld = ""
    if count >= 5:
        ld = "<script type=\"application/ld+json\">" + json.dumps({
            "@context": "https://schema.org",
            "@type": "Product",
            "name": "Перевод субтитров Yessnap",
            "aggregateRating": {"@type": "AggregateRating", "ratingValue": round(avg, 1), "reviewCount": count},
        }, ensure_ascii=False) + "</script>"
    body = (
        "<!DOCTYPE html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<title>Отзывы о переводе субтитров</title>"
        "<style>body{font-family:-apple-system,sans-serif;background:#f5f7fb;color:#1b2430;margin:0;padding:16px}"
        ".wrap{max-width:760px;margin:0 auto}h1{font-size:22px;margin:0 0 12px}"
        ".rv-summary{background:#fff;border:1px solid #e3e8ef;border-radius:14px;padding:16px;margin-bottom:14px;display:flex;gap:10px;align-items:center;flex-wrap:wrap}"
        ".rv-big{font-size:34px;font-weight:800}.rv-stars{color:#f59e0b;font-size:18px;letter-spacing:1px}"
        ".rv-cnt{color:#6b7785;font-size:13px}.rv-engines{color:#6b7785;font-size:12px;margin-bottom:12px}"
        ".rv-card{background:#fff;border:1px solid #e3e8ef;border-radius:14px;padding:14px;margin-bottom:10px}"
        ".rv-text{font-size:15px;line-height:1.5;margin:6px 0;white-space:pre-wrap;word-break:break-word}"
        ".rv-meta{color:#6b7785;font-size:12px}.rv-empty{background:#fff;border:1px dashed #cbd5e1;border-radius:14px;padding:18px;color:#6b7785}"
        "a.back{display:inline-block;margin-top:16px;color:#2563eb;text-decoration:none;font-weight:600}</style>"
        "</head><body><div class=\"wrap\">"
        "<h1>Отзывы о переводе субтитров</h1>"
        + summary + eng_html
        + ("".join(cards) if cards else "<div class='rv-empty'>Отзывов пока нет.</div>")
        + "<a class=\"back\" href=\"/\">← На главную</a>"
        + "</div>" + ld + "</body></html>"
    )
    return HTMLResponse(body)


@app.get("/my", response_class=HTMLResponse, include_in_schema=False)
async def my_page(request: Request, sid: Optional[str] = Cookie(None)):
    sid = sid or uuid.uuid4().hex
    unlimited = await ais_unlimited(sid)
    trials = await atrials_left(sid)
    user = await aget_user(sid)
    until = ""
    if user and user.get("unlimited_until"):
        until = str(user["unlimited_until"])[:10]
    code = ""
    code_reason = ""
    if unlimited and ACCESS_CODE_ENABLED:
        info = await asyncio.to_thread(_ensure_code_sync, sid) or {}
        code = str(info.get("code") or "")
        code_reason = str(info.get("reason") or "")
    bot = BOT_USERNAME
    bot_row = f'<p>Бот: <a href="https://t.me/{bot}" style="color:#2563eb">@{bot}</a></p>' if bot else ""
    if unlimited:
        status = f'<h2 style="color:#059669;margin:0 0 8px">✓ Подписка активна</h2><p style="margin:0 0 16px;color:#64748b">Действует до {until or "—"}</p>'
        code_block = (
            f'<div style="background:#f1f5f9;border-radius:12px;padding:16px;margin-bottom:16px">'
            f'<div style="font-size:13px;color:#64748b;margin-bottom:6px">Код доступа для бота</div>'
            f'<div style="font-size:26px;font-weight:700;letter-spacing:0.08em">{code or "—"}</div>'
            f'<div style="font-size:13px;color:#64748b;margin-top:8px">В боте отправьте: <code>/code {code or "КОД"}</code></div>'
            f'</div>'
        ) if code else (
            '<p style="color:#b45309;margin:0 0 8px">Код по этой оплате уже использован. Новый код — после новой оплаты подписки.</p>'
            '<p style="font-size:13px;color:#64748b"><a href="/pay" style="color:#2563eb">Оплатить продление — 299 ₽</a></p>'
            if code_reason == "no_payment" else
            '<p style="color:#b45309">Код выдаётся после оплаты подписки.</p>'
        )
    else:
        status = f'<h2 style="color:#b45309;margin:0 0 8px">Подписка не активна</h2><p style="margin:0 0 16px;color:#64748b">Бесплатных попыток осталось: {trials if trials is not None else "—"}</p>'
        code_block = f'<p><a href="/pay" style="color:#2563eb">Оплатить подписку — 299 ₽</a></p><p style="font-size:13px;color:#64748b">Уже оплатили? <a href="/claim" style="color:#2563eb">Восстановить доступ</a></p>'
    html = (
        '<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<title>Моя подписка</title></head>'
        '<body style="font-family:-apple-system,sans-serif;background:#f5f7fb;color:#1b2430;padding:16px;line-height:1.6">'
        '<div style="max-width:640px;margin:0 auto">'
        '<h1 style="font-size:22px;margin:0 0 16px">Моя подписка</h1>'
        '<div style="background:#fff;border:1px solid #e3e8ef;border-radius:16px;padding:20px">'
        + status + code_block + bot_row +
        '</div>'
        '<p style="text-align:center;color:#64748b;font-size:13px;margin-top:20px">'
        '<a href="/" style="color:#64748b">На главную</a></p>'
        '</div></body></html>'
    )
    resp = HTMLResponse(html)
    _apply_sid_cookie(resp, sid)
    return resp


def _about_html() -> str:
    price = str(PRICE_RUB).split(".")[0]
    bot = "" if not BOT_URL else (
        '<p><b>Telegram-бот:</b> <a href="' + BOT_URL + '" style="color:#2563eb">@' + xml_escape(BOT_USERNAME) + '</a> — '
        'пришлите файл субтитров в чат и получите готовый перевод.</p>')
    css = (
        ':root{--bg:#f5f7fb;--card:#fff;--text:#1b2430;--muted:#6b7785;--accent:#2563eb;--border:#e3e8ef}'
        '*{box-sizing:border-box;margin:0;padding:0}'
        'body{font-family:-apple-system,BlinkMacSystemFont,sans-serif;background:var(--bg);color:var(--text);line-height:1.6;padding:16px}'
        '.wrap{max-width:760px;margin:0 auto}'
        'header{padding:24px 0;text-align:center}'
        'header h1{font-size:24px;margin-bottom:8px}header p{color:var(--muted);font-size:15px}'
        '.card{background:var(--card);border:1px solid var(--border);border-radius:16px;padding:20px;margin-top:16px}'
        '.card h2{font-size:17px;margin-bottom:12px}'
        '.card ul{list-style:none;padding:0;margin:0}'
        '.card li{font-size:14px;margin-bottom:8px;padding-left:14px;position:relative}'
        '.card li::before{content:"•";position:absolute;left:0;color:var(--accent)}'
        '.eng{border:1px solid var(--border);border-radius:12px;padding:14px;margin-top:10px}'
        '.eng h3{font-size:15px;margin-bottom:6px}'
        '.eng p{font-size:13px;margin-bottom:6px}'
        '.plus{color:#065f46}.minus{color:#b45309}'
        '.lede{font-size:14px;color:var(--muted);margin-bottom:8px}'
        '.links{text-align:center;padding:20px 0;font-size:14px;color:var(--muted)}'
        '.links a{color:var(--accent);text-decoration:none}'
        'ol{list-style:none;padding:0;margin:0}ol li{font-size:14px;margin-bottom:8px}'
        'code{background:#eef2ff;padding:2px 6px;border-radius:6px;font-size:13px}'
        '.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:12px;margin-top:12px}'
        '.diff{background:#fff;border:1px solid var(--border);border-radius:14px;padding:14px}'
        '.diff .ico{font-size:20px;line-height:1;margin-bottom:6px}'
        '.diff h3{font-size:14px;margin:0 0 4px;color:var(--text)}'
        '.diff p{font-size:13px;color:#4b5563;margin:0}'
        '.when{color:#1d4ed8;font-size:13px;margin-top:6px}'
        '.engs{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:12px;margin-top:12px}'
        '.engs .eng{margin-top:0}'
        '.hero{background:linear-gradient(135deg,#eff6ff,#f5f3ff);border:1px solid #c7d2fe;border-radius:18px;padding:22px;text-align:center;margin-top:16px}'
        '.hero .price{font-size:30px;font-weight:900;letter-spacing:-.02em;color:#1b2430}'
        '.hero .price span{font-size:15px;font-weight:600;color:#6b7785}'
        '.hero .hero-lede{font-size:14px;color:#4b5563;margin:8px 0 16px}'
        '.cta{display:inline-block;padding:12px 26px;border-radius:12px;background:#2563eb;color:#fff;font-weight:800;text-decoration:none;font-size:15px;box-shadow:0 4px 14px rgba(37,99,235,.28);margin:0 4px}'
        '.cta-2{background:#fff;color:#1b2430;border:1px solid #c7d2fe;font-weight:700;box-shadow:none}'
    )

    return (
        '<!DOCTYPE html><html lang="ru"><head><meta charset="UTF-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1.0">'
        '<title>Что входит в подписку — Переводчик субтитров</title>'
        '<style>' + css + '</style></head><body><div class="wrap">'
        '<header><h1>Переводчик субтитров</h1>'
        '<p>Что умеет сервис и за что вы платите ' + price + ' ₽</p></header>'
        '<div class="hero"><div class="price">' + price + ' &#8381; <span>/ ' + str(UNLIMITED_DAYS) + ' дней</span></div>'
        '<p class="hero-lede">Безлимит: без счётчика переводов, все форматы, три движка, бот в Telegram.</p>'
        '<a class="cta" href="/pay">Оплатить ' + price + ' &#8381;</a> <a class="cta cta-2" href="/my">Моя подписка</a></div>'

        '<div class="card"><h2>📦 Что можно перевести</h2><ul>'
        '<li><b>Файлы субтитров:</b> <code>.srt</code> <code>.ass</code> <code>.ssa</code> '
        '<code>.vtt</code> <code>.sub</code> <code>.lrc</code> — до 5 файлов за раз, до 5 МБ каждый (20 МБ суммарно).</li>'
        '<li><b>Видео и аудио:</b> mp4, mov, mkv, avi, webm, mp3, wav, m4a, aac, ogg, flac — распознаём речь и переводим. '
        'Можно файлом или ссылкой.</li>'
        '<li><b>12 языков:</b> русский, английский, немецкий, французский, испанский, итальянский, '
        'китайский, японский, корейский, турецкий, украинский, польский.</li>'
        '<li><b>Telegram-бот:</b> файл в чат — перевод обратно. Без установки и без захода на сайт.</li>'
        '</ul></div>'

        '<div class="card"><h2>💳 За что ' + price + ' ₽ — ' + str(UNLIMITED_DAYS) + ' дней</h2>'
        '<p class="lede">Одна оплата даёт ' + str(UNLIMITED_DAYS) + ' дней без счётчика попыток. '
        'Продление — новой оплатой: остаток дней суммируется, а не сгорает.</p><ul>'
        '<li>Без ограничения по числу переводов — в отличие от 3 бесплатных попыток.</li>'
        '<li>Все шесть форматов; <b>тайм-коды и стили ASS/SSA сохраняются</b> — теги не переводится.</li>'
        '<li>Три движка (YandexGPT, GigaChat, Гибрид) и четыре тона перевода.</li>'
        '<li>Глоссарий до 10 терминов: имена и термины переводятся одинаково во всех сериях.</li>'
        '<li>Двуязычные субтитры: оригинал и перевод в каждой реплике.</li>'
        '<li>Ретайминг CPS и перенос длинных строк — текст не вылезает из кадра.</li>'
        '<li>Предпросмотр с правкой, подсветкой проблем и диффом «было → стало»; QC-отчёт.</li>'
        '<li>Видео и аудио → субтитры: распознавание речи и перевод.</li>'
        '<li>Тот же лимит в Telegram-боте.</li>'
        '<li>Кэш переводов 60 дней и автоопределение кодировки (UTF-8, UTF-16, cp1251).</li>'
        '</ul></div>'

        '<div class="card"><h2>✨ Чем отличается от других переводчиков</h2>'
        '<p class="lede">Каждый пункт — про то, что обычно ломается при переводе субтитров.</p>'
        '<div class="grid">'
        '<div class="diff"><div class="ico">🎨</div><h3>Не ломает стили ASS/SSA</h3>'
        '<p>ASS — это не просто текст: теги <code>{\\i1}</code>, цвета, позиции. Они защищаются при переводе и проверяются после — сервис честно скажет, если тег потерялся.</p></div>'
        '<div class="diff"><div class="ico">⏱️</div><h3>Держит тайминги</h3>'
        '<p>Если перевод длиннее оригинала, реплика удлиняется — но не залезает на следующую. Строки длиннее 42 символов (норма Netflix) подсвечиваются и переносятся.</p></div>'
        '<div class="diff"><div class="ico">👀</div><h3>Видно, что сделано</h3>'
        '<p>Предпросмотр по строкам, дифф «было → стало» с подсветкой изменённых слов, оценка качества и QC-отчёт. Не «скачайте и проверьте сами».</p></div>'
        '<div class="diff"><div class="ico">📖</div><h3>Глоссарий</h3>'
        '<p>Имена и термины задаются один раз — <code>Stark → Старк</code>, <code>Winterfell → Винтерфелл</code> — и соблюдаются во всём файле.</p></div>'
        '<div class="diff"><div class="ico">🗣️</div><h3>Имена говорящих не теряются</h3>'
        '<p><code>JOHN:</code> в SRT, <code>&lt;v Speaker&gt;</code> в VTT, имя в ASS — сохраняются, а не срезаются при переводе.</p></div>'
        '<div class="diff"><div class="ico">🔤</div><h3>Старые кодировки открываются</h3>'
        '<p>cp1251, UTF-16, UTF-8 с BOM определяются автоматически и конвертируются. Файл из 2008 года не упадёт с «ошибка кодировки».</p></div>'
        '<div class="diff"><div class="ico">🎬</div><h3>Видео и аудио → субтитры</h3>'
        '<p>Не только файлы: загрузите MP4 или вставьте ссылку — получите SRT с переводом.</p></div>'
        '<div class="diff"><div class="ico">🤖</div><h3>Telegram-бот</h3>'
        '<p>Тот же движок в чате: пришлите файл — вернётся перевод. Подписка одна на сайт и бота.</p></div>'
        '<div class="diff"><div class="ico">🛡️</div><h3>Не сжигает попытку за сбой</h3>'
        '<p>Если движок не перевёл — таймаут, лимит, ошибка — бесплатная попытка возвращается. Списывается только за реальный результат.</p></div>'
        '<div class="diff"><div class="ico">⏳</div><h3>Кэш на 60 дней</h3>'
        '<p>Второй прогон того же текста идёт мгновенно: повторы, правки, перезаливка.</p></div>'
        '</div></div>'

        '<div class="card"><h2>🧠 Движки перевода — чем отличаются</h2>'
        '<p class="lede">Все три переводят субтитры с сохранением тайм-кодов. Разница — в скорости и в том, '
        'как текст звучит.</p>'
        '<div class="engs">'
        '<div class="eng"><h3>🎯 YandexGPT</h3>'
        '<p class="plus">+ Самый быстрый и предсказуемый: редко падает на таймауте.</p>'
        '<p class="plus">+ Хорошая русская норма, пунктуация и оформление реплик; дешевле по токенам.</p>'
        '<p class="minus">− Иногда буквалит: калька с английского, суховатый стиль.</p>'
        '<p class="when">Когда выбирать: большие файлы, когда нужна скорость — 5000 строк без ожидания.</p></div>'
        '<div class="eng"><h3>🧠 GigaChat</h3>'
        '<p class="plus">+ Лучше держит связность диалога между репликами и «кто кому говорит».</p>'
        '<p class="plus">+ Живее разговорная речь, естественнее шутки и сленг; хорошо для длинных серий.</p>'
        '<p class="minus">− Медленнее и менее стабилен: тяжёлые модели могут не ответить за таймаут.</p>'
        '<p class="when">Когда выбирать: диалоговые сериалы и разговорная речь — там важна интонация.</p></div>'
        '<div class="eng"><h3>⚡ Гибрид</h3>'
        '<p class="plus">+ YandexGPT переводит, GigaChat редактирует: формулировки естественнее, меньше кальки с английского.</p>'
        '<p class="plus">+ Лучший результат на именах, иронии и сленге — сохраняет деление на реплики и стиль сериала.</p>'
        '<p class="minus">− Два прохода, поэтому дольше, чем один движок.</p>'
        '<p class="when">Когда выбирать: финальный релиз, где важнее качество. Файлы до ~500 строк — разница во времени не критична.</p>'
        '<p class="when">Что учесть: если GigaChat не отвечает, редактура пропускается и вы получаете базовый перевод YandexGPT — он уже пригоден, просто без «причёсывания».</p></div>'
        '</div>'

        '<div class="card"><h2>🎭 Тон перевода</h2><ul>'
        '<li><b>Нейтральный</b> — по умолчанию, ровный стиль.</li>'
        '<li><b>Формальный</b> — обращение на «вы», литературная норма.</li>'
        '<li><b>Разговорный</b> — на «ты», живее и короче.</li>'
        '<li><b>Художественный</b> — плавный литературный перевод без кальки.</li>'
        '<li><b>Для детей</b> — простые слова и короткие фразы.</li>'
        '</ul></div>'

        '<div class="card"><h2>🤖 Telegram-бот</h2>' + bot +
        '<ol><li>Отправьте боту файл <code>.srt</code>, <code>.ass</code>, <code>.vtt</code>, '
        '<code>.sub</code> или <code>.lrc</code> (до 20 МБ) — он вернёт готовый перевод.</li>'
        '<li><code>/lang</code> — язык перевода, <code>/stats</code> — попытки и подписка.</li>'
        '<li>Подписка одна на сайт и бота: после оплаты возьмите код на странице '
        '<a href="/my" style="color:#2563eb">Моя подписка</a> и введите в боте '
        '<code>/code ВАШКОД</code>.</li></ol></div>'

        '<div class="links"><a href="/">На главную</a> &middot; '
        '<a href="/my">Моя подписка</a> &middot; <a href="/pay">Оплата</a> &middot; '
        '<a href="/info">Информация</a></div>'
        '</div></body></html>'
    )


@app.get("/about", response_class=HTMLResponse, include_in_schema=False)
async def about_page():
    return HTMLResponse(_about_html())
@app.get("/info", response_class=HTMLResponse)
async def info_page(request: Request):
    return templates.TemplateResponse("info.html", {"request": request, "contact_email": CONTACT_EMAIL, "inn": INN})


@app.get("/translate-{fmt}", response_class=HTMLResponse)
async def seo_landing(fmt: str, request: Request, response: Response, sid: Optional[str] = Cookie(None)):
    page = SEO_PAGES.get(fmt)
    if not page:
        raise HTTPException(404)
    sid = sid or uuid.uuid4().hex
    user = await aget_user(sid) or await aget_or_create_user(sid)
    unlimited = await ais_unlimited(sid)
    resp = templates.TemplateResponse("translate_format.html", {"request": request, "languages": LANGUAGES, "engines": ENGINES, "unlimited": unlimited, "free_trials_used": user["free_trials_used"], "free_trials_total": FREE_TRIALS, "trials_left": max(0, FREE_TRIALS - user["free_trials_used"]), "canonical_url": BASE_URL + page["path"], "page": page, "seo_pages": SEO_PAGES, "max_files": MAX_FILES_PER_REQUEST, "payments_enabled": PAYMENTS_ENABLED, "yandexgpt_available": bool(yandexgpt_client), "gigachat_available": _gigachat_available()})
    _apply_sid_cookie(resp, sid)
    return resp


@app.post("/start")
@limiter.limit("20/minute")
async def start(request: Request, response: Response, files: List[UploadFile] = File(...), target_lang: str = Form(...), output_format: str = Form("original"), bilingual: str = Form("0"), engine: str = Form("yandexgpt"), glossary_json: str = Form("{}"), tone: str = Form("neutral"), sid: Optional[str] = Cookie(None)):
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > MAX_CONTENT_LENGTH:
        raise HTTPException(413, detail={"message": f"Запрос больше {MAX_CONTENT_LENGTH // (1024*1024)} МБ", "action": "split_files"})
    sid = ensure_sid(response, sid)
    if engine not in ENGINES:
        raise HTTPException(400, detail={"message": "Неизвестный движок", "action": "reload"})
    if engine == "yandexgpt" and not yandexgpt_client:
        raise HTTPException(503, detail={"message": "YandexGPT не настроен", "action": "switch_engine"})
    if engine == "gigachat" and not cloudru_client:
        raise HTTPException(503, detail={"message": "GigaChat не настроен", "action": "switch_engine"})
    if engine == "hybrid" and not (yandexgpt_client and cloudru_client):
        raise HTTPException(503, detail={"message": "Гибрид недоступен", "action": "switch_engine"})
    requested = engine
    if engine in ("gigachat", "hybrid") and not _gigachat_available():
        log.warning("Engine %s requested, but GigaChat unavailable — using yandexgpt", engine)
        engine = "yandexgpt"
    if tone not in TONES:
        tone = "neutral"
    if not files:
        raise HTTPException(400, detail={"message": "Файлы не выбраны", "action": "upload"})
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
                k_s, v_s = _clean_term(k, 100), _clean_term(v, 200)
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
        raw = await f.read(MAX_FILE_SIZE + 1)
        if len(raw) > MAX_FILE_SIZE:
            mb = len(raw) / (1024 * 1024)
            raise HTTPException(413, detail={"message": f"{name}: {mb:.1f} МБ, лимит {MAX_FILE_SIZE // (1024*1024)} МБ", "action": "replace_file"})
        if not raw:
            raise HTTPException(400, detail={"message": f"{name}: пустой файл", "action": "replace_file"})
        total_size += len(raw)
        if total_size > MAX_TOTAL_SIZE:
            raise HTTPException(413, detail={"message": "Суммарно >20 МБ", "action": "split_files"})
        files_data.append((raw, name))

    rough_lines = sum(raw.count(b"\n") for raw, _ in files_data)
    if rough_lines > MAX_INPUT_LINES * 6 * len(files_data):
        raise HTTPException(400, detail={"message": "Слишком много строк. Разбейте файл.", "action": "split_files"})

    client_ip = _resolve_client_ip(request)
    client_bucket = _anon_bucket(request)
    trial_consumed = False
    if not await ais_unlimited(sid):
        trial_consumed = await atry_consume_trial(sid)
        if trial_consumed:
            trial_consumed = await asyncio.to_thread(_try_consume_ip_trial, client_ip, client_bucket)
            if not trial_consumed:
                await atry_refund_trial(sid)
        if not trial_consumed:
            if PAYMENTS_ENABLED:
                raise HTTPException(403, detail={"message": "Бесплатные попытки исчерпаны.", "note": "Файл сохранён.", "action": "pay", "payment_url": "/create-payment"})
            else:
                raise HTTPException(403, detail={"message": "Попытки исчерпаны. Платежи недоступны.", "action": "wait"})

    try:
        await _acquire_task_slot(sid)
    except HTTPException:
        if trial_consumed:
            await asyncio.to_thread(_refund_trial_both, sid, client_ip, client_bucket)
        raise

    task_id = uuid.uuid4().hex
    new_task = Task(sid=sid)
    new_task.status = "preparing"
    new_task.message = "Разбираем файл…"
    new_task.client_ip = client_ip
    new_task.trial_consumed = trial_consumed
    new_task.tone = tone
    if user_glossary:
        new_task.glossary = user_glossary
    new_task.engine_requested = requested
    if engine != requested:
        new_task.engine_substituted = True
    TASKS[task_id] = new_task
    spawn_task(task_id, translate_batch(task_id, files_data, target_lang, output_format, is_bilingual, engine))
    sid_left = await atrials_left(sid)
    ip_left = await aip_trials_left(request)
    trials_left = sid_left if sid_left is None else min(sid_left, ip_left)
    return {"task_id": task_id, "status": "preparing", "message": "Разбираем файл…", "files_count": len(files_data), "total_size_mb": round(total_size / (1024 * 1024), 1), "trials_left": trials_left}


@app.post("/start-video")
@limiter.limit("5/minute")
async def start_video(request: Request, response: Response, file: UploadFile = File(...), target_lang: str = Form(...), output_format: str = Form("original"), bilingual: str = Form("0"), engine: str = Form("yandexgpt"), tone: str = Form("neutral"), sid: Optional[str] = Cookie(None)):
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > MAX_VIDEO_SIZE + 5 * 1024 * 1024:
        raise HTTPException(413, detail={"message": "Видео слишком большое", "action": "replace_file"})
    sid = ensure_sid(response, sid)
    if engine not in ENGINES:
        raise HTTPException(400, detail={"message": "Неизвестный движок", "action": "reload"})
    if engine == "yandexgpt" and not yandexgpt_client:
        raise HTTPException(503, detail={"message": "YandexGPT не настроен", "action": "switch_engine"})
    if engine == "gigachat" and not cloudru_client:
        raise HTTPException(503, detail={"message": "GigaChat не настроен", "action": "switch_engine"})
    if engine == "hybrid" and not (yandexgpt_client and cloudru_client):
        raise HTTPException(503, detail={"message": "Гибрид недоступен", "action": "switch_engine"})
    requested = engine
    if engine in ("gigachat", "hybrid") and not _gigachat_available():
        log.warning("Video engine %s requested, but GigaChat unavailable — using yandexgpt", engine)
        engine = "yandexgpt"
    if tone not in TONES:
        tone = "neutral"
    name = sanitize_filename(file.filename or "")
    ext = "." + name.rsplit(".", 1)[-1].lower()
    if ext not in VIDEO_AUDIO_EXTS:
        raise HTTPException(400, detail={"message": f"{name}: нужен видео/аудио", "action": "replace_file"})
    raw = await file.read(MAX_VIDEO_SIZE + 1)
    if not raw:
        raise HTTPException(400, detail={"message": "Пустой файл", "action": "replace_file"})
    if len(raw) > MAX_VIDEO_SIZE:
        raise HTTPException(413, detail={"message": f"{name}: больше {MAX_VIDEO_SIZE // (1024*1024)} МБ", "action": "replace_file"})

    client_ip = _resolve_client_ip(request)
    client_bucket = _anon_bucket(request)
    trial_consumed = False
    if not await ais_unlimited(sid):
        trial_consumed = await atry_consume_trial(sid)
        if trial_consumed:
            trial_consumed = await asyncio.to_thread(_try_consume_ip_trial, client_ip, client_bucket)
            if not trial_consumed:
                await atry_refund_trial(sid)
        if not trial_consumed:
            if PAYMENTS_ENABLED:
                raise HTTPException(403, detail={"message": "Попытки исчерпаны.", "note": "Файл сохранён.", "action": "pay", "payment_url": "/create-payment"})
            else:
                raise HTTPException(403, detail={"message": "Попытки исчерпаны.", "action": "wait"})

    try:
        from media_processing import video_to_srt
        async with _video_sem:
            srt_bytes, info = await video_to_srt(raw, name, target_lang)
    except Exception as e:
        if trial_consumed:
            await asyncio.to_thread(_refund_trial_both, sid, client_ip, client_bucket)
        raise HTTPException(400, detail={"message": f"Распознавание: {e}", "action": "replace_file"})

    try:
        await _acquire_task_slot(sid)
    except HTTPException:
        if trial_consumed:
            await asyncio.to_thread(_refund_trial_both, sid, client_ip, client_bucket)
        raise

    task_id = uuid.uuid4().hex
    base = name.rsplit(".", 1)[0]
    files_data = [(srt_bytes, f"{base}.srt")]
    new_task = Task(sid=sid)
    new_task.status = "preparing"
    new_task.message = "Разбираем файл…"
    new_task.client_ip = client_ip
    new_task.trial_consumed = trial_consumed
    new_task.tone = tone
    new_task.engine_requested = requested
    if engine != requested:
        new_task.engine_substituted = True
    TASKS[task_id] = new_task
    spawn_task(task_id, translate_batch(task_id, files_data, target_lang, output_format, bilingual in ("1", "true", "on"), engine))
    sid_left = await atrials_left(sid)
    ip_left = await aip_trials_left(request)
    trials_left = sid_left if sid_left is None else min(sid_left, ip_left)
    return {"task_id": task_id, "source": "whisper", "info": info, "status": "preparing", "message": "Распознано…", "trials_left": trials_left}


async def _url_guard(url: str) -> Tuple[str, str]:
    """Проверяет пользовательскую ссылку: схема, хост, порт и защита от SSRF."""
    u = (url or "").strip()
    if not u:
        raise HTTPException(400, "Пустая ссылка")
    if len(u) > 2000:
        raise HTTPException(400, "Ссылка слишком длинная")
    try:
        parts = urlsplit(u)
    except Exception:
        raise HTTPException(400, "Некорректная ссылка")
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise HTTPException(400, "Поддерживаются только ссылки http:// и https://")
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise HTTPException(400, "В ссылке не указан хост")
    if host == "localhost" or host.endswith(".local") or host.endswith(".internal"):
        raise HTTPException(400, "Ссылка на внутренний адрес запрещена")
    if "." not in host:
        raise HTTPException(400, "Некорректный хост в ссылке")
    try:
        port = parts.port
    except ValueError:
        raise HTTPException(400, "Некорректный порт в ссылке")
    if port is not None and port not in (80, 443, 8080):
        raise HTTPException(400, "Порт не поддерживается")
    try:
        addrinfos = await asyncio.to_thread(socket.getaddrinfo, host, None)
    except Exception:
        raise HTTPException(400, "Хост не найден")
    for _ai in addrinfos:
        try:
            ip_raw = str(_ai[4][0]).split("%")[0]
            ip_obj = ipaddress.ip_address(ip_raw)
        except ValueError:
            raise HTTPException(400, "Ссылка на внутренний адрес запрещена")
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved or ip_obj.is_multicast:
            raise HTTPException(400, "Ссылка на внутренний адрес запрещена")
    return scheme, host


async def _download_url_to_file(url: str, dest_path: str, max_bytes: int) -> Tuple[str, str]:
    """Скачивает видео/аудио по ссылке в файл dest_path с контролем типа и размера."""
    allowed_prefixes = ("video/", "audio/", "application/octet-stream", "binary/octet-stream")
    timeout = httpx.Timeout(120.0, connect=15.0)
    ctype = ""
    total = 0
    _deadline = time.time() + max(60, int(_clean_env("DOWNLOAD_MAX_SEC", "900") or 900))
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            redirects = 0
            while True:
                await _url_guard(url)
                req = client.build_request("GET", url)
                resp = await client.send(req, stream=True, follow_redirects=False)
                if resp.status_code in (301, 302, 303, 307, 308):
                    redirects += 1
                    await resp.aclose()
                    if redirects > 4:
                        raise HTTPException(400, detail={"message": "Слишком много редиректов", "action": "replace_link"})
                    loc = str(resp.headers.get("location") or "")
                    if not loc:
                        raise HTTPException(502, detail={"message": "Редирект без Location"})
                    url = str(httpx.URL(url).join(loc))
                    continue
                if resp.status_code >= 400:
                    await resp.aclose()
                    raise HTTPException(502, f"Не удалось скачать: HTTP {resp.status_code}")
                ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                if not ctype.startswith(allowed_prefixes):
                    await resp.aclose()
                    raise HTTPException(400, f"Ссылка не ведёт на видео или аудио ({ctype or 'unknown'})")
                clen = resp.headers.get("content-length")
                if clen and clen.isdigit() and int(clen) > max_bytes:
                    await resp.aclose()
                    raise HTTPException(413, f"Видео больше {max_bytes // (1024 * 1024)} МБ")
                with open(dest_path, "wb") as fh:
                    async for chunk in resp.aiter_bytes():
                        if not chunk:
                            continue
                        if time.time() > _deadline:
                            await resp.aclose()
                            raise HTTPException(504, detail={"message": "Скачивание заняло слишком много времени", "action": "replace_link"})
                        total += len(chunk)
                        if total > max_bytes:
                            await resp.aclose()
                            raise HTTPException(413, f"Видео больше {max_bytes // (1024 * 1024)} МБ")
                        fh.write(chunk)
                await resp.aclose()
                break
    except HTTPException:
        with contextlib.suppress(OSError):
            os.unlink(dest_path)
        raise
    except (httpx.HTTPError, OSError) as e:
        with contextlib.suppress(OSError):
            os.unlink(dest_path)
        raise HTTPException(502, f"Не удалось скачать: {e}")
    return ctype, total


def _guess_ext(url: str, content_type: str) -> str:
    """Расширение файла: сначала из пути URL, затем из content-type, иначе .mp4."""
    try:
        path = urlsplit(url).path or ""
    except Exception:
        path = ""
    ext = os.path.splitext(path)[1].lower()
    if ext in VIDEO_AUDIO_EXTS:
        return ext
    ct = (content_type or "").split(";")[0].strip().lower()
    mapping = {
        "video/mp4": ".mp4",
        "video/webm": ".webm",
        "audio/mpeg": ".mp3",
        "audio/mp4": ".m4a",
        "audio/wav": ".wav",
        "audio/ogg": ".ogg",
    }
    return mapping.get(ct, ".mp4")


async def _ytdlp_extract(url: str) -> Tuple[str, str]:
    """Достаёт прямой URL файла через yt-dlp (для YouTube/Rutube/VK)."""
    try:
        import yt_dlp
    except ModuleNotFoundError:
        raise HTTPException(400, "Ссылка не является прямым файлом. Для YouTube/Rutube нужен yt-dlp в образе (добавьте в requirements.txt)")

    def _extract():
        opts = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "format": "best[height<=720]/best",
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False)

    try:
        info = await asyncio.to_thread(_extract)
    except Exception as e:
        raise HTTPException(400, f"Не удалось получить ссылку: {e}")
    if not isinstance(info, dict):
        raise HTTPException(400, "Не удалось получить ссылку: пустой ответ")
    entries = info.get("entries")
    if entries and not info.get("url"):
        info = next((x for x in entries if isinstance(x, dict)), None) or {}
    direct = info.get("url") or ""
    ext = "." + str(info.get("ext") or "mp4").strip().lower().lstrip(".")
    if not direct:
        cands = [f for f in (info.get("formats") or []) if isinstance(f, dict) and f.get("url")]
        if cands:
            av = [f for f in cands if f.get("vcodec") not in (None, "none") and f.get("acodec") not in (None, "none")]
            pick = (av or cands)[-1]
            direct = pick.get("url") or ""
            ext = "." + str(pick.get("ext") or info.get("ext") or "mp4").strip().lower().lstrip(".")
    if not direct:
        raise HTTPException(400, "Не удалось получить ссылку: прямой URL не найден")
    return direct, ext


@app.post("/start-video-url")
@limiter.limit("3/minute")
async def start_video_url(request: Request, response: Response, url: str = Form(...), target_lang: str = Form(...), output_format: str = Form("original"), bilingual: str = Form("0"), engine: str = Form("yandexgpt"), tone: str = Form("neutral"), sid: Optional[str] = Cookie(None)):
    sid = ensure_sid(response, sid)
    if engine not in ENGINES:
        raise HTTPException(400, detail={"message": "Неизвестный движок", "action": "reload"})
    if engine == "yandexgpt" and not yandexgpt_client:
        raise HTTPException(503, detail={"message": "YandexGPT не настроен", "action": "switch_engine"})
    if engine == "gigachat" and not cloudru_client:
        raise HTTPException(503, detail={"message": "GigaChat не настроен", "action": "switch_engine"})
    if engine == "hybrid" and not (yandexgpt_client and cloudru_client):
        raise HTTPException(503, detail={"message": "Гибрид недоступен", "action": "switch_engine"})
    requested = engine
    if engine in ("gigachat", "hybrid") and not _gigachat_available():
        log.warning("Video URL engine %s requested, but GigaChat unavailable — using yandexgpt", engine)
        engine = "yandexgpt"
    if target_lang not in LANGUAGES:
        raise HTTPException(400, detail={"message": "Неизвестный язык", "action": "reload"})
    if output_format not in ("original", "txt"):
        raise HTTPException(400, detail={"message": "Неизвестный формат вывода", "action": "reload"})
    if tone not in TONES:
        tone = "neutral"

    scheme, host = await _url_guard(url)
    url = url.strip()
    log.info("start_video_url: %s://%s", scheme, host)
    ext = ".mp4"
    yt_hosts = ("youtube.com", "youtu.be", "m.youtube.com", "rutube.ru", "vk.com", "vkvideo.ru")
    if importlib.util.find_spec("yt_dlp") is not None and host in yt_hosts:
        direct, yt_ext = await _ytdlp_extract(url)
        url = direct
        ext = yt_ext if yt_ext in VIDEO_AUDIO_EXTS else ".mp4"
    else:
        ext = _guess_ext(url, "")

    active_video = sum(1 for v in TASKS.values() if v.status not in ("done", "error") and v.ext in VIDEO_AUDIO_EXTS)
    if active_video >= MAX_CONCURRENT_VIDEO_TASKS:
        raise HTTPException(429, detail={"message": "Видео сейчас обрабатывается, попробуйте через пару минут", "action": "retry_later"})

    client_ip = _resolve_client_ip(request)
    client_bucket = _anon_bucket(request)
    trial_consumed = False
    if not await ais_unlimited(sid):
        trial_consumed = await atry_consume_trial(sid)
        if trial_consumed:
            trial_consumed = await asyncio.to_thread(_try_consume_ip_trial, client_ip, client_bucket)
            if not trial_consumed:
                await atry_refund_trial(sid)
        if not trial_consumed:
            if PAYMENTS_ENABLED:
                raise HTTPException(403, detail={"message": "Попытки исчерпаны.", "note": "Ссылка сохранена.", "action": "pay", "payment_url": "/create-payment"})
            else:
                raise HTTPException(403, detail={"message": "Попытки исчерпаны.", "action": "wait"})

    fd, tmp_in = tempfile.mkstemp(prefix="vin_", suffix=ext)
    os.close(fd)
    try:
        ctype, downloaded_bytes = await _download_url_to_file(url, tmp_in, MAX_VIDEO_SIZE)
        if not downloaded_bytes:
            raise HTTPException(400, detail={"message": "Пустой файл", "action": "replace_file"})
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_in)
        if trial_consumed:
            await asyncio.to_thread(_refund_trial_both, sid, client_ip, client_bucket)
        raise
    if os.path.splitext(urlsplit(url).path or "")[1].lower() not in VIDEO_AUDIO_EXTS:
        ext = _guess_ext(url, ctype)
    log.info("start_video_url: downloaded %s bytes (%s, ext=%s)", downloaded_bytes, ctype, ext)

    def _read_tmp():
        with open(tmp_in, "rb") as fh:
            return fh.read()

    try:
        raw = await asyncio.to_thread(_read_tmp)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp_in)
    if not raw:
        if trial_consumed:
            await asyncio.to_thread(_refund_trial_both, sid, client_ip, client_bucket)
        raise HTTPException(400, detail={"message": "Пустой файл", "action": "replace_file"})

    name = sanitize_filename(os.path.basename(urlsplit(url).path or "") or "video")
    if os.path.splitext(name)[1].lower() not in VIDEO_AUDIO_EXTS:
        name = name + ext

    try:
        from media_processing import video_to_srt
        async with _video_sem:
            srt_bytes, info = await video_to_srt(raw, name, target_lang)
    except Exception as e:
        if trial_consumed:
            await asyncio.to_thread(_refund_trial_both, sid, client_ip, client_bucket)
        raise HTTPException(400, detail={"message": f"Распознавание: {e}", "action": "replace_file"})

    try:
        await _acquire_task_slot(sid)
    except HTTPException:
        if trial_consumed:
            await asyncio.to_thread(_refund_trial_both, sid, client_ip, client_bucket)
        raise

    task_id = uuid.uuid4().hex
    base = name.rsplit(".", 1)[0]
    files_data = [(srt_bytes, f"{base}.srt")]
    new_task = Task(sid=sid)
    new_task.status = "preparing"
    new_task.message = "Разбираем файл…"
    new_task.client_ip = client_ip
    new_task.trial_consumed = trial_consumed
    new_task.tone = tone
    new_task.engine_requested = requested
    if engine != requested:
        new_task.engine_substituted = True
    TASKS[task_id] = new_task
    spawn_task(task_id, translate_batch(task_id, files_data, target_lang, output_format, bilingual in ("1", "true", "on"), engine))
    sid_left = await atrials_left(sid)
    ip_left = await aip_trials_left(request)
    trials_left = sid_left if sid_left is None else min(sid_left, ip_left)
    return {"task_id": task_id, "source": "url", "info": info, "status": "preparing", "message": "Распознано…", "trials_left": trials_left}


@app.get("/progress/{task_id}")
async def progress(task_id: str, request: Request, sid: Optional[str] = Cookie(None)):
    task = _check_task(task_id, sid)

    async def stream():
        yield "retry: 2000\n\n"
        last_sent = None
        last_ping = time.time()
        last_user_check = 0.0
        trials_cached = None
        while True:
            if await request.is_disconnected():
                break
            now = time.time()
            if now - last_ping >= 10.0:
                yield ": ping\n\n"
                last_ping = now
            if now - last_user_check >= 2.0:
                _sid_left = await atrials_left(sid)
                _ip_left = await aip_trials_left(request)
                trials_cached = _sid_left if _sid_left is None else min(_sid_left, _ip_left)
                last_user_check = now
            cur = (task.progress, task.total, task.status, task.message, task.error, trials_cached, task.stage, task.batches_done, task.batches_total, task.files_done)
            if cur != last_sent:
                last_sent = cur
                payload = {
                    "type": "update",
                    "status": task.status,
                    "stage": task.stage,
                    "progress": task.progress,
                    "total": task.total,
                    "message": task.message,
                    "error": task.error,
                    "eta": task.get_eta_smart(),
                    "eta_seconds": task.get_eta_seconds(),
                    "elapsed": task.elapsed_seconds(),
                    "current_file": _current_file_name(task),
                    "files_total": task.files_total or len(task.file_ranges),
                    "files_done": task.files_done,
                    "batches_total": task.batches_total,
                    "batches_done": task.batches_done,
                    "engine": task.engine,
                    "trials_left": trials_cached,
                    "rows_done": task.structured_total or len(task.structured),
                }
                yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
            if task.status in ("done", "error"):
                break
            await asyncio.sleep(0.4)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/preview/{task_id}")
@limiter.limit("60/minute")
async def preview(task_id: str, request: Request, sid: Optional[str] = Cookie(None)):
    task = _check_task(task_id, sid)
    if task.status not in ("translating", "done"):
        raise HTTPException(400, "Не готово")
    packet_report = []
    if task.file_ranges and len(task.file_ranges) > 1:
        for n, s, e in task.file_ranges:
            packet_report.append({"name": n, "lines": e - s, "issues": sum(1 for r in task.structured if s <= r["index"] < e and not r.get("already_target") and (r.get("too_long") or r.get("untranslated") or r.get("fallback") or r.get("duplicate")))})
    return {"task_id": task_id, "ext": task.ext, "bilingual": task.bilingual, "engine": task.engine, "filename": task.filename, "has_original": bool(task.original_path or task.original_bytes), "editable": task.parsed_raw is not None and task.status == "done", "status": task.status, "rows": task.structured[:PREVIEW_MAX_ROWS], "rows_shown": min(len(task.structured), PREVIEW_MAX_ROWS), "rows_truncated": len(task.structured) > PREVIEW_MAX_ROWS, "rows_total": task.structured_total or len(task.structured), "stats": {"engine": task.engine, "engine_requested": task.engine_requested or task.engine, "engine_substituted": bool(task.engine_substituted), "total": len(task.structured), "warnings": sum(len(r.get("warnings") or []) for r in task.structured if not r.get("already_target")), "tags_before": task.tags_before, "tags_after": task.tags_after, "styles_preserved": task.styles_preserved, "lrc_precision": task.ext == LRC_EXT, "bilingual": task.bilingual, "cps": task.cps_stats, "glossary": task.glossary, "encoding": task.encoding_info, "packet_report": packet_report, "quality": compute_quality(task.structured, task)}}


@app.get("/qc-report/{task_id}")
@limiter.limit("20/minute")
async def qc_report(task_id: str, request: Request, fmt: str = "txt", sid: Optional[str] = Cookie(None)):
    task = _check_task(task_id, sid)
    if task.status != "done":
        raise HTTPException(400, "Не готово")
    if fmt == "html":
        return HTMLResponse(await asyncio.to_thread(build_qc_html, task))
    report = await asyncio.to_thread(build_qc_report, task)
    base = task.filename.rsplit(".", 1)[0]
    _rep = "\ufeff" + report
    return StreamingResponse(io.BytesIO(_rep.encode("utf-8")), media_type="text/plain; charset=utf-8", headers={"Content-Disposition": _cd_header(f"QC_{base}.txt")})


def _read_file_bytes(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def _read_output(task: Task) -> bytes:
    if not task.output_path or not os.path.exists(task.output_path):
        raise HTTPException(404, "Результат не найден")
    with open(task.output_path, "rb") as f:
        return f.read()


@app.get("/download/{task_id}")
@limiter.limit("30/minute")
async def download(task_id: str, request: Request, sid: Optional[str] = Cookie(None)):
    task = _check_task(task_id, sid)
    if task.status != "done":
        raise HTTPException(400, "Не готово")
    out_bytes = await asyncio.to_thread(_read_output, task)
    return StreamingResponse(io.BytesIO(out_bytes), media_type="application/octet-stream", headers={"Content-Disposition": _cd_header(task.filename)})


@app.get("/download-original/{task_id}")
@limiter.limit("30/minute")
async def download_original(task_id: str, request: Request, sid: Optional[str] = Cookie(None)):
    task = _check_task(task_id, sid)
    if task.original_path and os.path.exists(task.original_path):
        data = await asyncio.to_thread(_read_file_bytes, task.original_path)
    elif task.original_bytes:
        data = task.original_bytes
    else:
        raise HTTPException(404, "Оригинал недоступен")
    return StreamingResponse(io.BytesIO(data), media_type="application/octet-stream", headers={"Content-Disposition": _cd_header(task.original_filename)})


@app.post("/cancel/{task_id}")
@limiter.limit("30/minute")
async def cancel_task(task_id: str, request: Request, sid: Optional[str] = Cookie(None)):
    task = _check_task(task_id, sid)
    if task.status in ("done", "error"):
        raise HTTPException(400, "Задача уже завершена")
    await _stop_task(task_id, "Отменено пользователем")
    return {"status": "cancelled"}


@app.post("/download-with-edits/{task_id}")
@limiter.limit("30/minute")
async def download_with_edits(task_id: str, request: Request, sid: Optional[str] = Cookie(None)):
    task = _check_task(task_id, sid)
    if task.status != "done":
        raise HTTPException(400, "Не готово")
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > MAX_EDITS_SIZE:
        raise HTTPException(413, "Правки слишком большие")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    raw_edits = body.get("edits", {})
    if not isinstance(raw_edits, dict):
        raise HTTPException(400, "edits должен быть объектом")
    edits = {str(k): str(v)[:2000] for k, v in raw_edits.items()}
    if task.parsed_raw is None:
        if edits:
            raise HTTPException(400, detail={"message": "Правки для архива из нескольких файлов не поддерживаются. Скачайте «как есть» или переведите файлы по одному.", "action": "download_asis"})
        out_bytes = await asyncio.to_thread(_read_output, task)
        return StreamingResponse(io.BytesIO(out_bytes), media_type="application/octet-stream", headers={"Content-Disposition": _cd_header(task.filename)})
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
            new_lines.append({"times": times, "precisions": item.get("precisions", [2] * len(item["times"])), "text": new_text, "original": rows[i]["original"]})
        if task.output_format == "txt":
            out = "\n".join((f"{it['original']}\n{it['text']}" if bilingual else it["text"]) for it in new_lines if it["text"].strip())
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
            out = "\n".join((f"{rows[i]['original']}\n{edits.get(str(i), rows[i]['translated'])}" if bilingual else edits.get(str(i), rows[i]["translated"])) for i in range(len(rows)))
        else:
            out = out_subs.to_string(format_=PYSUBS2_FORMATS[ext])

    base = task.filename.rsplit(".", 1)[0]
    ext_out = ".txt" if task.output_format == "txt" else ext
    suffix = f"_shift{time_shift_ms:+d}ms" if time_shift_ms else ""
    filename = f"{base}_edited{suffix}{ext_out}" if not task.filename.endswith(".zip") else task.filename
    return StreamingResponse(io.BytesIO(out.encode("utf-8")), media_type="application/octet-stream", headers={"Content-Disposition": _cd_header(filename)})


# === ЮKassa: создание платежа напрямую через API (обходит локальную валидацию SDK) ===
YOOKASSA_API = _clean_env("YOOKASSA_API", "https://api.yookassa.ru/v3").rstrip("/")
RECEIPT_ENABLED = _clean_env("RECEIPT_ENABLED", "1") == "1"
VAT_CODE = int(_clean_env("VAT_CODE", "1"))          # 1=без НДС, 2=0%, 3=10%, 4=20%
PAYMENT_SUBJECT = _clean_env("PAYMENT_SUBJECT", "service")
PAYMENT_MODE = _clean_env("PAYMENT_MODE", "full_payment")
PAYMENT_CONFIRMATION_TYPE = _clean_env("PAYMENT_CONFIRMATION_TYPE", "redirect").strip().lower()
PAYMENT_DESCRIPTION = f"Подписка «Безлимит» на {UNLIMITED_DAYS} дней"


def _build_receipt(email: str) -> dict:
    return {
        "customer": {"email": email},
        "items": [{
            "description": PAYMENT_DESCRIPTION,
            "quantity": "1.00",
            "amount": {"value": PRICE_RUB, "currency": "RUB"},
            "vat_code": VAT_CODE,
            "payment_subject": PAYMENT_SUBJECT,
            "payment_mode": PAYMENT_MODE,
        }],
    }


YOOKASSA_TIMEOUT = float(_clean_env("YOOKASSA_TIMEOUT", "20"))
YOOKASSA_ATTEMPTS = max(1, int(_clean_env("YOOKASSA_ATTEMPTS", "3")))
YOOKASSA_FORCE_IPV4 = _clean_env("YOOKASSA_FORCE_IPV4", "1") == "1"


def _yk_client() -> httpx.AsyncClient:
    """Клиент ЮKassa. По умолчанию форсируем IPv4 — в контейнерах часто нет IPv6-маршрута,
    и тогда connect к api.yookassa.ru висит до таймаута."""
    timeout = httpx.Timeout(YOOKASSA_TIMEOUT, connect=min(10.0, YOOKASSA_TIMEOUT))
    if YOOKASSA_FORCE_IPV4:
        try:
            return httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(retries=1, local_address="0.0.0.0"),
                timeout=timeout,
                follow_redirects=False,
            )
        except TypeError:
            log.warning("httpx: local_address не поддержан этой версией — IPv4 не форсируем")
    return httpx.AsyncClient(timeout=timeout, follow_redirects=False)


def _set_user_email(session_id: str, email: str) -> dict:
    """Привязывает email к сессии. Не падает при дублях: email — метаданные, не ключ."""
    today = datetime.now().date().isoformat()
    info = {"email_set": False, "other_active_until": None, "sessions_with_email": 0}
    with get_db() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (session_id, files_today, day, free_trials_used) VALUES (?, 0, ?, 0)",
            (session_id, today),
        )
        conn.execute("UPDATE users SET email = ? WHERE session_id = ?", (email, session_id))
        info["email_set"] = True
        rows = conn.execute(
            "SELECT unlimited_until FROM users WHERE email = ? AND session_id != ?",
            (email, session_id),
        ).fetchall()
        info["sessions_with_email"] = len(rows)
        now = datetime.now()
        for r in rows:
            v = r["unlimited_until"]
            if not v:
                continue
            try:
                until = datetime.fromisoformat(v)
            except (ValueError, TypeError):
                continue
            if until > now:
                info["other_active_until"] = v
                break
    return info


async def _api_create_payment(email: str, sid: str) -> dict:
    payload = {
        "amount": {"value": PRICE_RUB, "currency": "RUB"},
        "confirmation": (
            {"type": "embedded"} if PAYMENT_CONFIRMATION_TYPE == "embedded"
            else {"type": "redirect", "return_url": f"{BASE_URL}/payment-success"}
        ),
        "capture": True,
        "description": PAYMENT_DESCRIPTION,
        "metadata": {"session_id": sid},
    }
    if RECEIPT_ENABLED and email:
        payload["receipt"] = _build_receipt(email)
    url = f"{YOOKASSA_API}/payments"
    idem = uuid.uuid4().hex
    last_err = None
    for attempt in range(1, YOOKASSA_ATTEMPTS + 1):
        try:
            async with _yk_client() as client:
                r = await client.post(
                    url,
                    json=payload,
                    auth=(SHOP_ID, SECRET_KEY),
                    headers={"Idempotence-Key": idem},
                )
        except (httpx.HTTPError, OSError) as e:
            last_err = e
            log.warning("YooKassa network attempt %d/%d: %r", attempt, YOOKASSA_ATTEMPTS, e)
            if attempt < YOOKASSA_ATTEMPTS:
                await asyncio.sleep(1.5 * attempt)
            continue
        if r.status_code >= 500:
            last_err = f"HTTP {r.status_code}"
            log.warning("YooKassa server %s attempt %d/%d", r.status_code, attempt, YOOKASSA_ATTEMPTS)
            if attempt < YOOKASSA_ATTEMPTS:
                await asyncio.sleep(1.5 * attempt)
            continue
        if r.status_code >= 400:
            try:
                body = r.json()
            except Exception:
                body = {"description": r.text[:300]}
            log.error("YooKassa API %s: %s", r.status_code, body)
            raise HTTPException(502, detail={
                "message": "Платёжная система отклонила запрос",
                "reason": body.get("description") or body.get("error_description") or r.text[:200],
                "code": body.get("code"),
                "parameter": body.get("parameter"),
                "http": r.status_code,
            })
        try:
            data = r.json()
        except Exception as e:
            log.error("YooKassa non-JSON response %s: %s", r.status_code, r.text[:300])
            raise HTTPException(502, detail={"message": "ЮKassa вернула некорректный ответ", "reason": str(e)[:200]})
        if not isinstance(data, dict) or not data.get("id"):
            raise HTTPException(502, detail={"message": "ЮKassa вернула неполный ответ", "reason": r.text[:300]})
        log.info("YooKassa created %s status=%s", data.get("id"), data.get("status"))
        return data
    log.error("YooKassa unreachable after %d attempts: %r", YOOKASSA_ATTEMPTS, last_err)
    raise HTTPException(503, detail={
        "message": "Нет связи с ЮKassa — попробуйте через минуту",
        "reason": str(last_err)[:200],
        "action": "retry",
    })


def _secrets_eq(a, b) -> bool:
    try:
        return bool(b) and compare_digest((a or "").encode("utf-8"), (b or "").encode("utf-8"))
    except Exception:
        return False


def _require_diag(request: Request, token: Optional[str] = None) -> None:
    """Единая защита для всех /diag/* эндпоинтов."""
    if not DIAG_ENABLED:
        raise HTTPException(404)
    token = request.headers.get("x-diag-token") or token or request.query_params.get("token")
    if not DIAG_TOKEN:
        raise HTTPException(503, detail="DIAG_TOKEN is not set in env")
    if not token or not _secrets_eq(token, DIAG_TOKEN):
        raise HTTPException(403, detail="bad token")


def _mounts_info() -> dict:
    """Диагностика томов/путей: монтирования + доступность /data + путь к БД."""
    info = {}
    wanted = {"/data", "/app", "/", "/mnt", "/storage", "/tmp"}
    try:
        mounts = []
        with open("/proc/mounts", encoding="utf-8", errors="replace") as _f:
            for _line in _f:
                _parts = _line.split()
                if len(_parts) < 3:
                    continue
                _device, _path, _fstype = _parts[0], _parts[1], _parts[2]
                if _path in wanted:
                    mounts.append({"path": _path, "device": _device, "fstype": _fstype})
        info["mounts"] = mounts
    except Exception as e:
        info["mounts"] = []
        info["error"] = str(e)
    info["data_exists"] = os.path.isdir("/data")
    info["data_ismount"] = os.path.ismount("/data")
    try:
        with open("/data/.probe", "w", encoding="utf-8") as _pf:
            _pf.write("probe")
        os.unlink("/data/.probe")
        info["data_writable"] = True
    except Exception as e:
        info["data_writable"] = False
        info["data_error"] = str(e)
    info["db_path"] = os.getenv("DATABASE_PATH", "app.db")
    info["db_path_absolute"] = os.path.isabs(info["db_path"])
    return info


def _count_app_lines() -> int:
    try:
        with open(__file__, encoding="utf-8") as _f:
            return sum(1 for _ in _f)
    except Exception:
        return _APP_LINES


@app.get("/diag/version", include_in_schema=False)
async def diag_version():
    """Публичная проверка деплоя: только номер сборки и число строк."""
    _lines = await asyncio.to_thread(_count_app_lines)
    return {
        "ok": True,
        "build": "diag-v7",
        "file_lines": _lines,
    }


@app.get("/diag/reset-trials", include_in_schema=False)
async def diag_reset_trials(request: Request, token: str = "", email: str = "", sid: str = "", reset_ip: int = 0):
    _require_diag(request, token)
    today = datetime.now().date().isoformat()

    def _apply():
        users_reset = 0
        ip_reset = 0
        with get_db() as conn:
            if email:
                cur = conn.execute("UPDATE users SET free_trials_used = 0 WHERE email = ?", (email.strip().lower(),))
                users_reset = cur.rowcount
            elif sid:
                cur = conn.execute("UPDATE users SET free_trials_used = 0 WHERE session_id = ?", (sid,))
                users_reset = cur.rowcount
            else:
                raise HTTPException(400, "нужен email или sid")
            if reset_ip:
                cur = conn.execute("DELETE FROM ip_trials")
                ip_reset = cur.rowcount
        return users_reset, ip_reset

    users_reset, ip_reset = await asyncio.to_thread(_apply)
    return {"ok": True, "users_reset": users_reset, "ip_reset": ip_reset, "day": today}


@app.get("/diag/db")
async def diag_db(request: Request, token: str = ""):
    _require_diag(request, token)

    def _collect() -> dict:
        info = {"cwd": os.getcwd()}
        try:
            with get_db() as conn:
                row = conn.execute("PRAGMA database_list").fetchone()
                path = row[2] if row else ""
                info["db_path"] = path
                info["db_size"] = os.path.getsize(path) if path and os.path.exists(path) else 0
                info["users"] = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                info["payments"] = conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0]
                try:
                    info["last_payment"] = dict(conn.execute("SELECT payment_id, status, amount, created_at FROM payments ORDER BY created_at DESC LIMIT 1").fetchone() or {})
                except Exception:
                    info["last_payment"] = None
        except Exception as e:
            info["error"] = str(e)
        return info

    info = await asyncio.to_thread(_collect)
    p = info.get("db_path") or ""
    info["looks_ephemeral"] = bool(p) and (p.startswith("/app") or p.startswith("/tmp"))
    info["hint"] = "db_path внутри /app или /tmp — данные могут стираться при пересборке. Перенесите на постоянный том через DATABASE_PATH." if info["looks_ephemeral"] else "ok"
    info["mounts_info"] = await asyncio.to_thread(_mounts_info)
    return info


@app.get("/diag/models")
async def diag_models(request: Request):
    """Список моделей, доступных ключу Cloud.ru. Помогает подобрать GIGACHAT_MODEL."""
    _require_diag(request)
    out = {"base_url": CLOUDRU_BASE_URL, "client": bool(cloudru_client), "current": GIGACHAT_MODEL}
    if not CLOUDRU_API_KEY:
        out["error"] = "CLOUDRU_API_KEY не задан"
        return out
    t0 = time.time()
    try:
        async with httpx.AsyncClient(timeout=20.0) as cl:
            r = await cl.get(f"{CLOUDRU_BASE_URL}/models", headers={"Authorization": f"Bearer {CLOUDRU_API_KEY}"})
        out["http_status"] = r.status_code
        out["elapsed_ms"] = int((time.time() - t0) * 1000)
        try:
            data = r.json()
        except Exception:
            out["body"] = r.text[:500]
            return out
        items = data.get("data") if isinstance(data, dict) else None
        if isinstance(items, list):
            out["models"] = [((i or {}).get("id") or (i or {}).get("name")) for i in items][:60]
        else:
            out["body"] = str(data)[:800]
    except Exception as e:
        out["error_type"] = type(e).__name__
        out["error"] = str(e)[:500]
    return out


@app.get("/diag/gigachat")
async def diag_gigachat(request: Request, model: Optional[str] = None):
    _require_diag(request)
    use_model = (model or GIGACHAT_MODEL).strip() or GIGACHAT_MODEL
    out = {"model": use_model, "default_model": GIGACHAT_MODEL, "sort": GIGACHAT_SORT, "client": bool(cloudru_client),
           "timeout": GIGACHAT_TIMEOUT, "probe_timeout": GIGACHAT_PROBE_TIMEOUT,
           "available": _gigachat_available(), "ok_flag": _gigachat_available(),
           "block_until": _gigachat_block_until, "breaker_open": _breaker_gigachat.is_open()}
    if not cloudru_client:
        out["error"] = "CLOUDRU_API_KEY не задан"
        return out
    t0 = time.time()
    try:
        resp = await asyncio.wait_for(
            cloudru_client.chat.completions.create(
                model=use_model,
                messages=[{"role": "user", "content": "Ответь одним словом: ок"}],
                max_tokens=64, temperature=0,
                extra_body=_giga_extra_body(),
            ),
            timeout=float(GIGACHAT_PROBE_TIMEOUT),
        )
        out["status"] = "ok"
        out["elapsed_ms"] = int((time.time() - t0) * 1000)
        out["reply"] = (resp.choices[0].message.content or "")[:200]
    except Exception as e:
        out["status"] = "error"
        out["elapsed_ms"] = int((time.time() - t0) * 1000)
        out["error_type"] = type(e).__name__
        out["error"] = str(e)[:500]
        out["http_status"] = getattr(e, "status_code", None)
        body = getattr(e, "body", None) or getattr(e, "response", None)
        try:
            out["body"] = str(body)[:800] if body is not None else None
        except Exception:
            out["body"] = None
    return out


@app.get("/diag/sber")
async def diag_sber(request: Request) -> Any:
    _require_diag(request)
    result: Dict[str, Any] = {"provider": GIGACHAT_PROVIDER, "model": SBER_MODEL, "api_base": SBER_API_BASE}
    try:
        token = await _sber_get_token() if inspect.iscoroutinefunction(_sber_get_token) else _sber_get_token()
        result["oauth"] = {"ok": True, "token_len": len(token)}
    except Exception as e:
        result["oauth"] = {"ok": False, "error": str(e)}
        result["models"] = {"error": "oauth failed"}
        result["chat"] = {"error": "oauth failed"}
        return result
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=30.0, verify=await _sber_verify_async()) as _cl:
            _rm = await _cl.get(f"{SBER_API_BASE}/models", headers=headers)
            _rm_status = _rm.status_code
            _rm_text = _rm.text
            try:
                _rm_json = _rm.json()
            except Exception:
                _rm_json = None
        models_obj: Dict[str, Any] = {"status": _rm_status, "body_head": _rm_text[:1000]}
        try:
            parsed = _rm_json
            items = None
            if isinstance(parsed, dict):
                for k in ("data", "models", "items", "result"):
                    v = parsed.get(k)
                    if isinstance(v, list):
                        items = v
                        break
            elif isinstance(parsed, list):
                items = parsed
            model_ids = []
            if isinstance(items, list):
                for it in items:
                    if isinstance(it, str):
                        model_ids.append(it)
                    elif isinstance(it, dict):
                        for k in ("id", "name", "model", "title"):
                            v = it.get(k)
                            if isinstance(v, str):
                                model_ids.append(v)
                                break
            if model_ids:
                uniq = []
                seen = set()
                for m in model_ids:
                    if m not in seen:
                        seen.add(m); uniq.append(m)
                models_obj["models"] = uniq
                if SBER_MODEL not in uniq:
                    models_obj["model_in_list"] = False
                    models_obj["suggested"] = next((m for m in uniq if "gigachat" in m.lower()), uniq[0])
        except Exception:
            pass
        result["models"] = models_obj
    except Exception as e:
        result["models"] = {"error": str(e)}
    try:
        async with httpx.AsyncClient(timeout=30.0, verify=await _sber_verify_async()) as _cl:
            _rc = await _cl.post(f"{SBER_API_BASE}/chat/completions", headers=headers, json={"model": SBER_MODEL, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 64})
            _rc_status = _rc.status_code
            _rc_text = _rc.text
        result["chat"] = {"status": _rc_status, "body_head": _rc_text[:1000]}
    except Exception as e:
        result["chat"] = {"error": str(e)}
    return result


@app.get("/diag/yookassa", include_in_schema=False)
async def diag_yookassa(request: Request, token: str = ""):
    _require_diag(request, token)
    import socket as _socket
    host = "api.yookassa.ru"
    res = {
        "host": host,
        "base_url": BASE_URL,
        "force_ipv4": YOOKASSA_FORCE_IPV4,
        "timeout": YOOKASSA_TIMEOUT,
        "shop_id_set": bool(SHOP_ID),
        "secret_set": bool(SECRET_KEY),
        "proxy_env": {k: bool(os.getenv(k)) for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")},
    }
    try:
        infos = await asyncio.to_thread(_socket.getaddrinfo, host, 443, _socket.AF_UNSPEC, _socket.SOCK_STREAM)
        ips = sorted({i[4][0] for i in infos})
        res["dns"] = ips
    except Exception as e:
        res["dns_error"] = repr(e)[:200]
        return res

    async def _tcp(ip: str) -> dict:
        t0 = time.time()
        fam = _socket.AF_INET6 if ":" in ip else _socket.AF_INET
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(ip, 443, family=fam), timeout=8.0
            )
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            return {"ip": ip, "ok": True, "ms": int((time.time() - t0) * 1000)}
        except Exception as e:
            return {"ip": ip, "ok": False, "err": repr(e)[:120], "ms": int((time.time() - t0) * 1000)}

    res["tcp"] = await asyncio.gather(*[_tcp(ip) for ip in ips])
    try:
        t0 = time.time()
        async with _yk_client() as client:
            r = await client.get(f"{YOOKASSA_API}/me", auth=(SHOP_ID, SECRET_KEY))
        res["api"] = {
            "status": r.status_code,
            "ms": int((time.time() - t0) * 1000),
            "body": r.text[:300],
        }
    except Exception as e:
        res["api_error"] = repr(e)[:200]
        res["api_ms"] = int((time.time() - t0) * 1000)
    return res


@app.get("/diag/payments", include_in_schema=False)
async def diag_payments(request: Request, token: str = ""):
    _require_diag(request, token)

    def _rows():
        with get_db() as conn:
            cur = conn.execute(
                "SELECT payment_id, session_id, status, amount, created_at, updated_at FROM payments ORDER BY rowid DESC LIMIT 10"
            )
            return [dict(r) for r in cur.fetchall()]

    rows = await asyncio.to_thread(_rows)
    return {
        "count": len(rows),
        "pending_total": sum(1 for r in rows if (r.get("status") or "") == "pending"),
        "rows": rows,
        "server_time_utc": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
    }


@app.get("/diag/verify-payments", include_in_schema=False)
async def diag_verify_payments(request: Request, token: str = "", limit: int = 10, sid: str = ""):
    """Ручная перепроверка pending-платежей: сверяет статус в ЮKassa и, если платёж
    реально succeeded, активирует подписку (страховка от потерянного вебхука)."""
    _require_diag(request, token)
    if not PAYMENTS_ENABLED:
        raise HTTPException(503)
    rows_db = await asyncio.to_thread(_pending_payments_for_diag, limit, sid)
    checked = 0
    activated: List[str] = []
    out_rows: List[dict] = []
    for row in rows_db:
        pid = row.get("payment_id")
        sess_id = row.get("session_id") or ""
        item = {
            "payment_id": pid,
            "status_real": None,
            "status_db": row.get("status"),
            "session_id": sess_id,
            "amount": row.get("amount"),
            "created_at": row.get("created_at"),
            "activated": False,
        }
        checked += 1
        try:
            real = await _verify_payment(pid)
            status_real = getattr(real, "status", None) if real is not None else None
            item["status_real"] = status_real
            if real is not None and status_real == "succeeded":
                if not sess_id:
                    raise ValueError("payments row has no session_id")
                await asyncio.to_thread(_activate_for_payment, pid, sess_id)
                await asyncio.to_thread(_mark_payment_succeeded, pid)
                item["activated"] = True
                item["status_db"] = "succeeded"
                activated.append(pid)
        except Exception as e:
            item["error"] = repr(e)[:200]
            log.warning("diag verify-payments %s failed: %s", pid, e)
        out_rows.append(item)
    log.info("diag verify-payments: checked=%d activated=%d", checked, len(activated))
    return {"ok": True, "checked": checked, "activated": activated, "rows": out_rows}


@app.post("/create-payment")
@limiter.limit("5/minute")
async def create_payment(request: Request, response: Response, email: str = Form(""), sid: Optional[str] = Cookie(None)):
    if not PAYMENTS_ENABLED:
        raise HTTPException(503, "Платежи не настроены")
    email = (email or "").strip().lower()
    log.info("PAY email received: %r", _mask_email(email))
    if email and not _EMAIL_RE.match(email):
        raise HTTPException(400, detail={"message": "Проверьте email — он не похож на адрес", "action": "email_required"})
    sid = ensure_sid(response, sid)
    email_info = {"email_set": False, "other_active_until": None, "sessions_with_email": 0}
    if email:
        try:
            email_info = await asyncio.to_thread(_set_user_email, sid, email)
        except Exception as e:
            log.warning("PAY email write failed for %s: %s", _mask_email(email), e)
    if email_info.get("other_active_until"):
        log.warning("PAY email %r already has active subscription on another session until %s", _mask_email(email), email_info["other_active_until"])
    _invalidate_user(sid)
    if await ais_unlimited(sid):
        raise HTTPException(400, "Подписка уже есть")
    existing_pid = await asyncio.to_thread(_pending_payment_recent, sid)
    if existing_pid:
        stored_url = await asyncio.to_thread(_payment_url_stored, existing_pid)
        old = None
        old_status = None
        try:
            old = await _verify_payment(existing_pid)
            old_status = getattr(old, "status", None)
        except Exception as e:
            log.warning("reuse verify %s: %s", existing_pid, e)
        if not old_status:
            try:
                row = await asyncio.to_thread(_fetch_payment_row, existing_pid)
                old_status = row["status"] if row is not None else None
            except Exception:
                old_status = None
        old_url = stored_url or getattr(getattr(old, "confirmation", None), "confirmation_url", None) or ""
        old_token = getattr(getattr(old, "confirmation", None), "confirmation_token", None) or ""
        if old_url and old_status in (None, "pending"):
            log.info("Reusing pending payment %s for %s", existing_pid, sid)
            resp = {"confirmation_url": old_url, "payment_id": existing_pid, "reused": True, "confirmation_type": PAYMENT_CONFIRMATION_TYPE}
            if old_token:
                resp["confirmation_token"] = old_token
            if email_info.get("other_active_until"):
                resp["email_note"] = f"На этот email уже есть активная подписка до {email_info['other_active_until'][:10]}. Оплата создаст новую подписку для текущей сессии."
            return resp
    async with _payment_lock_obj:
        now = time.time()
        if _payment_locks.get(sid, 0) > now:
            raise HTTPException(429, "Подождите")
        _payment_locks[sid] = now + _PAYMENT_LOCK_TTL
        try:
            data = await _api_create_payment(email, sid)
            pid = data.get("id")
            if not pid:
                raise HTTPException(502, detail={"message": "ЮKassa не вернула id платежа"})
            conf = data.get("confirmation") or {}
            url = conf.get("confirmation_url") or ""
            token = conf.get("confirmation_token") or ""
            await asyncio.to_thread(_insert_payment_row, pid, sid, data.get("status", "pending"), url)
            if url:
                await asyncio.to_thread(_store_payment_url, pid, url)
            if not url and not token:
                raise HTTPException(502, detail={"message": "ЮKassa не вернула ссылку на оплату"})
            resp = {"confirmation_url": url, "payment_id": pid, "confirmation_type": PAYMENT_CONFIRMATION_TYPE}
            if token:
                resp["confirmation_token"] = token
            if email_info.get("other_active_until"):
                resp["email_note"] = f"На этот email уже есть активная подписка до {email_info['other_active_until'][:10]}. Оплата создаст новую подписку для текущей сессии."
            return resp
        except HTTPException:
            raise
        except Exception as e:
            log.exception("create_payment failed sid=%s: %r", sid, e)
            raise HTTPException(502, detail={"message": "Не удалось создать платёж", "reason": str(e)[:300]})
        finally:
            _payment_locks.pop(sid, None)


@app.post("/yookassa-webhook/{token}")
async def yookassa_webhook(token: str, request: Request):
    if not PAYMENTS_ENABLED:
        raise HTTPException(503)
    if not _check_yookassa_ip(request):
        raise HTTPException(403, "IP not allowed")
    if not YOOKASSA_WEBHOOK_SECRET or not _secrets_eq(token, YOOKASSA_WEBHOOK_SECRET):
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
    row = await asyncio.to_thread(_fetch_payment_row, pid)
    if not row:
        return {"status": "ignored"}
    try:
        real = await _verify_payment(pid, raise_on_error=True)
    except Exception as e:
        # Проверка платежа не удалась (сеть/таймаут/5xx ЮKassa). Отвечаем 503,
        # чтобы ЮKassa повторила уведомление, а не получила 200 и не потеряла активацию.
        log.warning("Webhook verify failed for %s: %s", pid, e)
        raise HTTPException(503, "Payment verification temporarily unavailable")
    if not real or real.status != "succeeded":
        return {"status": "not-succeeded"}
    real_amount = getattr(getattr(real, "amount", None), "value", None)
    real_currency = getattr(getattr(real, "amount", None), "currency", None)
    if real_amount is None:
        raise HTTPException(400, "No amount")
    try:
        if Decimal(str(real_amount)) != Decimal(PRICE_RUB):
            raise HTTPException(400, "Amount mismatch")
    except (InvalidOperation, ValueError):
        raise HTTPException(400, "Amount error")
    if real_currency != "RUB":
        raise HTTPException(400, "Currency mismatch")
    meta_sid = (real.metadata or {}).get("session_id") if hasattr(real, "metadata") else None
    if meta_sid and meta_sid != row["session_id"]:
        raise HTTPException(400, "Metadata mismatch")
    await asyncio.to_thread(_activate_for_payment, pid, row["session_id"])
    await asyncio.to_thread(_mark_payment_succeeded, pid)
    return {"status": "ok"}


@app.post("/recover-access")
async def recover_access(response: Response, email: str = Form(...)):
    if not ALLOW_EMAIL_RECOVERY:
        raise HTTPException(403, detail={"message": "Восстановление по email отключено. Напишите в поддержку.", "action": "contact_support"})
    email_clean = email.strip().lower()
    row = await asyncio.to_thread(_find_session_by_email, email_clean)
    if row:
        response.set_cookie("sid", row["session_id"], domain=_cookie_domain(), max_age=60 * 60 * 24 * 365, httponly=True, samesite="lax", secure=IS_HTTPS)
        _invalidate_user(row["session_id"])
        return {"status": "ok", "message": "Доступ восстановлен!"}
    raise HTTPException(404, "Подписка не найдена")


@app.get("/diag/last-link", include_in_schema=False)
async def diag_last_link(token: str = "", sid: str = "", request: Request = None):
    _require_diag(request, token)
    try:
        def _row():
            with get_db() as conn:
                if sid:
                    row = conn.execute(
                        "SELECT payment_id, session_id, status, created_at, amount FROM payments WHERE session_id = ? AND status = 'pending' ORDER BY created_at DESC LIMIT 1",
                        (sid,),
                    ).fetchone()
                else:
                    row = conn.execute(
                        "SELECT payment_id, session_id, status, created_at, amount FROM payments WHERE status = 'pending' ORDER BY created_at DESC LIMIT 1"
                    ).fetchone()
            return dict(row) if row else None

        row = await asyncio.to_thread(_row)
        if not row:
            return {"ok": False, "reason": "no_pending"}
        pid = row.get("payment_id")
        obj = await _verify_payment(pid)
        conf = getattr(obj, "confirmation", None)
        return {
            "ok": True,
            "payment_id": pid,
            "session_id": row.get("session_id"),
            "status": getattr(obj, "status", None),
            "confirmation_url": getattr(conf, "confirmation_url", None) or "",
            "confirmation_token": getattr(conf, "confirmation_token", None) or "",
            "created_at": row.get("created_at"),
        }
    except Exception as e:
        return {"ok": False, "reason": str(e)[:200]}


@app.get("/engines")
async def engines_state():
    """Публичное состояние движков (без секретов) — для живого статуса на сайте."""
    return {
        "gigachat": {
            "available": _gigachat_available(),
            "enabled": bool(cloudru_client),
            "model": GIGACHAT_MODEL,
            "reason": _gigachat_fatal_reason or _gigachat_last_error,
            "last_probe_ms": _gigachat_last_probe_ms,
            "retry_in_sec": max(0, int(_gigachat_block_until - time.time())),
            "recheck_sec": GIGACHAT_REPROBE_SEC,
        },
        "yandex": {"available": bool(yandexgpt_client) and not _breaker_yandex.is_open()},
        "now": time.time(),
    }


@app.get("/diag/engines")
async def diag_engines(request: Request):
    """Состояние движков перевода: брейкеры, backoff, батчи."""
    _require_diag(request)
    return {
        "yandex": {
            "breaker_open": _breaker_yandex.is_open(),
            "failures": _breaker_yandex.failures,
            "fatal_until": _yandex_fatal_until,
            "rate_until": _yandex_rate_until,
            "rate_wait_sec": round(max(0.0, _yandex_rate_until - time.time()), 1),
            "total_429": _yandex_429_total,
            "batch": YANDEX_BATCH_SIZE,
            "concurrency": YANDEX_CONCURRENCY,
        },
        "gigachat": {
            "ok": _gigachat_available(),
            "available": _gigachat_available(),
            "block_until": _gigachat_block_until,
            "block_wait_sec": round(max(0.0, _gigachat_block_until - time.time()), 1),
            "breaker_open": _breaker_gigachat.is_open(),
            "model": GIGACHAT_MODEL,
            "batch": GIGACHAT_BATCH_SIZE,
            "fatal_reason": _gigachat_fatal_reason,
            "last_error": _gigachat_last_error,
            "last_probe_ms": _gigachat_last_probe_ms,
            "last_probe_at": _gigachat_last_probe_at,
            "retry_sec": GIGACHAT_REPROBE_SEC,
        },
        "batch_concurrency": BATCH_CONCURRENCY,
        "now": time.time(),
    }


@app.get("/access-code")
async def access_code(sid: Optional[str] = Cookie(None)):
    if not ACCESS_CODE_ENABLED:
        raise HTTPException(404, "Коды доступа отключены")
    if not sid:
        raise HTTPException(400, "Нет сессии")
    if not await ais_unlimited(sid):
        raise HTTPException(403, "Код выдаётся после оплаты подписки")
    info = await asyncio.to_thread(_ensure_code_sync, sid)
    if not info.get("code"):
        if (info or {}).get("reason") == "no_payment":
            raise HTTPException(403, detail={
                "message": "По этой оплате код уже выдан. Новый код — после новой оплаты подписки.",
                "action": "pay",
            })
        raise HTTPException(503, "Не удалось создать код, попробуйте позже")
    return info


@app.post("/redeem-code")
@limiter.limit("10/minute")
async def redeem_code(request: Request, response: Response, code: str = Form(""), sid: Optional[str] = Cookie(None)):
    sid = ensure_sid(response, sid)
    res = await asyncio.to_thread(redeem_code_sync, code, sid)
    if not res.get("ok"):
        msg = {
            "not_found": "Код не найден",
            "used": "Код уже использован",
            "disabled": "Коды доступа отключены",
            "no_session": "Нет сессии",
        }.get(res.get("reason"), "Не удалось применить код")
        raise HTTPException(400, detail={"message": msg, "action": "code", "reason": res.get("reason")})
    return res


@app.get("/pay-link")
async def pay_link(sid: Optional[str] = Cookie(None)):
    """Вернуть ссылку на последний неоплаченный платёж сессии (без шаблона).

    _pending_payment_recent() возвращает только payment_id (str), поэтому
    статус/created_at берём из таблицы payments, а confirmation_url — из ЮKassa
    через _verify_payment() (в таблице ссылка не хранится).
    """
    if not PAYMENTS_ENABLED:
        raise HTTPException(503, "Платежи не настроены")
    if not sid:
        raise HTTPException(400, detail={"message": "Нет сессии — откройте сайт заново", "action": "reload"})
    pid = await asyncio.to_thread(_pending_payment_recent, sid)
    if not pid:
        raise HTTPException(404, detail={"message": "Нет активного платежа", "action": "create"})
    status = "pending"
    created_at = None
    try:
        row = await asyncio.to_thread(_fetch_payment_row, pid)
        if row is not None:
            status = row["status"] or status
            created_at = row["created_at"]
    except Exception as e:
        log.warning("pay_link row lookup %s: %s", pid, e)
    url = await asyncio.to_thread(_payment_url_stored, pid)
    if not url:
        try:
            real = await _verify_payment(pid)
            if real is not None:
                url = getattr(getattr(real, "confirmation", None), "confirmation_url", "") or ""
                if url:
                    await asyncio.to_thread(_store_payment_url, pid, url)
        except Exception as e:
            log.warning("pay_link verify %s: %s", pid, e)
            url = ""
    return {"payment_id": pid, "status": status, "created_at": created_at, "url": url}


@app.get("/pay", response_class=HTMLResponse, include_in_schema=False)
async def pay_page(request: Request, response: Response, sid: Optional[str] = Cookie(None)):
    """Самостоятельная страница оплаты: работает без index.html."""
    sid = ensure_sid(response, sid)
    url = ""
    pid = ""
    try:
        pid = await asyncio.to_thread(_pending_payment_recent, sid) or ""
    except Exception as e:
        log.warning("pay_page lookup: %s", e)
        pid = ""
    if pid:
        try:
            url = await asyncio.to_thread(_payment_url_stored, pid)
        except Exception:
            url = ""
        if not url:
            try:
                real = await _verify_payment(pid)
                if real is not None:
                    url = getattr(getattr(real, "confirmation", None), "confirmation_url", "") or ""
                    if url:
                        await asyncio.to_thread(_store_payment_url, pid, url)
            except Exception as e:
                log.warning("pay_page verify %s: %s", pid, e)
                url = ""
    if url:
        body = f'<div class="card"><p>Платёж <code>{pid}</code> уже создан.</p><p><a href="{url}" target="_blank" rel="noopener" style="word-break:break-all">{url}</a></p><p><button onclick="navigator.clipboard.writeText(\'{url}\')">Копировать ссылку</button> <a class="btn" href="{url}" target="_blank" rel="noopener">Открыть оплату</a></p><p class="hint">Не открывается? Отключите VPN, попробуйте другой браузер или скопируйте ссылку и открыть её на компьютере. Платёж уже создан — оплата по этой ссылке пройдёт.</p></div>'
    else:
        body = '<div class="card"><p>Активного платежа нет. Укажите email и создайте:</p><form id="f"><input id="e" type="email" placeholder="email" required><button type="submit">Создать платёж</button></form><div id="r" class="hint"></div></div><script>document.getElementById("f").onsubmit=async function(ev){ev.preventDefault();var r=document.getElementById("r");var fd=new FormData();fd.append("email",document.getElementById("e").value);r.textContent="Создаём…";try{var res=await fetch("/create-payment",{method:"POST",body:fd,credentials:"same-origin"});var d=await res.json().catch(function(){return {}});if(!res.ok){var dd=d.detail;r.textContent=(dd&&dd.message)||dd||("HTTP "+res.status);return;}var u=d.confirmation_url||"";if(u){window.location.href=u;return;}r.textContent="Платёж создан, но ссылка не получена. Подождите и перезагрузите страницу.";setTimeout(function(){location.reload()},3000);}catch(err){r.textContent="Сеть: "+err.message;}};</script>'
    html = f'<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Оплата подписки</title><style>body{{font-family:-apple-system,sans-serif;max-width:640px;margin:0 auto;padding:20px;color:#1b2430}}.card{{background:#fff;border:1px solid #e3e8ef;border-radius:14px;padding:18px;margin-top:14px}}input{{width:100%;padding:12px;border:1px solid #e3e8ef;border-radius:10px;margin:8px 0;font-size:16px}}button,.btn{{display:inline-block;padding:12px 16px;border:0;border-radius:10px;background:#2563eb;color:#fff;font-size:16px;font-weight:600;cursor:pointer;margin-top:8px;text-decoration:none}}.hint{{font-size:13px;color:#6b7785;margin-top:10px}}code{{background:#f5f7fb;padding:2px 6px;border-radius:6px}}</style></head><body><h1>Подписка «Безлимит» — {PRICE_RUB} ₽</h1>{body}<p class="hint"><a href="/">На главную</a></p></body></html>'
    out = HTMLResponse(html)
    return _apply_sid_cookie(out, sid)


@app.get("/diag/activate", include_in_schema=False)
async def diag_activate(request: Request, token: str = "", payment_id: str = "", sid: str = "", days: int = 0, force: int = 0, sid_cookie: Optional[str] = Cookie(None)):
    """Ручная активация подписки без запроса к ЮKassa.

    Владелец видит в ЛК ЮKassa платёж succeeded, берёт payment_id и открывает эту
    ссылку в том браузере, где нужна подписка: сессия берётся из cookie, а если
    её нет — из записи платежа в БД. force=1 активирует даже при payments_enabled=0.
    """
    _require_diag(request, token)
    if not PAYMENTS_ENABLED and not force:
        raise HTTPException(503, "Платежи не настроены (добавьте force=1)")
    target = (sid or sid_cookie or "").strip()
    row = None
    if payment_id:
        try:
            row = await asyncio.to_thread(_fetch_payment_row, payment_id.strip())
        except Exception as e:
            log.warning("diag activate: БД %s", e)
        if row is not None and not target:
            target = (row["session_id"] or "").strip()
    if not target:
        raise HTTPException(400, detail={"message": "Нет сессии: открывайте ссылку в нужном браузере или добавьте sid="})
    d = min(max(1, int(days if days > 0 else UNLIMITED_DAYS)), 3650)
    try:
        until = await asyncio.to_thread(_activate_days_sync, target, d)
    except Exception as e:
        log.warning("diag activate: %s", e)
        raise HTTPException(500, detail={"message": f"Не удалось активировать: {e}"})
    if payment_id:
        try:
            await asyncio.to_thread(_mark_payment_succeeded, payment_id.strip())
        except Exception:
            pass
    code = ""
    try:
        info = await asyncio.to_thread(_ensure_code_sync, target)
        code = str(info.get("code") or "")
    except Exception:
        code = ""
    log.info("diag activate: session=%s days=%d payment=%s", target, d, payment_id)
    return {
        "ok": True,
        "session_id": target,
        "payment_id": payment_id,
        "days": d,
        "until": until,
        "access_code": code,
    }


@app.get("/claim", response_class=HTMLResponse, include_in_schema=False)
async def claim_form():
    return HTMLResponse("<!DOCTYPE html><html lang='ru'><head><meta charset='utf-8'><title>Восстановление доступа</title></head><body style='font-family:sans-serif;max-width:520px;margin:40px auto'><h1>Восстановление доступа</h1><p>Введите email, указанный при оплате.</p><form method='post' action='/claim'><input type='email' name='email' required style='width:100%;padding:12px;font-size:16px'><button type='submit' style='width:100%;padding:14px;margin-top:12px;font-size:16px'>Восстановить</button></form></body></html>")


@app.post("/claim", include_in_schema=False)
@limiter.limit("3/minute")
async def claim_payments(request: Request, response: Response, email: str = Form(""), sid: Optional[str] = Cookie(None)):
    """Привязка оплаченной подписки к текущему браузеру по email.

    Ищет платежи всех сессий с этим email и сверяет их с ЮKassa. Нашёл оплату —
    активирует подписку здесь. Если подписка уже активна на другой сессии
    (старая cookie) — переносит её через одноразовый код доступа.
    """
    if not CLAIM_ENABLED:
        raise HTTPException(403, detail={"message": "Восстановление по email отключено"})
    sid = ensure_sid(response, sid)
    email = (email or "").strip().lower()
    if not email:
        try:
            with get_db() as conn:
                row = conn.execute("SELECT email FROM users WHERE session_id = ?", (sid,)).fetchone()
            email = ((row["email"] or "") if row is not None else "").strip().lower()
        except Exception:
            email = ""
    if not email or not _EMAIL_RE.match(email):
        return {"ok": False, "reason": "bad_email", "hint": "Добавьте к ссылке ?email=ваш@адрес"}
    try:
        await asyncio.to_thread(_set_user_email, sid, email)
    except Exception as e:
        log.warning("claim: email bind failed: %s", e)
    unlimited = await ais_unlimited(sid)
    activated: List[str] = []

    checked = 0
    if PAYMENTS_ENABLED and not unlimited:
        rows = await asyncio.to_thread(_payments_by_email, email, 20)
        pids = [r["payment_id"] for r in rows if str(r.get("status") or "").lower() != "succeeded"]
        checked = len(pids)
        if pids:
            try:
                results = await asyncio.wait_for(
                    asyncio.gather(*[_api_get_payment(p) for p in pids], return_exceptions=True),
                    timeout=max(4.0, YOOKASSA_VERIFY_TIMEOUT + 3.0),
                )
            except asyncio.TimeoutError:
                results = []
            for real in results:
                if isinstance(real, Exception) or real is None:
                    continue
                if not _payment_matches(real):
                    continue
                await asyncio.to_thread(_activate_for_payment, getattr(real, "id", ""), sid)
                await asyncio.to_thread(_mark_payment_succeeded, getattr(real, "id", ""))
                activated.append(getattr(real, "id", ""))
                break

    unlimited = await ais_unlimited(sid)
    code = ""
    if unlimited:
        try:
            info = await asyncio.to_thread(_ensure_code_sync, sid)
            code = str(info.get("code") or "")
        except Exception:
            code = ""
    log.info("claim email=%s sid=%s unlimited=%s activated=%d", _mask_email(email), sid, unlimited, len(activated))
    return {
        "ok": True,
        "email": email,
        "unlimited": unlimited,
        "checked_payments": checked,
        "activated": activated,
    
        "access_code": code,
        "trials_left": await atrials_left(sid),
    }


@app.get("/payment-success", response_class=HTMLResponse)
async def payment_success(request: Request, response: Response, sid: Optional[str] = Cookie(None)):
    sid = sid or uuid.uuid4().hex
    if PAYMENTS_ENABLED and not await ais_unlimited(sid):
        pids = await asyncio.to_thread(_pending_payment_ids, sid)
        if pids:
            try:
                results = await asyncio.wait_for(
                    asyncio.gather(*[_verify_payment(p) for p in pids], return_exceptions=True),
                    timeout=max(3.0, YOOKASSA_VERIFY_TIMEOUT + 2.0),
                )
            except asyncio.TimeoutError:
                results = []
                log.info("payment-success: проверка ЮKassa не уложилась в таймаут, страница отдана без активации")
            for real in results:
                if isinstance(real, Exception) or real is None:
                    continue
                if _payment_matches(real):
                    await asyncio.to_thread(_activate_for_payment, getattr(real, "id", ""), sid)
                    await asyncio.to_thread(_mark_payment_succeeded, getattr(real, "id", ""))
                    break
    unlimited = await ais_unlimited(sid)
    resp = templates.TemplateResponse("success.html", {"request": request, "unlimited": unlimited})
    _apply_sid_cookie(resp, sid)
    return resp


@app.get("/check", include_in_schema=False)
async def check_payments(request: Request, response: Response, sid: Optional[str] = Cookie(None)):
    """Быстрая проверка «я оплатил»: сверяет pending-платежи своей сессии с ЮKassa,
    активирует подписку при succeeded и отдаёт JSON. Открывается как обычная ссылка."""
    sid = ensure_sid(response, sid)
    activated: List[str] = []
    checked = 0
    if PAYMENTS_ENABLED and not await ais_unlimited(sid):
        pids = await asyncio.to_thread(_pending_payment_ids, sid)
        checked = len(pids)
        if pids:
            try:
                results = await asyncio.wait_for(
                    asyncio.gather(*[_verify_payment(p) for p in pids], return_exceptions=True),
                    timeout=max(3.0, YOOKASSA_VERIFY_TIMEOUT + 2.0),
                )
            except asyncio.TimeoutError:
                results = []
            for real in results:
                if isinstance(real, Exception) or real is None:
                    continue
                if _payment_matches(real):
                    await asyncio.to_thread(_activate_for_payment, getattr(real, "id", ""), sid)
                    await asyncio.to_thread(_mark_payment_succeeded, getattr(real, "id", ""))
                    activated.append(getattr(real, "id", ""))
                    break
    unlimited = await ais_unlimited(sid)
    return {
        "ok": True,
        "unlimited": unlimited,
        "checked_payments": checked,
        "activated": activated,
        "trials_left": await atrials_left(sid),
    }


# === /diag/compare: один и тот же текст через YandexGPT и указанную модель GigaChat ===
_COMPARE_SAMPLE = [
    "I never wanted the throne. I only wanted to protect the North.",
    "You know nothing, Jon Snow.",
    "Hold the door. Hold the door. Hold the door.",
    "Winter is coming — and we are not ready.",
    "That's the thing about grief: it sneaks up on you.",
    "Get out of my way, or I'll move you myself.",
    "The night is dark and full of terrors.",
    "We need to talk about what happened in the garden.",
]


async def _cmp_engine(kind: str, lines: List[str], target: str, model: str = "") -> dict:
    """Один прямой запрос к движку без кэша и без фолбэков — для честного сравнения."""
    numbered = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(lines))
    lang_name = LANGUAGES.get(target, target)
    t0 = time.time()
    res = {"engine": kind, "ok": False, "elapsed_ms": 0, "lines": [], "error": ""}
    try:
        if kind == "yandex":
            if not yandexgpt_client:
                res["error"] = "YANDEX не настроен (YC_API_KEY/YC_FOLDER_ID)"
                return res
            system = (
                f"Ты профессиональный переводчик субтитров на {lang_name}. "
                "Верни строго пронумерованные строки «1. <текст>», без пояснений. "
                "Переводи все строки на целевой язык; если уже на целевом — верни без изменений."
            )
            resp = await asyncio.wait_for(
                yandexgpt_client.chat.completions.create(
                    model=_yc_model_uri(),
                    messages=[{"role": "system", "content": system},
                              {"role": "user", "content": numbered}],
                    temperature=0.2,
                    max_tokens=min(4000, max(1200, len(lines) * 150)),
                ),
                timeout=60.0,
            )
        else:
            if not cloudru_client:
                res["error"] = "CLOUDRU_API_KEY не задан"
                return res
            prompt = (
                f"Переведи на язык «{lang_name}». Сохраняй стиль. "
                f"Отвечай строго «1. <текст>».\n\n{numbered}"
            )
            resp = await asyncio.wait_for(
                cloudru_client.chat.completions.create(
                    model=model,
                    messages=[{"role": "system", "content": "Ты переводчик субтитров."},
                              {"role": "user", "content": prompt}],
                    temperature=0.3,
                    max_tokens=_giga_max_tokens(len(lines)),
                    extra_body=_giga_extra_body(),
                ),
                timeout=float(GIGACHAT_TIMEOUT),
            )
        raw = resp.choices[0].message.content or ""
        parsed = _parse_numbered_lines(raw, len(lines))
        res["elapsed_ms"] = int((time.time() - t0) * 1000)
        if parsed is None:
            res["error"] = "ответ не разобран по номерам"
            res["raw_head"] = raw[:200]
            return res
        res["ok"] = True
        res["lines"] = [str(x or "").strip() for x in parsed]
    except Exception as e:
        res["elapsed_ms"] = int((time.time() - t0) * 1000)
        res["error"] = f"{type(e).__name__}: {str(e)[:300]}"
        res["http_status"] = getattr(e, "status_code", None)
    return res


def _cmp_stats(src: List[str], out: List[str]) -> dict:
    """Объёмные метрики: сколько строк изменилось и среднее отношение длин."""
    if not out or len(out) != len(src):
        return {"changed": 0, "same": 0, "avg_ratio": 0.0}
    changed = sum(1 for a, b in zip(src, out) if a.strip() != b.strip())
    ratios = [len(b) / max(1, len(a)) for a, b in zip(src, out) if a.strip()]
    return {
        "changed": changed,
        "same": len(src) - changed,
        "avg_ratio": round(sum(ratios) / len(ratios), 3) if ratios else 0.0,
    }


@app.get("/diag/compare")
async def diag_compare(request: Request, model: Optional[str] = None, n: int = 8, target: str = "ru", text: Optional[str] = None):
    """Один и тот же текст через YandexGPT и указанную модель GigaChat."""
    _require_diag(request)
    if target not in LANGUAGES:
        raise HTTPException(400, detail=f"target должен быть одним из: {', '.join(LANGUAGES)}")
    n = max(1, min(int(n or 8), 40))
    use_model = (model or GIGACHAT_MODEL).strip() or GIGACHAT_MODEL
    use_model = _normalize_gigachat_model(use_model)
    if text and text.strip():
        lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()][:n]
    else:
        lines = _COMPARE_SAMPLE[:n]
    if not lines:
        raise HTTPException(400, detail="нет строк для сравнения")

    ya = await _cmp_engine("yandex", lines, target)
    gi = await _cmp_engine("gigachat", lines, target, use_model)

    rows = []
    for i, src in enumerate(lines):
        y = ya["lines"][i] if ya["ok"] and i < len(ya["lines"]) else ""
        g = gi["lines"][i] if gi["ok"] and i < len(gi["lines"]) else ""
        rows.append({
            "i": i + 1,
            "src": src,
            "yandex": y,
            "giga": g,
            "yandex_same": bool(y) and y.strip() == src.strip(),
            "giga_same": bool(g) and g.strip() == src.strip(),
        })

    out = {
        "model": use_model,
        "default_model": GIGACHAT_MODEL,
        "target": target,
        "target_name": LANGUAGES.get(target, target),
        "sample": bool(not text),
        "n": len(lines),
        "yandex": {**{k: ya[k] for k in ("engine", "ok", "elapsed_ms", "error") if k in ya},
                   "stats": _cmp_stats(lines, ya["lines"]), "http_status": ya.get("http_status")},
        "gigachat": {**{k: gi[k] for k in ("engine", "ok", "elapsed_ms", "error") if k in gi},
                     "stats": _cmp_stats(lines, gi["lines"]), "http_status": gi.get("http_status"),
                     "raw_head": gi.get("raw_head", "")},
        "rows": rows,
        "note": "Метрики объёмные (изменённые строки, отношение длин) и время; качество оценивается глазами.",
    }
    log.info("diag compare: model=%s target=%s n=%d yandex=%sms giga=%sms",
             use_model, target, len(lines), ya.get("elapsed_ms"), gi.get("elapsed_ms"))
    return out

@app.get("/diag/cache-clear", include_in_schema=False)
async def diag_cache_clear(request: Request, engine: str = ""):
    _require_diag(request)

    def _work():
        with get_db() as conn:
            if engine:
                cur = conn.execute("DELETE FROM translation_cache WHERE engine = ?", (engine,))
            else:
                cur = conn.execute("DELETE FROM translation_cache")
            left = conn.execute("SELECT COUNT(*) FROM translation_cache").fetchone()[0]
        return cur.rowcount, int(left)

    deleted, left = await asyncio.to_thread(_work)
    try:
        _mem_cache.clear()
    except Exception:
        pass
    log.info("cache cleared: deleted=%d left=%d engine=%r", deleted, left, engine)
    return {"ok": True, "deleted": deleted, "left": left, "engine": engine or "all"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, proxy_headers=False, reload=False)
