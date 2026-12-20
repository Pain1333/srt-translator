import io, os, re, json, uuid, time, copy, hashlib, logging, asyncio, ipaddress
import contextlib, tempfile, unicodedata, random, importlib.util, html as html_lib
from pathlib import Path
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from hmac import compare_digest
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote
from xml.sax.saxutils import escape as xml_escape

import pysubs2
import sentry_sdk
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.logging import LoggingIntegration

from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request, Cookie
from fastapi.responses import HTMLResponse, StreamingResponse, PlainTextResponse, Response, JSONResponse
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from openai import AsyncOpenAI
import httpx

from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from yookassa import Payment, Configuration
from yookassa.domain.exceptions import (
    ApiError, BadRequestError, UnauthorizedError, ForbiddenError, TooManyRequestsError
)

from database import init_db, get_db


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


BASE_DIR = Path(__file__).resolve().parent
_load_dotenv_file(str(BASE_DIR / ".env"))
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
log = logging.getLogger("app")


def _clean_env(name: str, default: str = "") -> str:
    v = os.getenv(name)
    if v is None:
        return default
    v = v.strip().strip('"').strip("'").strip()
    return v or default


def _int_env(name: str, default: int, minimum: int = 1, maximum: int = 100000) -> int:
    try:
        value = int(_clean_env(name, str(default)))
    except (TypeError, ValueError):
        log.warning("Invalid integer env %s; using %s", name, default)
        value = default
    return max(minimum, min(maximum, value))


def _first_env(*names: str, default: str = "") -> str:
    for name in names:
        value = _clean_env(name)
        if value:
            return value
    return default


TEMPLATES_DIR = Path(_clean_env("TEMPLATES_DIR", str(BASE_DIR / "templates")))
STATIC_DIR = Path(_clean_env("STATIC_DIR", str(BASE_DIR / "static")))
try:
    TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
except OSError as _e:
    log.warning("Template/static directory warning: %s", _e)

_STUB_BASE = r"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{% block title %}Переводчик субтитров{% endblock %}</title>
<style>
:root{--bg:#f4f7fb;--card:#fff;--text:#172033;--muted:#68748a;--accent:#2563eb;--border:#dfe6f0;--ok:#16803c;--err:#c62828}
*{box-sizing:border-box}body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:var(--bg);color:var(--text);line-height:1.55;padding:16px}
.wrap{max-width:780px;margin:0 auto}header{padding:22px 0;text-align:center}h1{font-size:28px;margin:0 0 8px}header p{color:var(--muted);margin:4px 0}
.card{background:var(--card);border:1px solid var(--border);border-radius:16px;padding:20px;margin:14px 0;box-shadow:0 2px 10px rgba(20,30,50,.03)}
label{display:block;font-size:14px;font-weight:600;margin-top:12px}input,select,textarea{width:100%;padding:11px 12px;font-size:15px;border:1px solid var(--border);border-radius:10px;margin-top:6px;font-family:inherit;background:#fff}
button,.btn{display:inline-block;width:100%;padding:13px 16px;font-size:16px;font-weight:700;color:#fff;background:var(--accent);border:0;border-radius:11px;cursor:pointer;margin-top:14px;text-align:center;text-decoration:none}
button:disabled{opacity:.55;cursor:wait}.btn-secondary{background:#e8eef8;color:#1e3a8a}.row2{display:grid;grid-template-columns:1fr 1fr;gap:10px}.muted{color:var(--muted);font-size:13px}.ok{color:var(--ok)}.err{color:var(--err)}
#status{white-space:pre-wrap;margin-top:12px;font-size:14px}a{color:var(--accent)}footer{text-align:center;padding:20px;color:var(--muted);font-size:13px}
@media(max-width:560px){.row2{grid-template-columns:1fr}}
</style></head><body><div class="wrap">{% block content %}{% endblock %}
<footer><a href="/info">Информация</a> · <a href="/">Главная</a></footer></div>{% block scripts %}{% endblock %}</body></html>"""

CONTACT_EMAIL = _clean_env("CONTACT_EMAIL")
INN = _clean_env("INN")

_PAY_FORM = r'''<div class="card" id="pay-card">
<h3 style="margin-top:0">Подписка «Безлимит на {{ unlimited_days }} дней» — {{ price_rub }} ₽</h3>
<p class="muted">{% if unlimited %}Подписка активна.{% else %}Для чека ЮKassa укажите email или телефон. После оплаты вы вернётесь на сайт.{% endif %}</p>
<form id="pay-form" method="post" action="/create-payment">
<label>Email для чека и восстановления доступа<input type="email" name="email" id="pay-email" placeholder="you@example.com" autocomplete="email"></label>
<label>Или телефон (если не указали email)<input type="tel" name="phone" id="pay-phone" placeholder="+79991234567" autocomplete="tel"></label>
<button type="submit" id="pay-btn">Оплатить {{ price_rub }} ₽</button>
</form>
<div id="pay-msg" class="muted"></div>
<details style="margin-top:14px"><summary>Восстановить доступ по email</summary>
<form id="recover-form" method="post" action="/recover-access">
<label>Email покупки<input type="email" name="email" required></label>
<button type="submit" class="btn-secondary">Восстановить</button></form>
<div id="recover-msg" class="muted"></div></details>
</div>'''

_APP_JS = r'''<script>
function detailMessage(data, fallback) {
  if (!data) return fallback;
  if (typeof data.detail === 'string') return data.detail;
  if (data.detail && data.detail.message) return data.detail.message;
  if (data.message) return data.message;
  if (Array.isArray(data.detail)) return data.detail.map(x => (x.loc || []).join('.') + ': ' + x.msg).join('; ');
  return fallback;
}
async function parseResponse(r) {
  try { return await r.json(); } catch (e) { return {}; }
}
const payForm = document.getElementById('pay-form');
if (payForm) payForm.addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const btn = document.getElementById('pay-btn');
  const msg = document.getElementById('pay-msg');
  btn.disabled = true; btn.textContent = 'Создаём платёж…'; msg.className = 'muted'; msg.textContent = '';
  try {
    const r = await fetch('/create-payment', {method: 'POST', body: new FormData(payForm), credentials: 'same-origin'});
    const data = await parseResponse(r);
    if (r.ok && data.confirmation_url) { window.location.href = data.confirmation_url; return; }
    msg.className = 'err'; msg.textContent = detailMessage(data, 'Ошибка создания платежа (HTTP ' + r.status + ')');
    if (data.detail && data.detail.action === 'already_paid') setTimeout(() => location.reload(), 1500);
  } catch (e) {
    msg.className = 'err'; msg.textContent = 'Сеть недоступна: ' + e;
  } finally { btn.disabled = false; btn.textContent = 'Оплатить'; }
});
const recoverForm = document.getElementById('recover-form');
if (recoverForm) recoverForm.addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const msg = document.getElementById('recover-msg');
  try {
    const r = await fetch('/recover-access', {method: 'POST', body: new FormData(recoverForm), credentials: 'same-origin'});
    const data = await parseResponse(r);
    msg.className = r.ok ? 'ok' : 'err'; msg.textContent = r.ok ? (data.message || 'Доступ восстановлен') : detailMessage(data, 'Доступ не найден');
    if (r.ok) setTimeout(() => location.href = '/', 800);
  } catch (e) { msg.className = 'err'; msg.textContent = String(e); }
});
const subForm = document.getElementById('sub-form');
if (subForm) subForm.addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const fd = new FormData(subForm);
  fd.set('bilingual', subForm.elements.bilingual && subForm.elements.bilingual.checked ? '1' : '0');
  const btn = document.getElementById('sub-btn'), box = document.getElementById('status'), link = document.getElementById('download-link');
  btn.disabled = true; link.style.display = 'none'; box.className = 'muted'; box.textContent = 'Загружаем файл…';
  try {
    const r = await fetch('/start', {method: 'POST', body: fd, credentials: 'same-origin'});
    const data = await parseResponse(r);
    if (!r.ok) {
      box.className = 'err'; box.textContent = detailMessage(data, 'Ошибка запуска (HTTP ' + r.status + ')');
      if (data.detail && data.detail.action === 'pay') {
        const pc = document.getElementById('pay-card'); if (pc) { pc.scrollIntoView({behavior:'smooth'}); pc.style.borderColor = '#2563eb'; }
      }
      btn.disabled = false; return;
    }
    const es = new EventSource('/progress/' + encodeURIComponent(data.task_id));
    es.onmessage = (ev2) => {
      const p = JSON.parse(ev2.data);
      box.className = p.status === 'error' ? 'err' : 'muted';
      box.textContent = (p.message || p.status) + (p.total ? (' (' + p.progress + '/' + p.total + ')') : '');
      if (p.status === 'done') {
        es.close(); btn.disabled = false;
        link.href = '/download/' + encodeURIComponent(data.task_id); link.style.display = 'inline-block';
      } else if (p.status === 'error') { es.close(); btn.disabled = false; }
    };
    es.onerror = () => { box.textContent += '\nСоединение с прогрессом прервано — проверьте страницу позже.'; es.close(); btn.disabled = false; };
  } catch (e) { box.className = 'err'; box.textContent = String(e); btn.disabled = false; }
});
</script>'''

_STUB_INFO = r'''{% extends "base.html" %}{% block title %}Информация{% endblock %}{% block content %}<header><h1>Информация</h1><p>Контакты</p></header><div class="card"><p><strong>Email:</strong> <a href="mailto:{{ contact_email or 'support@example.com' }}">{{ contact_email or 'support@example.com' }}</a></p>{% if inn %}<p><strong>ИНН:</strong> {{ inn }}</p>{% endif %}</div>{% endblock %}'''

_STUB_INDEX = r'''{% extends "base.html" %}{% block title %}Переводчик субтитров{% endblock %}{% block content %}
<header><h1>Переводчик субтитров</h1><p>Онлайн-перевод SRT, ASS/SSA, VTT, SUB и LRC с сохранением тайм-кодов</p></header>
<div class="card"><form id="sub-form" method="post" action="/start" enctype="multipart/form-data">
<label>Файлы субтитров<input type="file" name="files" accept=".srt,.ass,.ssa,.vtt,.sub,.lrc" multiple required></label>
<div class="row2"><label>Язык перевода<select name="target_lang">{% for code, name in languages.items() %}<option value="{{ code }}" {% if code == 'ru' %}selected{% endif %}>{{ name }}</option>{% endfor %}</select></label>
<label>Движок<select name="engine">{% if yandexgpt_available %}<option value="yandexgpt">YandexGPT</option>{% endif %}{% if gigachat_available %}<option value="gigachat">GigaChat</option>{% endif %}{% if not yandexgpt_available and not gigachat_available %}<option value="yandexgpt">YandexGPT (не настроен)</option>{% endif %}</select></label></div>
<div class="row2"><label>Формат<select name="output_format"><option value="original">Как исходный</option><option value="txt">TXT</option></select></label><label style="align-self:end"><input style="width:auto" type="checkbox" name="bilingual" value="1"> Двуязычный файл</label></div>
<button type="submit" id="sub-btn">Перевести</button></form>
<a id="download-link" class="btn" style="display:none">Скачать результат</a><div id="status" class="muted">{% if unlimited %}Безлимит активен{% else %}Бесплатных попыток осталось: {{ trials_left }}{% endif %}</div></div>
''' + _PAY_FORM + r'''{% endblock %}{% block scripts %}{% endblock %}'''

_STUB_TRANSLATE = r'''{% extends "base.html" %}{% block title %}{{ page.title }}{% endblock %}{% block content %}<header><h1>{{ page.h1 }}</h1><p>{{ page.lead }}</p></header><div class="card"><form id="sub-form" method="post" action="/start" enctype="multipart/form-data"><input type="hidden" name="engine" value="yandexgpt"><label>Файлы {{ page.format_ext }}<input type="file" name="files" accept="{{ page.format_ext }}" multiple required></label><label>Язык<select name="target_lang">{% for code, name in languages.items() %}<option value="{{ code }}">{{ name }}</option>{% endfor %}</select></label><input type="hidden" name="output_format" value="original"><input type="hidden" name="bilingual" value="0"><button type="submit" id="sub-btn">Перевести</button></form><a id="download-link" class="btn" style="display:none">Скачать результат</a><div id="status" class="muted"></div></div>{% endblock %}{% block scripts %}{{ _app_js|safe }}{% endblock %}'''

_STUB_SUCCESS = r'''<!DOCTYPE html><html lang="ru"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Оплата</title><style>body{font-family:sans-serif;background:#f4f7fb;color:#172033;text-align:center;padding:50px 20px}.card{max-width:520px;margin:auto;background:#fff;padding:30px;border-radius:16px}a{display:inline-block;margin-top:20px;color:#2563eb}</style></head><body><div class="card"><h1>{% if unlimited %}Подписка активирована!{% elif payment_status == 'canceled' %}Платёж отменён{% else %}Проверяем оплату{% endif %}</h1><p>{% if unlimited %}Безлимит на 30 дней доступен на этом устройстве.{% elif payment_status == 'canceled' %}Деньги не списаны или операция отменена. Можно попробовать ещё раз.{% else %}Если страница не обновилась автоматически, подождите 10–20 секунд и нажмите «Обновить».{% endif %}</p><a href="/">На главную</a>{% if not unlimited and payment_status != 'canceled' %} · <a href="/payment-success">Обновить статус</a>{% endif %}</div></body></html>'''

# Fix template blocks by appending JS from the Python context variable rather than a missing Jinja variable.
_STUB_INDEX = _STUB_INDEX.replace('{% block scripts %}{% endblock %}', '{% block scripts %}{{ _app_js|safe }}{% endblock %}')

for _filename, _content in [
    ("base.html", _STUB_BASE),
    ("info.html", _STUB_INFO),
    ("index.html", _STUB_INDEX),
    ("translate_format.html", _STUB_TRANSLATE),
    ("success.html", _STUB_SUCCESS),
]:
    _target = TEMPLATES_DIR / _filename
    try:
        if not _target.exists():
            _target.write_text(_content, encoding="utf-8")
    except OSError as _e:
        log.warning("Cannot write fallback template %s: %s", _target, _e)

ASS_TAG_RE = re.compile(r"\{\\[^}]*\}")
BRACE_RE = re.compile(r"\{[^}]*\}")
ASS_SECTION_RE = re.compile(r"^\[([^\]]+)\]$")
_UNTRANSLATED_WHITELIST_RE = re.compile(r"\b(?:Wi-?Fi|COVID|iPhone|iPad|Android|URL|HTTP|HTTPS|API|PDF|USB|HTML|CSS|JS|SEO|GPS|VPN|OK|DVD|TV|PC|ID|IT)\b", re.I)
_SRT_TS_DOT_RE = re.compile(r"(\d{2}:\d{2}:\d{2})\.(\d{3})")
_SPEAKER_PREFIX_RE = re.compile(r"^([A-ZА-ЯЁ][A-ZА-ЯЁ0-9 _\-]{1,30}):\s*(.+)$")
_SPEAKER_BRACKET_RE = re.compile(r"^\[([A-Za-zА-ЯЁ0-9 _\-]{1,30})\]\s*(.+)$")
_NUM_LINE_RE = re.compile(r"^\s*[\[\(]?(\d+)[\]\)]?\s*[\.\)\:\]\-–—]?\s+(.+)$")
_NUM_LINE_RE2 = re.compile(r"^\s*(\d+)\s*(?:[\.\)\:\]\-–—])\s*(.+)$")
_NOISE_RE = re.compile(r"^(вот|перевод|итого|примечан|note|translation|here)", re.I)

SENTRY_DSN = _clean_env("SENTRY_DSN")
if SENTRY_DSN:
    sentry_sdk.init(dsn=SENTRY_DSN, integrations=[FastApiIntegration(), LoggingIntegration(level=logging.INFO, event_level=logging.ERROR)], traces_sample_rate=0.1, profiles_sample_rate=0.0, environment=_clean_env("ENV", "production"), send_default_pii=False)

SHOP_ID = _first_env("YOOKASSA_SHOP_ID", "SHOP_ID")
SECRET_KEY = _first_env("YOOKASSA_SECRET_KEY", "YOOKASSA_SECRET")
YOOKASSA_WEBHOOK_SECRET = _clean_env("YOOKASSA_WEBHOOK_SECRET")
BASE_URL = _clean_env("BASE_URL", "http://localhost:8000").rstrip("/")
YOOKASSA_RECEIPT = _clean_env("YOOKASSA_RECEIPT", "1") not in ("0", "false", "no", "off")
YOOKASSA_IP_CHECK = _clean_env("YOOKASSA_IP_CHECK", "0") in ("1", "true", "yes", "on")
YOOKASSA_VAT_CODE = _int_env("YOOKASSA_VAT_CODE", 1, 1, 12)
YOOKASSA_PAYMENT_MODE = _clean_env("YOOKASSA_PAYMENT_MODE", "full_payment")
YOOKASSA_PAYMENT_SUBJECT = _clean_env("YOOKASSA_PAYMENT_SUBJECT", "service")
YOOKASSA_TAX_SYSTEM_CODE = _clean_env("YOOKASSA_TAX_SYSTEM_CODE", "")
PAYMENTS_ENABLED = bool(SHOP_ID and SECRET_KEY)
IS_HTTPS = BASE_URL.startswith("https://")

if PAYMENTS_ENABLED:
    Configuration.account_id = SHOP_ID
    Configuration.secret_key = SECRET_KEY
    Configuration.timeout = 20.0
    Configuration.max_attempts = 2
else:
    log.warning("YooKassa disabled: set YOOKASSA_SHOP_ID and YOOKASSA_SECRET_KEY in Amvera Variables")

YC_API_KEY = _clean_env("YC_API_KEY")
YC_FOLDER_ID = _clean_env("YC_FOLDER_ID")
_raw_yc_model = _clean_env("YC_MODEL", "yandexgpt-lite")
if "alice" in _raw_yc_model.lower() and _clean_env("ALLOW_ALICE", "0") != "1":
    log.warning("YC_MODEL=%s is slow; using yandexgpt-lite", _raw_yc_model)
    YC_MODEL = "yandexgpt-lite"
else:
    YC_MODEL = _raw_yc_model

log.info("YandexGPT: key_len=%d key_prefix=%r folder=%r model=%r", len(YC_API_KEY), YC_API_KEY[:4], YC_FOLDER_ID, YC_MODEL)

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
GIGACHAT_MODEL = _clean_env("GIGACHAT_MODEL", "GigaChat/GigaChat-4-708B-A41")
GIGACHAT_CONTEXT = _int_env("GIGACHAT_CONTEXT", 3, 1, 50)
GIGACHAT_SORT = _clean_env("GIGACHAT_SORT", "price")

cloudru_client = None
if CLOUDRU_API_KEY:
    cloudru_client = AsyncOpenAI(api_key=CLOUDRU_API_KEY, base_url=CLOUDRU_BASE_URL, timeout=30.0, max_retries=0, http_client=_SHARED_HTTP_CLIENT)
    log.info("GigaChat: model=%s url=%s", GIGACHAT_MODEL, CLOUDRU_BASE_URL)

_gigachat_ok = True
_gigachat_block_until = 0.0


def _gigachat_available() -> bool:
    return bool(cloudru_client) and _gigachat_ok and time.time() >= _gigachat_block_until and not _breaker_gigachat.is_open()


def _mark_gigachat_dead(reason: str, block_sec: int = 3600):
    global _gigachat_ok, _gigachat_block_until
    _gigachat_ok = False
    _gigachat_block_until = time.time() + block_sec
    _breaker_gigachat.open_until = time.time() + block_sec
    _breaker_hybrid.open_until = time.time() + block_sec
    log.warning("GigaChat disabled: %s", reason)


FREE_TRIALS = _int_env("FREE_TRIALS", 3, 0, 100)
UNLIMITED_DAYS = _int_env("UNLIMITED_DAYS", 30, 1, 3650)
try:
    PRICE_RUB = str(Decimal(_clean_env("PRICE_RUB", "299.00")).quantize(Decimal("0.01")))
    if Decimal(PRICE_RUB) <= 0:
        raise InvalidOperation()
except (InvalidOperation, ValueError):
    PRICE_RUB = "299.00"
    log.warning("Invalid PRICE_RUB env; using %s", PRICE_RUB)
MAX_FILES_PER_REQUEST = _int_env("MAX_FILES_PER_REQUEST", 5, 1, 20)
MAX_FILE_SIZE = 5 * 1024 * 1024
MAX_TOTAL_SIZE = 20 * 1024 * 1024
MAX_CONTENT_LENGTH = MAX_TOTAL_SIZE + 5 * 1024 * 1024
MAX_EDITS_SIZE = 2 * 1024 * 1024
ZIP_MAX_SIZE = 50 * 1024 * 1024
MAX_VIDEO_SIZE = 100 * 1024 * 1024
TASK_TTL = _int_env("TASK_TTL", 1800, 300, 86400)
MAX_TASKS = _int_env("MAX_TASKS", 100, 10, 1000)
MAX_CONCURRENT_TASKS_GLOBAL = _int_env("MAX_CONCURRENT_TASKS_GLOBAL", 3, 1, 20)
MAX_INPUT_LINES = _int_env("MAX_INPUT_LINES", 3000, 50, 20000)
MAX_TRANSLATE_CALLS_PER_FILE = 1500
CACHE_TTL_DAYS = _int_env("CACHE_TTL_DAYS", 60, 1, 365)
_PAYMENT_LOCK_TTL = 60

# === СКОРОСТЬ ===
YANDEX_BATCH_SIZE = _int_env("YANDEX_BATCH_SIZE", 60, 1, 200)
GIGACHAT_BATCH_SIZE = _int_env("GIGACHAT_BATCH_SIZE", 40, 1, 200)
BATCH_CONCURRENCY = _int_env("BATCH_CONCURRENCY", 10, 1, 30)
YANDEX_CONCURRENCY = _int_env("YANDEX_CONCURRENCY", 10, 1, 30)
CACHE_MEM_MAX = 10000
USER_CACHE_TTL = 5.0

GLOSSARY_MAX_TERMS = 10
FREE_TRIALS_PER_IP = 3
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
CPS_MAX = 20.0
CPS_MIN = 5.0
TARGET_CPS = 16.0
MIN_GAP_MS = 100
ENABLE_RETIMING = True
GLOSSARY_MIN_FREQ = 3
ENABLE_SKIP_TARGET_LANG = _clean_env("SKIP_TARGET_LANG", "1") == "1"

MAX_CHARS = {".srt": 42, ".vtt": 42, ".ass": 42, ".ssa": 42, ".sub": 42, ".lrc": 80}

LANGUAGES = {"ru": "Русский", "en": "English", "de": "Deutsch", "fr": "Français", "es": "Español", "it": "Italiano", "zh-CN": "中文", "ja": "日本語", "ko": "한국어", "tr": "Türkçe", "uk": "Українська", "pl": "Polski"}
PYSUBS2_FORMATS = {".srt": "srt", ".ass": "ass", ".ssa": "ass", ".vtt": "vtt", ".sub": "microdvd"}
LRC_EXT = ".lrc"
SUPPORTED_EXT = set(PYSUBS2_FORMATS) | {LRC_EXT}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}
VIDEO_AUDIO_EXTS = VIDEO_EXTS | AUDIO_EXTS
ENGINES = {"yandexgpt": "YandexGPT", "gigachat": "GigaChat", "hybrid": "Гибрид"}

YOOKASSA_ALLOWED_NETS = [ipaddress.ip_network(x) for x in ["185.71.76.0/27", "185.71.77.0/27", "77.75.153.0/25", "77.75.154.128/25", "77.75.156.11/32", "77.75.156.35/32", "2a02:5180::/32"]]


def _trusted_proxy_networks():
    raw = _clean_env(
        "TRUSTED_PROXIES",
        "127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7,fe80::/10",
    )
    nets = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            log.warning("Ignoring invalid TRUSTED_PROXIES entry: %s", part)
    return nets


_TRUSTED_PROXY_NETS = _trusted_proxy_networks()


def _is_trusted_proxy(ip_text: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_text)
    except ValueError:
        return False
    return any(ip in net for net in _TRUSTED_PROXY_NETS)


def _resolve_client_ip(request: Request) -> str:
    """Resolve client IP by walking XFF from the proxy side, ignoring trusted hops."""
    peer = request.client.host if request.client else ""
    raw_chain = [part.strip() for part in request.headers.get("x-forwarded-for", "").split(",") if part.strip()]
    current = peer
    for candidate in reversed(raw_chain):
        if not _is_trusted_proxy(current):
            break
        try:
            ipaddress.ip_address(candidate)
        except ValueError:
            break
        current = candidate
    return current or peer or "0.0.0.0"


SEO_PAGES = {
    "srt": {"path": "/translate-srt", "title": "Перевод SRT субтитров", "description": "Перевод SRT с тайм-кодами.", "h1": "Перевод SRT", "lead": "С тайм-кодами", "format_ext": ".srt", "intro": "SRT — популярный формат.", "how_to": [], "benefits": [], "faq": [], "seo_text": "SRT — стандарт."},
    "ass": {"path": "/translate-ass", "title": "Перевод ASS/SSA", "description": "Перевод ASS со стилями.", "h1": "Перевод ASS/SSA", "lead": "Стили сохраняются", "format_ext": ".ass", "intro": "ASS — формат со стилями.", "how_to": [], "benefits": [], "faq": [], "seo_text": "ASS — со стилями."},
    "vtt": {"path": "/translate-vtt", "title": "Перевод VTT", "description": "Перевод VTT для YouTube.", "h1": "Перевод VTT", "lead": "Для YouTube", "format_ext": ".vtt", "intro": "VTT — для веба.", "how_to": [], "benefits": [], "faq": [], "seo_text": "VTT — для веба."},
    "lrc": {"path": "/translate-lrc", "title": "Перевод LRC", "description": "Перевод LRC.", "h1": "Перевод LRC", "lead": "Миллисекунды", "format_ext": ".lrc", "intro": "LRC — для караоке.", "how_to": [], "benefits": [], "faq": [], "seo_text": "LRC — для караоке."},
}

limiter = Limiter(key_func=_resolve_client_ip)
_payment_locks: Dict[str, float] = {}
_payment_lock_obj = asyncio.Lock()
_giga_sem = asyncio.Semaphore(6)
_yandex_sem = asyncio.Semaphore(YANDEX_CONCURRENCY)
_yandex_fatal_until = 0.0

_mem_cache: "OrderedDict[str, str]" = OrderedDict()
_user_cache: Dict[str, Tuple[dict, float]] = {}
_background_tasks = set()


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
_breaker_gigachat = CircuitBreaker(threshold=10, cooldown=60)
_breaker_hybrid = CircuitBreaker(threshold=10, cooldown=60)


def is_already_target(text: str, target_lang: str) -> bool:
    """True, если строка уже на целевом языке (чистая кириллица при ru / латиница при en)."""
    if not text.strip():
        return True
    has_lat = bool(re.search(r"[A-Za-z]", text))
    has_cyr = bool(re.search(r"[А-Яа-яЁё]", text))
    if target_lang == "ru":
        return has_cyr and not has_lat
    if target_lang == "en":
        return has_lat and not has_cyr
    return False


async def _keepalive_loop():
    while True:
        await asyncio.sleep(45)
        try:
            import urllib.request as _ur
            await asyncio.to_thread(_ur.urlopen, BASE_URL + "/health", timeout=5)
        except Exception:
            pass


async def _probe_gigachat():
    global _gigachat_ok
    if not cloudru_client:
        _gigachat_ok = False
        return
    try:
        await asyncio.wait_for(cloudru_client.chat.completions.create(model=GIGACHAT_MODEL, messages=[{"role": "user", "content": "ping"}], max_tokens=1, temperature=0, timeout=12.0), timeout=15.0)
        _gigachat_ok = True
        log.info("GigaChat probe OK")
    except Exception as e:
        # НЕ блокируем кнопки: ошибка обработается при реальном запросе
        _gigachat_ok = True
        log.warning("GigaChat probe failed: %s", e)


def _cleanup_old_cache_sync() -> None:
    cutoff = (datetime.now() - timedelta(days=CACHE_TTL_DAYS)).isoformat()
    with get_db() as conn:
        conn.execute("DELETE FROM translation_cache WHERE julianday(created_at) < julianday(?)", (cutoff,))


async def _periodic_cache_cleanup():
    while True:
        await asyncio.sleep(6 * 3600)
        try:
            await asyncio.to_thread(_cleanup_old_cache_sync)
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
    await asyncio.to_thread(init_db)
    await asyncio.to_thread(_ensure_ip_trials_table)
    log.info(
        "DB init OK (%s). Yandex=%s model=%s, Giga=%s, Pay=%s, receipt=%s, base_url=%s, templates=%s",
        "ok", bool(yandexgpt_client), YC_MODEL, bool(cloudru_client), PAYMENTS_ENABLED,
        YOOKASSA_RECEIPT, BASE_URL, TEMPLATES_DIR,
    )
    if PAYMENTS_ENABLED and ("localhost" in BASE_URL or "127.0.0.1" in BASE_URL):
        log.warning("BASE_URL is local; payment return_url will use public Host from request")
    tasks = [
        asyncio.create_task(_periodic_cache_cleanup()),
        asyncio.create_task(_cleanup_payment_locks()),
        asyncio.create_task(_probe_gigachat()),
    ]
    if _clean_env("KEEPALIVE", "0") == "1":
        tasks.append(asyncio.create_task(_keepalive_loop()))
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        if _SHARED_HTTP_CLIENT:
            with contextlib.suppress(Exception):
                await _SHARED_HTTP_CLIENT.aclose()


app = FastAPI(title="Subtitle Translator", lifespan=lifespan)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.exception_handler(StarletteHTTPException)
async def _http_error_handler(request: Request, exc: StarletteHTTPException):
    detail = exc.detail
    action = None
    if isinstance(detail, dict):
        message = str(detail.get("message") or detail.get("error") or "Ошибка запроса")
        action = detail.get("action")
    elif isinstance(detail, list):
        first = detail[0] if detail and isinstance(detail[0], dict) else {}
        field = ".".join(str(x) for x in (first.get("loc") or []) if str(x) != "body")
        message = f"Проверьте поле {field}: {first.get('msg', 'некорректное значение')}" if field else "Проверьте отправленные данные"
    else:
        message = str(detail or "Ошибка запроса")
    payload = {"detail": detail, "message": message, "error": message}
    if action:
        payload["action"] = action
    return JSONResponse(status_code=exc.status_code, content=payload, headers=getattr(exc, "headers", None))


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(request: Request, exc: RequestValidationError):
    errors = exc.errors()
    first = errors[0] if errors and isinstance(errors[0], dict) else {}
    loc = [str(x) for x in (first.get("loc") or []) if str(x) not in ("body", "query", "form")]
    message = f"Проверьте поле {'.'.join(loc)}: {first.get('msg', 'некорректные данные')}" if first else "Некорректный запрос"
    return JSONResponse(
        status_code=422,
        content={"detail": errors, "message": message, "error": message, "action": "check_fields"},
    )


@app.exception_handler(Exception)
async def _unhandled_error_handler(request: Request, exc: Exception):
    log.exception("Unhandled error on %s %s", request.method, request.url.path)
    if request.url.path.startswith("/create-payment") or request.url.path.startswith("/yookassa-webhook"):
        message = "Внутренняя ошибка при обработке платежа. Повторите попытку через минуту или проверьте логи Amvera — детали записаны в журнал."
    else:
        message = "Внутренняя ошибка сервера. Повторите попытку или проверьте логи Amvera."
    return JSONResponse(
        status_code=500,
        content={"detail": {"message": message, "action": "server_error"}, "message": message, "error": message},
    )


def _render(name: str, request: Request, context: dict):
    ctx = dict(context)
    ctx["request"] = request
    ctx["_app_js"] = _APP_JS
    return templates.TemplateResponse(request=request, name=name, context=ctx)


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


def activate_unlimited(session_id: str):
    if not session_id:
        raise ValueError("session_id is required")
    until = (datetime.now() + timedelta(days=UNLIMITED_DAYS)).isoformat()
    today = datetime.now().date().isoformat()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT unlimited_until FROM users WHERE session_id = ?", (session_id,)).fetchone()
        already_active = False
        if row and row["unlimited_until"]:
            try:
                already_active = datetime.fromisoformat(row["unlimited_until"]) > datetime.now()
            except (ValueError, TypeError):
                already_active = False
        if not already_active:
            conn.execute(
                """INSERT INTO users (session_id, unlimited_until, files_today, day, free_trials_used)
                   VALUES (?, ?, 0, ?, 0)
                   ON CONFLICT(session_id) DO UPDATE SET unlimited_until = excluded.unlimited_until,
                       files_today = 0, day = excluded.day""",
                (session_id, until, today),
            )
    _invalidate_user(session_id)
    if already_active:
        log.info("Unlimited already active for %s (duplicate notification ignored)", session_id)
    else:
        log.info("Unlimited activated for %s", session_id)


def _has_active_payment(session_id: str) -> bool:
    cutoff = (datetime.now() - timedelta(minutes=5)).isoformat()
    with get_db() as conn:
        row = conn.execute("SELECT 1 FROM payments WHERE session_id = ? AND julianday(created_at) > julianday(?) AND status = 'pending' LIMIT 1", (session_id, cutoff)).fetchone()
        return row is not None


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


async def acache_get(text, source, target, engine):
    return await asyncio.to_thread(cache_get, text, source, target, engine)


async def acache_set(text, source, target, engine, translated):
    await asyncio.to_thread(cache_set, text, source, target, engine, translated)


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


def _refund_trial_both(session_id: str, client_ip: str) -> None:
    if session_id:
        _refund_trial_sync(session_id)
    if client_ip:
        _refund_ip_trial(client_ip)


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


def _try_consume_ip_trial(ip: str) -> bool:
    # Внутренние адреса (Amvera proxy) не лимитируем
    try:
        addr = ipaddress.ip_address(ip)
        if addr.is_private or addr.is_loopback or addr.is_reserved:
            return True
    except ValueError:
        return True
    today = datetime.now().date().isoformat()
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR IGNORE INTO ip_trials (ip, day, used) VALUES (?, ?, 0)", (ip, today))
            conn.execute("UPDATE ip_trials SET day = ?, used = 0 WHERE ip = ? AND day != ?", (today, ip, today))
            cur = conn.execute("UPDATE ip_trials SET used = used + 1 WHERE ip = ? AND used < ?", (ip, FREE_TRIALS_PER_IP))
            return cur.rowcount == 1
    except Exception as e:
        log.warning("IP trial consume %s: %s", ip, e)
        return False


def _refund_ip_trial(ip: str) -> None:
    try:
        addr = ipaddress.ip_address(ip)
        if addr.is_private or addr.is_loopback or addr.is_reserved:
            return
    except ValueError:
        return
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE ip_trials SET used = MAX(0, used - 1) WHERE ip = ? AND used > 0", (ip,))
    except Exception as e:
        log.warning("IP trial refund %s: %s", ip, e)


def ip_trials_left(request: Request) -> int:
    ip = _resolve_client_ip(request)
    try:
        addr = ipaddress.ip_address(ip)
        if addr.is_private or addr.is_loopback or addr.is_reserved:
            return FREE_TRIALS_PER_IP
    except ValueError:
        return FREE_TRIALS_PER_IP
    return max(0, FREE_TRIALS_PER_IP - _ip_trials_used_sync(ip))


def cache_key(text, source, target, engine):
    h = hashlib.sha256(f"{source}:{target}:{text}".encode("utf-8")).hexdigest()
    return f"{engine}:{h}"


def cache_get(text, source, target, engine):
    key = cache_key(text, source, target, engine)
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


def cache_set(text, source, target, engine, translated):
    if not translated:
        return
    key = cache_key(text, source, target, engine)
    _mem_cache[key] = translated
    _mem_cache.move_to_end(key)
    if len(_mem_cache) > CACHE_MEM_MAX:
        _mem_cache.popitem(last=False)
    try:
        with get_db() as conn:
            conn.execute("INSERT OR IGNORE INTO translation_cache (text_hash, source_lang, target_lang, engine, translated) VALUES (?, ?, ?, ?, ?)", (key, source, target, engine, translated))
    except Exception:
        pass


def _parse_numbered_lines(text: str, expected: int) -> Optional[List[str]]:
    if not text:
        return None
    text = re.sub(r"```[a-zA-Z0-9_-]*", "", text).replace("```", "")
    raw_lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    if not raw_lines:
        return None
    by_num: Dict[int, str] = {}
    plain: List[str] = []
    last_num = 0
    started = False
    for ln in raw_lines:
        s = ln.strip()
        m = _NUM_LINE_RE.match(s) or _NUM_LINE_RE2.match(s)
        if m:
            num = int(m.group(1))
            body = m.group(2).strip()
            if 1 <= num <= expected and num not in by_num and body:
                by_num[num] = body
                last_num = num
                started = True
                continue
        if started and last_num and last_num in by_num:
            if not _NOISE_RE.match(s.lower()):
                by_num[last_num] = (by_num[last_num] + " " + s).strip()
            continue
        if not started:
            plain.append(s)
    if len(by_num) == expected:
        return [by_num[i] for i in range(1, expected + 1)]
    if not by_num and len(plain) == expected:
        return plain
    return None


async def translate_yandexgpt(text: str, target_lang: str, glossary: Optional[Dict[str, str]] = None) -> str:
    global _yandex_fatal_until
    if not yandexgpt_client or not text.strip():
        return text
    if ENABLE_SKIP_TARGET_LANG and is_already_target(text, target_lang):
        return text
    cached = await acache_get(text, "auto", target_lang, "yandexgpt")
    if cached is not None:
        return cached
    if _breaker_yandex.is_open() or time.time() < _yandex_fatal_until:
        return text
    glossary_block = ""
    if glossary:
        rules = "\n".join(f"- «{k}» → «{v}»" for k, v in glossary.items())
        glossary_block = f"\n\nОБЯЗАТЕЛЬНЫЙ ГЛОССАРИЙ:\n{rules}"
    system_prompt = f"Ты профессиональный переводчик субтитров на {LANGUAGES.get(target_lang, target_lang)}. Сохраняй стиль, имена, термины. Верни только перевод без пояснений.{glossary_block}"
    try:
        async with _yandex_sem:
            resp = await asyncio.wait_for(yandexgpt_client.chat.completions.create(model=_yc_model_uri(), messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": text}], temperature=0.2, max_tokens=2000), timeout=45.0)
        out = (resp.choices[0].message.content or "").strip()
        if out:
            _breaker_yandex.record_success()
            _yandex_fatal_until = 0.0
            await acache_set(text, "auto", target_lang, "yandexgpt", out)
            return out
    except Exception as e:
        status = getattr(e, "status_code", None)
        if status in (401, 402, 403, 404):
            _yandex_fatal_until = time.time() + 120.0
            log.error("YandexGPT auth/fatal status=%s: %s", status, e)
        else:
            _breaker_yandex.record_failure()
            log.warning("YandexGPT failed: %s", e)
    return text


async def translate_yandexgpt_batch(texts: List[str], target_lang: str, context: List[str] = None, glossary: Optional[Dict[str, str]] = None, retries: int = 1) -> List[str]:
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
        if not re.search(r"[A-Za-zА-Яа-яЁё]", _t):
            _d_pos.append(-3)
            continue
        _ck = await acache_get(_t, "auto", target_lang, "yandexgpt")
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
            force_note = " ВАЖНО: предыдущая попытка вернула исходник. ОБЯЗАТЕЛЬНО переведи каждую строку." if _force_ru else ""
            system_prompt = f"Ты профессиональный переводчик субтитров на {LANGUAGES.get(target_lang, target_lang)}. Верни строго пронумерованные строки «1. <текст>», без пояснений. Переводи все строки на целевой язык; если уже на целевом — верни без изменений.{force_note}"
            try:
                max_tokens = min(4000, max(1200, len(chunk) * 150))
                async with _yandex_sem:
                    resp = await asyncio.wait_for(yandexgpt_client.chat.completions.create(model=_yc_model_uri(), messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": prompt}], temperature=0.2, max_tokens=max_tokens), timeout=60.0)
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
                        if tr:
                            await acache_set(orig, "auto", target_lang, "yandexgpt", tr)
                    return cleaned
            except asyncio.TimeoutError:
                _breaker_yandex.record_failure()
                log.warning("YandexGPT timeout len=%d", len(chunk))
            except Exception as e:
                status = getattr(e, "status_code", None)
                if status in (401, 402, 403, 404):
                    _yandex_fatal_until = time.time() + 120.0
                    log.error("YandexGPT fatal status=%s: %s", status, e)
                    return list(chunk)
                if status == 429:
                    delay = min(2 ** attempt + random.random(), 8.0)
                    await asyncio.sleep(delay)
                else:
                    _breaker_yandex.record_failure()
                    log.warning("YandexGPT chunk fail status=%s: %s", status, e)
            if attempt < retries:
                await asyncio.sleep(0.3)
        if len(chunk) <= 1:
            return list(chunk)
        mid = len(chunk) // 2
        left = await _chunk(chunk[:mid])
        right = await _chunk(chunk[mid:])
        return left + right

    _res = await _chunk(_d_uniq)
    _d_tr = dict(enumerate(_res))
    return [(_d_cache.get(t) if _d_pos[i] == -2 else (t if _d_pos[i] in (-1, -3) else _d_tr.get(_d_pos[i], t))) for i, t in enumerate(texts)]


async def translate_gigachat_batch(texts: List[str], target_lang: str, context: List[str] = None, glossary: Optional[Dict[str, str]] = None, retries: int = 0) -> List[str]:
    if not texts:
        return texts
    if not cloudru_client:
        return texts
    if not _gigachat_available():
        if yandexgpt_client and not _breaker_yandex.is_open() and time.time() >= _yandex_fatal_until:
            log.warning("GigaChat unavailable — fallback YandexGPT (%d)", len(texts))
            return await translate_yandexgpt_batch(texts, target_lang, context, glossary)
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
        _ck = await acache_get(_t, "auto", target_lang, "gigachat")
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
        prompt = f"{ctx_block}{glossary_block}\nПереведи на язык «{LANGUAGES.get(target_lang, target_lang)}». Сохраняй стиль.{force} Отвечай строго «1. <текст>».\n\n{numbered}"
        async with _giga_sem:
            try:
                resp = await asyncio.wait_for(cloudru_client.chat.completions.create(model=GIGACHAT_MODEL, messages=[{"role": "system", "content": "Ты переводчик субтитров."}, {"role": "user", "content": prompt}], temperature=0.3, max_tokens=2500, extra_body={"provider": {"sort": GIGACHAT_SORT}}), timeout=30.0)
                out = _parse_numbered_lines(resp.choices[0].message.content or "", len(_d_uniq))
                if out is not None:
                    noop = sum(1 for a, b in zip(_d_uniq, out) if a.strip() == b.strip()) / max(1, len(_d_uniq))
                    if noop > 0.85 and attempt < retries:
                        _force_g = True
                        continue
                    _breaker_gigachat.record_success()
                    for o, t in zip(_d_uniq, out):
                        if t:
                            await acache_set(o, "auto", target_lang, "gigachat", t)
                    _d_tr = dict(enumerate(out))
                    return [(_d_cache.get(t) if _d_pos[i] == -2 else (t if _d_pos[i] in (-1, -3) else _d_tr.get(_d_pos[i], t))) for i, t in enumerate(texts)]
            except asyncio.TimeoutError:
                _mark_gigachat_dead("batch timeout", 300)
                break
            except Exception as e:
                status = getattr(e, "status_code", None)
                if status in (401, 402, 403):
                    _mark_gigachat_dead(f"HTTP {status}", 3600)
                    break
                _breaker_gigachat.record_failure()
                log.warning("GigaChat fail: %s", e)
        if attempt < retries:
            await asyncio.sleep(0.5)
    if yandexgpt_client and not _breaker_yandex.is_open() and time.time() >= _yandex_fatal_until:
        log.warning("GigaChat failed — fallback YandexGPT (%d)", len(texts))
        return await translate_yandexgpt_batch(texts, target_lang, context, glossary)
    return [_d_cache.get(t, t) for t in texts]


async def translate_gigachat_polish_batch(originals: List[str], base_translations: List[str], target_lang: str, glossary: Optional[Dict[str, str]] = None, retries: int = 0) -> List[str]:
    if not cloudru_client or not base_translations or not _gigachat_available():
        return base_translations
    glossary_block = ""
    if glossary:
        rules = "\n".join(f"- «{k}» → «{v}»" for k, v in glossary.items())
        glossary_block = f"\nГлоссарий: {rules}\n"
    numbered = "\n".join(f"{i+1}. {b}" for i, b in enumerate(base_translations))
    prompt = f"Отредактируй каждый перевод, сделай естественным, сохрани смысл и имена.{glossary_block}\nВерни строго «1. <текст>».\n\n{numbered}"
    for attempt in range(retries + 1):
        if not _gigachat_available():
            break
        async with _giga_sem:
            try:
                resp = await asyncio.wait_for(cloudru_client.chat.completions.create(model=GIGACHAT_MODEL, messages=[{"role": "system", "content": "Ты редактор субтитров."}, {"role": "user", "content": prompt}], temperature=0.3, max_tokens=2500, extra_body={"provider": {"sort": GIGACHAT_SORT}}), timeout=20.0)
                out = _parse_numbered_lines(resp.choices[0].message.content or "", len(base_translations))
                if out is not None:
                    _breaker_hybrid.record_success()
                    return out
            except asyncio.TimeoutError:
                _mark_gigachat_dead("polish timeout", 300)
                break
            except Exception as e:
                status = getattr(e, "status_code", None)
                if status in (401, 402, 403):
                    _mark_gigachat_dead(f"polish HTTP {status}", 3600)
                    break
                _breaker_hybrid.record_failure()
                log.warning("Hybrid polish fail: %s", e)
        if attempt < retries:
            await asyncio.sleep(0.5)
    return base_translations


async def translate_hybrid(text: str, target_lang: str, context: Optional[List[str]] = None, glossary: Optional[Dict[str, str]] = None) -> str:
    if not text.strip():
        return text
    cached = await acache_get(text, "auto", target_lang, "hybrid")
    if cached is not None:
        return cached
    if not yandexgpt_client or _breaker_yandex.is_open():
        return await translate_yandexgpt(text, target_lang, glossary)
    base = await translate_yandexgpt(text, target_lang, glossary)
    if base == text or not _gigachat_available():
        return base
    glossary_block = ""
    if glossary:
        rules = "\n".join(f"- «{k}» → «{v}»" for k, v in glossary.items())
        glossary_block = f"\nГлоссарий: {rules}\n"
    polish = f"Отредактируй перевод субтитра, сделай естественным.{glossary_block}\nОригинал: {text}\nМашинный перевод: {base}"
    async with _giga_sem:
        try:
            resp = await asyncio.wait_for(cloudru_client.chat.completions.create(model=GIGACHAT_MODEL, messages=[{"role": "system", "content": "Ты редактор субтитров."}, {"role": "user", "content": polish}], temperature=0.3, max_tokens=2500, extra_body={"provider": {"sort": GIGACHAT_SORT}}), timeout=20.0)
            out = (resp.choices[0].message.content or "").strip() or base
            _breaker_hybrid.record_success()
            await acache_set(text, "auto", target_lang, "hybrid", out)
            return out
        except Exception as e:
            _breaker_hybrid.record_failure()
            log.warning("Hybrid fail: %s", e)
            return base


def calculate_cps(text: str, duration_ms: float) -> float:
    return len(text) / (duration_ms / 1000.0) if duration_ms > 0 else 0.0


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
    same, consec, literal = [], [], []
    seen: Dict[str, str] = {}
    prev = None
    for r in rows:
        t_k = r["translated"].strip().lower()
        o_k = (r.get("original") or "").strip().lower()
        if o_k and t_k and t_k == o_k and len(t_k) >= 3:
            literal.append(r["index"])
        if t_k and t_k == prev and len(t_k) >= 5:
            consec.append(r["index"])
        if t_k and len(t_k) >= 5:
            if t_k in seen and seen[t_k] != o_k:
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
        r["is_translation_dup"] = idx in s1
        r["is_consecutive_dup"] = idx in s2
        r["is_literal_dup"] = idx in s3
        r["duplicate"] = idx in (s1 | s2 | s3)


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
    wc = 0
    in_w = False
    pos = 0
    i = 0
    while i < len(text):
        m = BRACE_RE.match(text, i)
        if m:
            i = m.end()
            continue
        ch = text[i]
        if ch in " \t":
            if in_w:
                wc += 1
                in_w = False
                if wc == best_split:
                    pos = i
                    break
        else:
            in_w = True
        i += 1
    if not pos:
        return text
    sep = "\\N" if is_ass else "\n"
    return text[:pos] + sep + text[pos+1:].lstrip()


def strip_ass_tags(t):
    return ASS_TAG_RE.sub("", t)


def count_ass_tags(t):
    return len(ASS_TAG_RE.findall(t))


def _strip_n(s):
    return s.replace(r"\N", " ") if isinstance(s, str) else s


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


def decode_bytes_detailed(raw: bytes) -> Tuple[str, str, bool]:
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig"), "utf-8-sig", False
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16"), "utf-16-bom", False
    if len(raw) >= 4 and len(raw) % 2 == 0:
        odd = sum(1 for i in range(1, len(raw), 2) if raw[i] == 0)
        if odd > len(raw) // 4:
            try:
                return raw.decode("utf-16-le"), "utf-16-le", True
            except UnicodeDecodeError:
                pass
        even = sum(1 for i in range(0, len(raw), 2) if raw[i] == 0)
        if even > len(raw) // 4:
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
    return decode_bytes_detailed(raw)[0]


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
    translation_started_at: float = 0.0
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
    cps_stats: dict = field(default_factory=dict)
    glossary: dict = field(default_factory=dict)
    auto_wrapped: int = 0
    retimed: int = 0
    encoding_info: dict = field(default_factory=dict)
    file_ranges: List[Tuple[str, int, int]] = field(default_factory=list)
    cancelled: bool = False
    original_bytes: bytes = b""
    original_filename: str = ""
    structured_total: int = 0
    client_ip: str = ""
    trial_consumed: bool = False

    def get_eta_smart(self) -> str:
        if not self.total or self.progress >= self.total or self.status != "translating":
            return ""
        now = time.time()
        start = self.translation_started_at or self.started_at
        elapsed = now - start
        if self.progress <= 0:
            return "оцениваем…" if elapsed < 3 else "меньше минуты"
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


TASKS: Dict[str, Task] = {}


def _cleanup_output(path: str):
    if path and os.path.exists(path):
        try:
            os.unlink(path)
        except Exception:
            pass


def cleanup_tasks():
    now = time.time()
    expired = [
        k for k, v in list(TASKS.items())
        if v.status in ("done", "error") and now - v.started_at > TASK_TTL
    ]
    for k in expired:
        _cleanup_output(TASKS[k].output_path)
        TASKS.pop(k, None)
    finished = sorted(
        [k for k, v in list(TASKS.items()) if v.status in ("done", "error")],
        key=lambda k: TASKS[k].started_at,
    )
    overflow = max(0, len(finished) - max(0, MAX_TASKS - sum(1 for v in TASKS.values() if v.status not in ("done", "error"))))
    for k in finished[:overflow]:
        if k in TASKS:
            _cleanup_output(TASKS[k].output_path)
            TASKS.pop(k, None)


def clear_all_tasks():
    for k, v in list(TASKS.items()):
        _cleanup_output(v.output_path)
    TASKS.clear()


def _check_task(task_id, sid):
    if task_id not in TASKS:
        raise HTTPException(404, "Задача не найдена")
    task = TASKS[task_id]
    if task.sid and sid != task.sid:
        raise HTTPException(403, "Нет доступа")
    return task


def _acquire_task_slot(sid: str) -> None:
    cleanup_tasks()
    for v in TASKS.values():
        if v.sid == sid and v.status not in ("done", "error"):
            v.cancelled = True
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


async def translate_parsed(parsed, ext, target_lang, output_format, task, offset, grand_total, bilingual, glossary):
    engine = task.engine
    max_chars = MAX_CHARS.get(ext, 42)
    rows = []
    log.info("Start: engine=%s target=%s ext=%s items=%d", engine, target_lang, ext, len(parsed))

    batch_size = GIGACHAT_BATCH_SIZE if engine == "gigachat" else (YANDEX_BATCH_SIZE if engine == "yandexgpt" else GIGACHAT_BATCH_SIZE)
    batch_sem = asyncio.Semaphore(BATCH_CONCURRENCY)

    async def run_batch(chunk_originals, uid_list, uid_to_tr):
        if task.cancelled:
            raise TaskCancelled()
        if engine == "yandexgpt":
            res = await translate_yandexgpt_batch(chunk_originals, target_lang, None, glossary)
        elif engine == "gigachat":
            res = await translate_gigachat_batch(chunk_originals, target_lang, None, glossary)
        else:
            base = await translate_yandexgpt_batch(chunk_originals, target_lang, None, glossary)
            if _gigachat_available():
                res = await translate_gigachat_polish_batch(chunk_originals, base, target_lang, glossary)
            else:
                res = base
        for u, tr in zip(uid_list, res):
            uid_to_tr[u] = tr

    if ext == LRC_EXT:
        originals = [_strip_n(it["text"]) for it in parsed]
        uniq_texts: List[str] = []
        text_to_uid: Dict[str, int] = {}
        item_uids: List[int] = []
        skipped = 0
        for orig in originals:
            if not orig.strip() or not re.search(r"[A-Za-zА-Яа-яЁё]", orig):
                item_uids.append(-1)
                skipped += 1
                continue
            if ENABLE_SKIP_TARGET_LANG and is_already_target(orig, target_lang):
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

            async def wrapped(uids):
                nonlocal local_done
                async with batch_sem:
                    chunk = [uniq_texts[u] for u in uids]
                    await run_batch(chunk, uids, uid_to_trans)
                    local_done += sum(uid_weights[u] for u in uids)
                    task.progress = min(grand_total, offset + local_done)
                    task.total = grand_total
                    task.message = f"Переводим LRC: {task.progress} из {task.total}"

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
            rows.append({"index": offset + i, "time": ", ".join(s.strip("[]") for s in ts_strs), "original": originals[i], "translated": translated, "too_long": chk["too_long"], "max_line": chk["max_line"], "warnings": chk["warnings"], "cps": round(cps, 1), "cps_flag": "fast" if cps > CPS_MAX else ("slow" if cps < CPS_MIN else None), "cps_before": None, "cps_after": round(cps, 1), "untranslated": detect_untranslated(translated, target_lang), "fallback": item.get("_fallback", False), "duplicate": False, "is_literal_dup": False, "is_consecutive_dup": False, "is_translation_dup": False, "retimed": False, "glossary_applied": gloss_applied})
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
    skipped = 0
    for i, p in enumerate(protected):
        if not originals[i].strip() or not re.search(r"[A-Za-zА-Яа-яЁё]", originals[i]):
            event_uids.append(-1)
            skipped += 1
            continue
        if ENABLE_SKIP_TARGET_LANG and is_already_target(originals[i], target_lang):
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

        async def wrapped_sub(uids):
            nonlocal local_done
            if task.cancelled:
                raise TaskCancelled()
            async with batch_sem:
                chunk = [uniq_texts[u] for u in uids]
                await run_batch(chunk, uids, uid_to_trans)
                local_done += sum(uid_weights[u] for u in uids)
                task.progress = min(grand_total, offset + local_done)
                task.total = grand_total
                task.message = f"Переводим: {task.progress} из {task.total}"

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

    for ev in events:
        clean = strip_ass_tags(_strip_n(ev.text))
        ev_start, ev_end = _ensure_td(ev.start), _ensure_td(ev.end)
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
        clean_t = strip_ass_tags(_strip_n(ev.text))
        ev_start, ev_end = _ensure_td(ev.start), _ensure_td(ev.end)
        dur_ms = (ev_end - ev_start).total_seconds() * 1000
        cps = calculate_cps(clean_t, dur_ms)
        chk = check_line(clean_t, max_chars)
        rti = retimed_info.get(id(ev))
        gloss_applied = bool(glossary) and any(s.lower() in originals[i].lower() and t.lower() in clean_t.lower() for s, t in (glossary or {}).items())
        rows.append({"index": offset + i, "time": f"{_fmt_td(ev_start)} → {_fmt_td(ev_end)}", "original": originals[i], "translated": clean_t, "too_long": chk["too_long"], "max_line": chk["max_line"], "warnings": chk["warnings"], "cps": round(cps, 1), "cps_flag": "fast" if cps > CPS_MAX else ("slow" if cps < CPS_MIN else None), "cps_before": rti[0] if rti else None, "cps_after": rti[1] if rti else round(cps, 1), "untranslated": detect_untranslated(clean_t, target_lang), "fallback": getattr(ev, "_fallback", False), "duplicate": False, "is_literal_dup": False, "is_consecutive_dup": False, "is_translation_dup": False, "retimed": rti is not None, "glossary_applied": gloss_applied, "duration_ms": round(dur_ms)})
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
    untr = [r for r in rows if r.get("untranslated")]
    if untr:
        lines.append(f"── НЕПЕРЕВЕДЁННЫЕ: {len(untr)} ──")
        for r in untr[:10]:
            lines.append(f"  #{r['index']+1}: {r['translated'][:60]}")
        lines.append("")
    fb = [r for r in rows if r.get("fallback")]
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
    issue_idx = {r["index"] for r in rows if r.get("too_long") or r.get("untranslated") or r.get("fallback") or r.get("duplicate")}
    total = len(issue_idx) + (0 if task.styles_preserved else 1)
    lines.append("✓ Проблем нет" if total == 0 else f"⚠ Проблем: {total}")
    lines.append("=" * 60)
    return "\n".join(lines)


def build_qc_html(task: Task) -> str:
    esc = lambda value: html_lib.escape(str(value if value is not None else ""))
    rows = task.structured
    cps = task.cps_stats or {}
    enc = task.encoding_info or {}
    issues = []
    for k in ("same_translation_diff_origin", "consecutive_duplicates", "untranslated_literal"):
        if cps.get(k):
            issues.append(f"{esc(k)}: {esc(cps[k])}")
    if not task.styles_preserved:
        issues.append(f"Потеряно тегов ASS: {task.tags_before - task.tags_after}")
    if task.retimed:
        issues.append(f"Retimed: {task.retimed}")
    fb_count = sum(1 for r in rows if r.get("fallback"))
    if fb_count:
        issues.append(f"Сбой движка: {fb_count}")
    rows_html = []
    for r in rows:
        cls = "row-fast" if r.get("cps_flag") == "fast" else ("row-fallback" if r.get("fallback") else ("row-dup" if r.get("is_literal_dup") else ("row-untr" if r.get("untranslated") else "")))
        flags = []
        if r.get("retimed"):
            flags.append(f"<span class='b b-r'>retimed {esc(r.get('cps_before'))} → {esc(r.get('cps_after'))}</span>")
        if r.get("cps_flag") == "fast":
            flags.append(f"<span class='b b-r'>CPS {esc(r['cps'])}</span>")
        if r.get("fallback"):
            flags.append("<span class='b b-p'>сбой</span>")
        if r.get("is_literal_dup"):
            flags.append("<span class='b b-y'>не переведено</span>")
        rows_html.append(f"<tr class='{cls}'><td>{esc(r['index']+1)}</td><td class='ts'>{esc(r['time'])}</td><td>{esc(r['original'][:200])}</td><td>{esc(r['translated'][:200])}<br>{' '.join(flags)}</td></tr>")
    return f"""<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8"><title>QC — {esc(task.filename)}</title>
<style>body{{font-family:-apple-system,sans-serif;background:#f7f8fb;padding:20px;color:#0f172a;max-width:1200px;margin:0 auto}}.summary,.issues{{background:#fff;border-radius:12px;padding:16px;margin-bottom:16px}}table{{width:100%;border-collapse:collapse;background:#fff}}th,td{{padding:8px 10px;border-bottom:1px solid #e2e8f0;text-align:left}}.ts{{font-family:monospace;font-size:11px}}.row-fast{{background:#fef2f2}}.row-fallback{{background:#e0e7ff}}.row-dup{{background:#fef3c7}}.row-untr{{background:#fce7f3}}.b{{display:inline-block;padding:1px 6px;border-radius:4px;font-size:10px;margin-right:4px}}</style></head><body>
<h1>QC: {esc(task.filename)}</h1>
<div class="summary">Движок: <b>{esc(task.engine)}</b> · Формат: {esc(task.ext)} · Реплик: {len(rows)} · Сбой движка: {fb_count} · Кодировка: {esc(enc.get('encoding', '?'))}</div>
{f"<div class='issues'>{'<br>'.join(issues)}</div>" if issues else ""}
<table><thead><tr><th>#</th><th>Тайм-код</th><th>Оригинал</th><th>Перевод</th></tr></thead><tbody>{''.join(rows_html)}</tbody></table></body></html>"""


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
        task.glossary = user_glossary
        task.status = "translating"
        task.translation_started_at = time.time()
        task.message = "Переводим…"
        outputs, all_rows = [], []
        offset = 0
        file_ranges = []
        for name, ext, parsed in parsed_all:
            if task.cancelled:
                raise TaskCancelled()
            file_start = offset
            out_text, rows, _ = await translate_parsed(parsed, ext, target_lang, output_format, task, offset, grand_total, bilingual, user_glossary or None)
            outputs.append((name, ext, out_text))
            all_rows.extend(rows)
            offset += len(rows)
            file_ranges.append((name, file_start, offset))
        task.file_ranges = file_ranges
        single_ext = parsed_all[0][1] if len(parsed_all) == 1 else ""
        ass_issues = validate_ass_sections(outputs[0][2]) if single_ext in (".ass", ".ssa") and outputs else []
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
        task.progress = grand_total
        task.status = "done"
        task.message = "Готово" + (f" (ошибок: {len(failed)})" if failed else "")
        log.info("Done %s: engine=%s retimed=%d fallback=%d lines=%d", task_id, engine, task.retimed, task.cps_stats["fallback_count"], len(all_rows))
    except TaskCancelled:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
        if task.trial_consumed:
            task.trial_consumed = False
            await asyncio.to_thread(_refund_trial_both, task.sid, task.client_ip)
        task.status = "error"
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
            await asyncio.to_thread(_refund_trial_both, task.sid, task.client_ip)
        task.status = "error"
        task.error = str(e)
        task.message = f"Ошибка: {e}"
        log.exception("Batch %s failed", task_id)


def _check_yookassa_ip(request) -> bool:
    candidates = [request.client.host if request.client else "", _resolve_client_ip(request)]
    for candidate in candidates:
        try:
            ip = ipaddress.ip_address(candidate or "")
        except ValueError:
            continue
        if any(ip in net for net in YOOKASSA_ALLOWED_NETS):
            return True
    return False


def _insert_payment_row(
    payment_id: str,
    session_id: str,
    status: str,
    confirmation_url: str = "",
    email: str = "",
) -> None:
    now = datetime.now().isoformat()
    with get_db() as conn:
        conn.execute(
            """INSERT INTO payments (payment_id, session_id, status, amount, confirmation_url, email, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(payment_id) DO UPDATE SET status=excluded.status,
                   confirmation_url=CASE WHEN excluded.confirmation_url != '' THEN excluded.confirmation_url ELSE payments.confirmation_url END,
                   email=CASE WHEN excluded.email != '' THEN excluded.email ELSE payments.email END,
                   updated_at=excluded.updated_at""",
            (payment_id, session_id, status, PRICE_RUB, confirmation_url or "", email or "", now, now),
        )


def _fetch_payment_row(pid: str):
    with get_db() as conn:
        row = conn.execute("SELECT * FROM payments WHERE payment_id = ?", (pid,)).fetchone()
    return dict(row) if row else None


def _pending_payment_rows(session_id: str, limit: int = 5) -> List[dict]:
    cutoff = (datetime.now() - timedelta(hours=24)).isoformat()
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM payments WHERE status='pending' AND session_id=? AND julianday(created_at) > julianday(?) ORDER BY created_at DESC LIMIT ?",
            (session_id, cutoff, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def _pending_payment_ids(session_id: str) -> List[str]:
    return [r["payment_id"] for r in _pending_payment_rows(session_id, 5)]


def _recent_payment_ids(session_id: str, limit: int = 8) -> List[str]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT payment_id FROM payments WHERE session_id=? ORDER BY created_at DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
    return [r["payment_id"] for r in rows]


def _find_session_by_email(email_clean: str):
    now = datetime.now().isoformat()
    with get_db() as conn:
        row = conn.execute(
            "SELECT session_id FROM users WHERE email = ? AND julianday(unlimited_until) > julianday(?) ORDER BY unlimited_until DESC LIMIT 1",
            (email_clean, now),
        ).fetchone()
    return dict(row) if row else None


def _update_payment_status(pid: str, status: str) -> None:
    with get_db() as conn:
        conn.execute(
            "UPDATE payments SET status=?, updated_at=? WHERE payment_id=?",
            (status, datetime.now().isoformat(), pid),
        )


def _mark_payment_succeeded(pid: str) -> None:
    _update_payment_status(pid, "succeeded")


def _save_user_email(session_id: str, email: str) -> None:
    if not email:
        return
    today = datetime.now().date().isoformat()
    with get_db() as conn:
        conn.execute(
            """INSERT INTO users (session_id, email, files_today, day, free_trials_used)
               VALUES (?, ?, 0, ?, 0)
               ON CONFLICT(session_id) DO UPDATE SET email=excluded.email""",
            (session_id, email, today),
        )
    _invalidate_user(session_id)


async def _verify_payment(pid: str):
    try:
        return await asyncio.wait_for(asyncio.to_thread(Payment.find_one, pid), timeout=25.0)
    except Exception as e:
        log.warning("Payment.find_one failed (%s): %s", pid, _format_exception_brief(e))
        return None


def _payment_metadata_sid(real) -> str:
    meta = getattr(real, "metadata", None)
    if isinstance(meta, dict):
        value = meta.get("session_id")
        return str(value).strip() if value else ""
    return ""


def _validate_paid_payment(real) -> Tuple[bool, str]:
    if not real or getattr(real, "status", None) != "succeeded":
        return False, "Статус платежа ещё не succeeded"
    if getattr(real, "paid", True) is False:
        return False, "Платёж отмечен как неоплаченный"
    real_amount = getattr(getattr(real, "amount", None), "value", None)
    real_currency = getattr(getattr(real, "amount", None), "currency", None)
    try:
        if real_amount is None or Decimal(str(real_amount)) != Decimal(PRICE_RUB):
            return False, f"Неверная сумма платежа: {real_amount} (ожидалась {PRICE_RUB})"
    except (InvalidOperation, ValueError):
        return False, f"Некорректная сумма платежа: {real_amount}"
    if real_currency != "RUB":
        return False, f"Неверная валюта: {real_currency}"
    return True, ""


def _public_base_url(request: Request) -> str:
    if BASE_URL and "localhost" not in BASE_URL and "127.0.0.1" not in BASE_URL and BASE_URL.startswith(("http://", "https://")):
        return BASE_URL.rstrip("/")
    proto = request.headers.get("x-forwarded-proto", request.url.scheme or "https").split(",")[0].strip().lower()
    if proto not in ("http", "https"):
        proto = "https"
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    if host and re.fullmatch(r"[A-Za-z0-9.:\-\[\]]+", host) and "localhost" not in host:
        return f"{proto}://{host}".rstrip("/")
    return BASE_URL.rstrip("/")


def _format_exception_brief(exc: Exception) -> str:
    text = ""
    if isinstance(exc, ApiError):
        err = getattr(exc, "error", None)
        content = getattr(exc, "content", None) or {}
        description = getattr(err, "description", None) or (content.get("description") if isinstance(content, dict) else None)
        code = getattr(err, "code", None) or (content.get("code") if isinstance(content, dict) else None)
        parameter = getattr(err, "parameter", None) or (content.get("parameter") if isinstance(content, dict) else None)
        pieces = [str(x) for x in (code, description, parameter) if x]
        text = ": ".join(pieces) if pieces else str(exc)
    else:
        text = str(exc) or exc.__class__.__name__
    text = " ".join(str(text).split())
    return text[:450]


def _yookassa_error_info(exc: Exception) -> Tuple[int, str, str]:
    brief = _format_exception_brief(exc)
    if isinstance(exc, UnauthorizedError):
        return 502, "ЮKassa не приняла ключи магазина (401). Проверьте YOOKASSA_SHOP_ID и YOOKASSA_SECRET_KEY в Amvera и убедитесь, что shop_id и ключ из одного магазина и одного режима (test/live).", "config"
    if isinstance(exc, ForbiddenError):
        return 502, f"Недостаточно прав у ключа ЮKassa (403): {brief}. Проверьте настройки магазина и онлайн-кассу.", "config"
    if isinstance(exc, TooManyRequestsError):
        return 429, "ЮKassa временно ограничила частоту запросов. Повторите через 20–30 секунд.", "retry_later"
    if isinstance(exc, BadRequestError):
        return 400, f"ЮKassa отклонила платёж: {brief}", "check_payment"
    if isinstance(exc, (ValueError, TypeError)):
        return 400, f"Ошибка параметров платежа: {brief}", "email_required"
    if isinstance(exc, ApiError):
        return 502, f"Ошибка API ЮKassa: {brief}", "retry_later"
    return 502, f"Не удалось получить ответ ЮKassa: {brief}", "retry_later"


@app.get("/health")
async def health():
    secret_mode = "test" if SECRET_KEY.startswith("test_") else ("live" if SECRET_KEY.startswith("live_") else "unknown")
    return {
        "status": "ok",
        "time": datetime.now().isoformat(),
        "payments": PAYMENTS_ENABLED,
        "payment_config": {
            "shop_id_set": bool(SHOP_ID),
            "secret_mode": secret_mode,
            "receipt_enabled": YOOKASSA_RECEIPT,
            "webhook_secret_set": bool(YOOKASSA_WEBHOOK_SECRET),
            "ip_check": YOOKASSA_IP_CHECK,
        },
        "engines": {"yandexgpt": bool(yandexgpt_client), "gigachat": bool(cloudru_client)},
        "video_module_installed": importlib.util.find_spec("media_processing") is not None,
        "model": YC_MODEL,
        "batch": YANDEX_BATCH_SIZE,
        "concurrency": YANDEX_CONCURRENCY,
        "breakers": {"yandex": _breaker_yandex.is_open(), "gigachat": _breaker_gigachat.is_open(), "hybrid": _breaker_hybrid.is_open()},
        "tasks": {"total": len(TASKS), "active": sum(1 for v in TASKS.values() if v.status not in ("done", "error"))},
    }


@app.get("/robots.txt", response_class=PlainTextResponse, include_in_schema=False)
async def robots_txt():
    return "\n".join(["User-agent: *", "Disallow: /health", "Disallow: /progress/", "Disallow: /download/", "Disallow: /download-with-edits/", "Disallow: /download-original/", "Disallow: /preview/", "Disallow: /yookassa-webhook", "Disallow: /qc-report/", "Disallow: /cancel/", "", f"Sitemap: {BASE_URL}/sitemap.xml"])


@app.get("/sitemap.xml", include_in_schema=False)
async def sitemap_xml():
    today = datetime.now().date().isoformat()
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">', f'<url><loc>{xml_escape(BASE_URL)}/</loc><lastmod>{today}</lastmod><priority>1.0</priority></url>']
    for p in SEO_PAGES.values():
        parts.append(f'<url><loc>{xml_escape(BASE_URL + p["path"])}</loc><lastmod>{today}</lastmod><priority>0.8</priority></url>')
    parts.append('</urlset>')
    return Response(content="\n".join(parts), media_type="application/xml")


def _valid_session_id(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_\-]{16,128}", value))


def _cookie_secure(request: Optional[Request] = None) -> bool:
    if IS_HTTPS:
        return True
    if request is not None:
        proto = request.headers.get("x-forwarded-proto", request.url.scheme or "").split(",")[0].strip().lower()
        return proto == "https"
    return False


def ensure_sid(response, sid, request: Optional[Request] = None):
    if _valid_session_id(sid):
        return sid
    new_sid = uuid.uuid4().hex
    response.set_cookie("sid", new_sid, max_age=60 * 60 * 24 * 365, httponly=True, samesite="lax", secure=_cookie_secure(request))
    return new_sid


@app.get("/", response_class=HTMLResponse)
async def index(request: Request, response: Response, sid: Optional[str] = Cookie(None)):
    sid = ensure_sid(response, sid, request)
    user = await aget_user(sid) or await aget_or_create_user(sid)
    return _render("index.html", request, { "languages": LANGUAGES, "engines": ENGINES, "unlimited": await ais_unlimited(sid), "free_trials_used": user["free_trials_used"], "free_trials_total": FREE_TRIALS, "trials_left": max(0, FREE_TRIALS - user["free_trials_used"]), "canonical_url": f"{BASE_URL}/", "max_files": MAX_FILES_PER_REQUEST, "payments_enabled": PAYMENTS_ENABLED, "yandexgpt_available": bool(yandexgpt_client), "gigachat_available": bool(cloudru_client), "unlimited_days": UNLIMITED_DAYS, "price_rub": PRICE_RUB})


@app.get("/info", response_class=HTMLResponse)
async def info_page(request: Request):
    return _render("info.html", request, {"contact_email": CONTACT_EMAIL, "inn": INN})


@app.get("/translate-{fmt}", response_class=HTMLResponse)
async def seo_landing(fmt: str, request: Request, response: Response, sid: Optional[str] = Cookie(None)):
    page = SEO_PAGES.get(fmt)
    if not page:
        raise HTTPException(404)
    sid = ensure_sid(response, sid, request)
    user = await aget_user(sid) or await aget_or_create_user(sid)
    return _render("translate_format.html", request, { "languages": LANGUAGES, "engines": ENGINES, "unlimited": await ais_unlimited(sid), "free_trials_used": user["free_trials_used"], "free_trials_total": FREE_TRIALS, "trials_left": max(0, FREE_TRIALS - user["free_trials_used"]), "canonical_url": BASE_URL + page["path"], "page": page, "seo_pages": SEO_PAGES, "max_files": MAX_FILES_PER_REQUEST, "payments_enabled": PAYMENTS_ENABLED, "yandexgpt_available": bool(yandexgpt_client), "gigachat_available": bool(cloudru_client), "unlimited_days": UNLIMITED_DAYS, "price_rub": PRICE_RUB})


@app.post("/start")
@limiter.limit("20/minute")
async def start(request: Request, response: Response, files: List[UploadFile] = File(...), target_lang: str = Form(...), output_format: str = Form("original"), bilingual: str = Form("0"), engine: str = Form("yandexgpt"), glossary_json: str = Form("{}"), sid: Optional[str] = Cookie(None)):
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > MAX_CONTENT_LENGTH:
        raise HTTPException(413, detail={"message": f"Запрос больше {MAX_CONTENT_LENGTH // (1024*1024)} МБ", "action": "split_files"})
    sid = ensure_sid(response, sid, request)
    if engine not in ENGINES:
        raise HTTPException(400, detail={"message": "Неизвестный движок", "action": "reload"})
    if engine == "yandexgpt" and not yandexgpt_client:
        raise HTTPException(503, detail={"message": "YandexGPT не настроен", "action": "switch_engine"})
    if engine == "gigachat" and not cloudru_client:
        raise HTTPException(503, detail={"message": "GigaChat не настроен", "action": "switch_engine"})
    if engine == "hybrid" and not (yandexgpt_client and cloudru_client):
        raise HTTPException(503, detail={"message": "Гибрид недоступен", "action": "switch_engine"})
    # Если GigaChat в блоке — переключаем на YandexGPT, чтобы не зависать
    if engine in ("gigachat", "hybrid") and not _gigachat_available():
        log.warning("Engine %s requested, but GigaChat unavailable — using yandexgpt", engine)
        engine = "yandexgpt"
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
            raise HTTPException(413, detail={"message": f"{name}: {mb:.1f} МБ, лимит {MAX_FILE_SIZE // (1024*1024)} МБ", "action": "replace_file"})
        total_size += len(raw)
        if total_size > MAX_TOTAL_SIZE:
            raise HTTPException(413, detail={"message": "Суммарно >20 МБ", "action": "split_files"})
        files_data.append((raw, name))

    rough_lines = sum(raw.count(b"\n") for raw, _ in files_data)
    if rough_lines > MAX_INPUT_LINES * 6 * len(files_data):
        raise HTTPException(400, detail={"message": "Слишком много строк. Разбейте файл.", "action": "split_files"})

    _acquire_task_slot(sid)
    client_ip = _resolve_client_ip(request)
    trial_consumed = False
    if not await ais_unlimited(sid):
        trial_consumed = await atry_consume_trial(sid)
        if trial_consumed:
            trial_consumed = await asyncio.to_thread(_try_consume_ip_trial, client_ip)
            if not trial_consumed:
                await atry_refund_trial(sid)
        if not trial_consumed:
            if PAYMENTS_ENABLED:
                raise HTTPException(403, detail={"message": "Бесплатные попытки исчерпаны.", "note": "Файл сохранён.", "action": "pay", "payment_url": "/create-payment"})
            else:
                raise HTTPException(403, detail={"message": "Попытки исчерпаны. Платежи недоступны.", "action": "wait"})

    task_id = uuid.uuid4().hex
    new_task = Task(sid=sid)
    new_task.status = "preparing"
    new_task.message = "Разбираем файл…"
    new_task.client_ip = client_ip
    new_task.trial_consumed = trial_consumed
    if user_glossary:
        new_task.glossary = user_glossary
    TASKS[task_id] = new_task
    _bg = asyncio.create_task(translate_batch(task_id, files_data, target_lang, output_format, is_bilingual, engine))
    _background_tasks.add(_bg)
    _bg.add_done_callback(_background_tasks.discard)
    sid_left = await atrials_left(sid)
    ip_left = ip_trials_left(request)
    trials_left = sid_left if sid_left is None else min(sid_left, ip_left)
    return {"task_id": task_id, "status": "preparing", "message": "Разбираем файл…", "files_count": len(files_data), "total_size_mb": round(total_size / (1024 * 1024), 1), "trials_left": trials_left}


@app.post("/start-video")
@limiter.limit("5/minute")
async def start_video(request: Request, response: Response, file: UploadFile = File(...), target_lang: str = Form(...), output_format: str = Form("original"), bilingual: str = Form("0"), engine: str = Form("yandexgpt"), sid: Optional[str] = Cookie(None)):
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > MAX_VIDEO_SIZE + 5 * 1024 * 1024:
        raise HTTPException(413, detail={"message": "Видео слишком большое", "action": "replace_file"})
    sid = ensure_sid(response, sid, request)
    if engine not in ENGINES:
        raise HTTPException(400, detail={"message": "Неизвестный движок", "action": "reload"})
    if engine == "yandexgpt" and not yandexgpt_client:
        raise HTTPException(503, detail={"message": "YandexGPT не настроен", "action": "switch_engine"})
    if engine == "gigachat" and not cloudru_client:
        raise HTTPException(503, detail={"message": "GigaChat не настроен", "action": "switch_engine"})
    if engine == "hybrid" and not (yandexgpt_client and cloudru_client):
        raise HTTPException(503, detail={"message": "Гибрид недоступен", "action": "switch_engine"})
    if engine in ("gigachat", "hybrid") and not _gigachat_available():
        log.warning("Video engine %s requested, but GigaChat unavailable — using yandexgpt", engine)
        engine = "yandexgpt"
    name = sanitize_filename(file.filename or "")
    ext = "." + name.rsplit(".", 1)[-1].lower()
    if ext not in VIDEO_AUDIO_EXTS:
        raise HTTPException(400, detail={"message": f"{name}: нужен видео/аудио", "action": "replace_file"})
    raw = await file.read()
    if not raw:
        raise HTTPException(400, detail={"message": "Пустой файл", "action": "replace_file"})
    if len(raw) > MAX_VIDEO_SIZE:
        raise HTTPException(413, detail={"message": f"{name}: больше {MAX_VIDEO_SIZE // (1024*1024)} МБ", "action": "replace_file"})
    try:
        from media_processing import video_to_srt
    except ImportError:
        raise HTTPException(503, detail={"message": "Видеообработка не установлена: добавьте media_processing.py и его зависимости в проект Amvera.", "action": "replace_file"})
    try:
        srt_bytes, info = await video_to_srt(raw, name, target_lang)
    except Exception as e:
        raise HTTPException(400, detail={"message": f"Распознавание: {e}", "action": "replace_file"})
    _acquire_task_slot(sid)
    client_ip = _resolve_client_ip(request)
    trial_consumed = False
    if not await ais_unlimited(sid):
        trial_consumed = await atry_consume_trial(sid)
        if trial_consumed:
            trial_consumed = await asyncio.to_thread(_try_consume_ip_trial, client_ip)
            if not trial_consumed:
                await atry_refund_trial(sid)
        if not trial_consumed:
            if PAYMENTS_ENABLED:
                raise HTTPException(403, detail={"message": "Попытки исчерпаны.", "note": "Файл сохранён.", "action": "pay", "payment_url": "/create-payment"})
            else:
                raise HTTPException(403, detail={"message": "Попытки исчерпаны.", "action": "wait"})
    task_id = uuid.uuid4().hex
    base = name.rsplit(".", 1)[0]
    files_data = [(srt_bytes, f"{base}.srt")]
    new_task = Task(sid=sid)
    new_task.status = "preparing"
    new_task.message = "Разбираем файл…"
    new_task.client_ip = client_ip
    new_task.trial_consumed = trial_consumed
    TASKS[task_id] = new_task
    _bg = asyncio.create_task(translate_batch(task_id, files_data, target_lang, output_format, bilingual in ("1", "true", "on"), engine))
    _background_tasks.add(_bg)
    _bg.add_done_callback(_background_tasks.discard)
    sid_left = await atrials_left(sid)
    ip_left = ip_trials_left(request)
    trials_left = sid_left if sid_left is None else min(sid_left, ip_left)
    return {"task_id": task_id, "source": "whisper", "info": info, "status": "preparing", "message": "Распознано…", "trials_left": trials_left}


@app.get("/progress/{task_id}")
async def progress(task_id: str, request: Request, sid: Optional[str] = Cookie(None)):
    task = _check_task(task_id, sid)

    async def stream():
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
            if trials_cached is None or now - last_user_check >= 2.0:
                _sid_left = await atrials_left(sid)
                _ip_left = ip_trials_left(request)
                trials_cached = _sid_left if _sid_left is None else min(_sid_left, _ip_left)
                last_user_check = now
            cur = (task.progress, task.total, task.status, task.message, task.error, trials_cached)
            if cur != last_sent:
                last_sent = cur
                payload = {
                    "type": "update", "status": task.status, "progress": task.progress,
                    "total": task.total, "message": task.message, "error": task.error,
                    "eta": task.get_eta_smart(), "current_file": _current_file_name(task),
                    "trials_left": trials_cached,
                    "rows_done": task.structured_total or len(task.structured),
                }
                yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
            if task.status in ("done", "error"):
                break
            await asyncio.sleep(0.4)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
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
            packet_report.append({"name": n, "lines": e - s, "issues": sum(1 for r in task.structured if s <= r["index"] < e and (r.get("too_long") or r.get("untranslated") or r.get("fallback") or r.get("duplicate")))})
    return {"task_id": task_id, "ext": task.ext, "bilingual": task.bilingual, "engine": task.engine, "filename": task.filename, "has_original": bool(task.original_bytes), "editable": task.parsed_raw is not None and task.status == "done", "status": task.status, "rows": task.structured[:3000], "rows_total": task.structured_total or len(task.structured), "stats": {"total": len(task.structured), "warnings": sum(1 for r in task.structured if r.get("too_long")), "tags_before": task.tags_before, "tags_after": task.tags_after, "styles_preserved": task.styles_preserved, "lrc_precision": task.ext == LRC_EXT, "cps": task.cps_stats, "glossary": task.glossary, "encoding": task.encoding_info, "packet_report": packet_report}}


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
    return StreamingResponse(io.BytesIO(report.encode("utf-8")), media_type="text/plain", headers={"Content-Disposition": _cd_header(f"QC_{base}.txt")})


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
    if not task.original_bytes:
        raise HTTPException(404, "Оригинал недоступен")
    return StreamingResponse(io.BytesIO(task.original_bytes), media_type="application/octet-stream", headers={"Content-Disposition": _cd_header(task.original_filename)})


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
        out_bytes = await asyncio.to_thread(_read_output, task)
        return StreamingResponse(io.BytesIO(out_bytes), media_type="application/octet-stream", headers={"Content-Disposition": _cd_header(task.filename)})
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


async def _extract_payment_contacts(request: Request, email: str, phone: str) -> Tuple[str, str]:
    email = (email or "").strip().lower()
    phone = (phone or "").strip()
    ctype = request.headers.get("content-type", "").lower()
    body = {}
    if "application/json" in ctype:
        try:
            parsed = await request.json()
            if isinstance(parsed, dict):
                body = parsed
        except Exception:
            body = {}
    if not email and not phone and ("form" in ctype or "multipart" in ctype):
        try:
            form = await request.form()
            body = dict(form)
        except Exception:
            body = {}
    query = request.query_params
    email = email or str(
        body.get("email") or body.get("customer_email") or body.get("user_email") or body.get("contact_email") or body.get("email_address")
        or query.get("email") or query.get("customer_email") or ""
    ).strip().lower()
    phone = phone or str(
        body.get("phone") or body.get("customer_phone") or body.get("phone_number") or body.get("tel")
        or query.get("phone") or ""
    ).strip()
    return email, phone


def _normalize_phone(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return ""
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    elif len(digits) == 10:
        digits = "7" + digits
    normalized = "+" + digits
    return normalized if re.fullmatch(r"\+[1-9]\d{7,14}", normalized) else ""


def _validate_payment_contacts(email_raw: str, phone_raw: str) -> Tuple[str, str, Optional[str]]:
    email = (email_raw or "").strip().lower()
    phone_input = (phone_raw or "").strip()
    phone = _normalize_phone(phone_input)
    if email and (len(email) > 254 or not _EMAIL_RE.fullmatch(email) or ".." in email.split("@")[0] or ".." in email.split("@")[-1]):
        return "", "", "Некорректный email для чека. Проверьте адрес, например name@example.com."
    if phone_input and not phone:
        return "", "", "Некорректный телефон. Укажите номер в формате +79991234567 или оставьте поле пустым и заполните email."
    if not email and not phone:
        return "", "", "Укажите email или телефон — без контакта ЮKassa не может сформировать фискальный чек."
    return email, phone, None


def _set_payment_cookies(response: Response, sid: str, payment_id: str, request: Optional[Request] = None) -> None:
    secure = _cookie_secure(request)
    response.set_cookie("sid", sid, max_age=60 * 60 * 24 * 365, httponly=True, samesite="lax", secure=secure)
    response.set_cookie("last_payment_id", payment_id, max_age=60 * 60 * 24 * 30, httponly=True, samesite="lax", secure=secure)


def _payment_success_json(pid: str, confirmation_url: str, reused: bool = False) -> dict:
    return {
        "confirmation_url": confirmation_url,
        "confirmationUrl": confirmation_url,
        "payment_url": confirmation_url,
        "url": confirmation_url,
        "payment_id": pid,
        "status": "pending",
        "reused": reused,
    }


def _build_yookassa_payload(sid: str, email: str, phone: str, base_url: str) -> dict:
    # Re-check immediately before Payment.create: empty receipt must never reach SDK.
    if YOOKASSA_RECEIPT and not email and not phone:
        raise ValueError("Both email and phone values are empty in receipt: contact validation failed")
    payload = {
        "amount": {"value": PRICE_RUB, "currency": "RUB"},
        "confirmation": {"type": "redirect", "return_url": f"{base_url}/payment-success"},
        "capture": True,
        "description": f"Подписка на {UNLIMITED_DAYS} дней"[:128],
        "metadata": {"session_id": sid},
    }
    if YOOKASSA_RECEIPT:
        customer = {}
        if email:
            customer["email"] = email
        if phone:
            customer["phone"] = phone
        item = {
            "description": f"Подписка на сервис на {UNLIMITED_DAYS} дней"[:128],
            "quantity": "1.00",
            "amount": {"value": PRICE_RUB, "currency": "RUB"},
            "vat_code": YOOKASSA_VAT_CODE,
            "payment_mode": YOOKASSA_PAYMENT_MODE,
            "payment_subject": YOOKASSA_PAYMENT_SUBJECT,
        }
        receipt = {"customer": customer, "items": [item]}
        if YOOKASSA_TAX_SYSTEM_CODE:
            try:
                receipt["tax_system_code"] = int(YOOKASSA_TAX_SYSTEM_CODE)
            except ValueError:
                log.warning("Ignoring non-integer YOOKASSA_TAX_SYSTEM_CODE")
        payload["receipt"] = receipt
    return payload


@app.post("/create-payment")
@limiter.limit("8/minute")
async def create_payment(
    request: Request,
    response: Response,
    email: str = Form(""),
    phone: str = Form(""),
    sid: Optional[str] = Cookie(None),
):
    if not PAYMENTS_ENABLED:
        raise HTTPException(503, detail={"message": "Платежи не настроены: добавьте YOOKASSA_SHOP_ID и YOOKASSA_SECRET_KEY в раздел «Переменные» Amvera и перезапустите приложение.", "action": "config"})

    email_raw, phone_raw = await _extract_payment_contacts(request, email, phone)
    email_clean, phone_clean, contact_error = _validate_payment_contacts(email_raw, phone_raw)
    if contact_error:
        log.info("create-payment rejected contact: email_set=%s phone_set=%s reason=%s", bool(email_raw), bool(phone_raw), contact_error)
        raise HTTPException(400, detail={"message": contact_error, "action": "email_required"})

    sid = ensure_sid(response, sid, request)
    if email_clean:
        await asyncio.to_thread(_save_user_email, sid, email_clean)
    if await ais_unlimited(sid):
        raise HTTPException(400, detail={"message": "Подписка уже активна — повторная оплата не нужна.", "action": "already_paid"})

    now = time.time()
    async with _payment_lock_obj:
        if _payment_locks.get(sid, 0) > now:
            raise HTTPException(429, detail={"message": "Платёж уже создаётся. Подождите несколько секунд и нажмите кнопку ещё раз.", "action": "retry_later"})
        _payment_locks[sid] = now + _PAYMENT_LOCK_TTL

    try:
        # Never trap a user behind an unfinished payment: verify and reuse a live link or cancel stale local state.
        pending_rows = await asyncio.to_thread(_pending_payment_rows, sid, 5)
        for row in pending_rows:
            pid = row["payment_id"]
            real = await _verify_payment(pid)
            if real is None:
                # Do not create duplicates while YooKassa status is unreachable.
                raise HTTPException(503, detail={"message": "Не удалось проверить предыдущий незавершённый платёж в ЮKassa. Повторите через 30 секунд — старый платёж не будет дублирован.", "action": "retry_later"})
            state = getattr(real, "status", "")
            if state == "succeeded":
                ok, _ = _validate_paid_payment(real)
                if ok:
                    target_sid = _payment_metadata_sid(real) or row["session_id"]
                    await aactivate_unlimited(target_sid)
                    await asyncio.to_thread(_update_payment_status, pid, "succeeded")
                    _set_payment_cookies(response, target_sid, pid, request)
                    raise HTTPException(400, detail={"message": "Оплата уже прошла — подписка активирована. Страница обновится автоматически.", "action": "already_paid"})
            elif state == "pending":
                confirmation_url = getattr(getattr(real, "confirmation", None), "confirmation_url", None) or row.get("confirmation_url")
                if confirmation_url:
                    await asyncio.to_thread(_insert_payment_row, pid, sid, "pending", confirmation_url, email_clean)
                    _set_payment_cookies(response, sid, pid, request)
                    log.info("Reusing pending payment %s for session %s", pid, sid)
                    return _payment_success_json(pid, confirmation_url, reused=True)
            else:
                await asyncio.to_thread(_update_payment_status, pid, state or "canceled")

        base_url = _public_base_url(request)
        payload = _build_yookassa_payload(sid, email_clean, phone_clean, base_url)
        idempotence_key = f"sub-{uuid.uuid4().hex}"
        log.info(
            "create-payment: session=%s email_set=%s phone_set=%s receipt=%s return_base=%s",
            sid, bool(email_clean), bool(phone_clean), YOOKASSA_RECEIPT, base_url,
        )
        try:
            payment = await asyncio.wait_for(
                asyncio.to_thread(Payment.create, payload, idempotence_key),
                timeout=45.0,
            )
        except asyncio.TimeoutError as exc:
            log.error("Payment.create timed out after 45s for session %s", sid)
            raise HTTPException(502, detail={"message": "ЮKassa не ответила за 45 секунд. Подождите минуту перед повтором — платёж не списывается автоматически.", "action": "retry_later"})
        except HTTPException:
            raise
        except Exception as exc:
            status_code, message, action = _yookassa_error_info(exc)
            log.exception("Payment.create failed for session %s (http=%s): %s", sid, status_code, message)
            raise HTTPException(status_code, detail={"message": message, "action": action})

        confirmation_url = getattr(getattr(payment, "confirmation", None), "confirmation_url", None)
        if not getattr(payment, "id", None) or not confirmation_url:
            raise HTTPException(502, detail={"message": "ЮKassa вернула ответ без ссылки на оплату. Проверьте логи приложения.", "action": "config"})

        await asyncio.to_thread(_insert_payment_row, payment.id, sid, payment.status or "pending", confirmation_url, email_clean)
        _set_payment_cookies(response, sid, payment.id, request)
        log.info("Payment created: id=%s status=%s session=%s", payment.id, payment.status, sid)
        return _payment_success_json(payment.id, confirmation_url, reused=False)
    finally:
        _payment_locks.pop(sid, None)


async def _handle_yookassa_webhook(token: Optional[str], request: Request) -> dict:
    if not PAYMENTS_ENABLED:
        raise HTTPException(503, detail="Payments not configured")
    if YOOKASSA_IP_CHECK and not _check_yookassa_ip(request):
        log.warning("Webhook rejected by IP check; peer=%s resolved=%s", request.client.host if request.client else None, _resolve_client_ip(request))
        raise HTTPException(403, detail="IP not allowed")
    if YOOKASSA_WEBHOOK_SECRET:
        provided = token or request.query_params.get("token") or request.headers.get("x-webhook-token") or ""
        if not compare_digest(provided, YOOKASSA_WEBHOOK_SECRET):
            raise HTTPException(403, detail="Invalid webhook token")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, detail="Invalid JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, detail="Invalid payload")

    event = body.get("event")
    obj = body.get("object") if isinstance(body.get("object"), dict) else {}
    if event not in ("payment.succeeded", "payment.canceled"):
        return {"status": "ignored"}

    pid = str(obj.get("id") or "").strip()
    if not pid or len(pid) > 128:
        raise HTTPException(400, detail="Payment id missing")

    real = await _verify_payment(pid)
    if real is None:
        # Non-200 asks YooKassa to retry instead of silently losing a paid subscription.
        raise HTTPException(503, detail="Cannot verify payment with YooKassa right now")

    if event == "payment.canceled" or getattr(real, "status", None) == "canceled":
        meta_sid = _payment_metadata_sid(real) or str(obj.get("metadata", {}).get("session_id", "")) if isinstance(obj.get("metadata"), dict) else _payment_metadata_sid(real)
        row = await asyncio.to_thread(_fetch_payment_row, pid)
        if meta_sid:
            await asyncio.to_thread(_insert_payment_row, pid, row["session_id"] if row else meta_sid, "canceled")
        await asyncio.to_thread(_update_payment_status, pid, "canceled")
        return {"status": "ok"}

    if event != "payment.succeeded":
        return {"status": "ignored"}

    ok, reason = _validate_paid_payment(real)
    if not ok:
        log.error("Webhook payment validation failed for %s: %s", pid, reason)
        raise HTTPException(400, detail=reason)

    row = await asyncio.to_thread(_fetch_payment_row, pid)
    meta_sid = _payment_metadata_sid(real)
    sid = meta_sid or (row["session_id"] if row else "")
    if not _valid_session_id(sid):
        log.error("Webhook payment %s has invalid/missing session_id metadata: %r", pid, meta_sid)
        raise HTTPException(400, detail="session_id metadata missing")
    if meta_sid and row and meta_sid != row["session_id"]:
        log.error("Webhook metadata mismatch for %s: metadata=%s db=%s", pid, meta_sid, row["session_id"])
        raise HTTPException(400, detail="Metadata mismatch")

    await aactivate_unlimited(sid)
    await asyncio.to_thread(_update_payment_status, pid, "succeeded")
    log.info("Webhook confirmed payment %s for session %s", pid, sid)
    return {"status": "ok"}


@app.post("/yookassa-webhook")
async def yookassa_webhook_root(request: Request):
    return await _handle_yookassa_webhook(None, request)


@app.post("/yookassa-webhook/{token}")
async def yookassa_webhook(token: str, request: Request):
    return await _handle_yookassa_webhook(token, request)


@app.post("/recover-access")
@limiter.limit("5/minute")
async def recover_access(request: Request, response: Response, email: str = Form(...)):
    email_clean = email.strip().lower()
    if len(email_clean) > 254 or not _EMAIL_RE.fullmatch(email_clean):
        raise HTTPException(400, detail={"message": "Некорректный email", "action": "email_required"})
    row = await asyncio.to_thread(_find_session_by_email, email_clean)
    if row:
        response.set_cookie("sid", row["session_id"], max_age=60 * 60 * 24 * 365, httponly=True, samesite="lax", secure=_cookie_secure(request))
        _invalidate_user(row["session_id"])
        return {"status": "ok", "message": "Доступ восстановлен!"}
    raise HTTPException(404, detail={"message": "Активная подписка с таким email не найдена.", "action": "not_found"})


@app.get("/payment-success", response_class=HTMLResponse)
async def payment_success(request: Request, response: Response, sid: Optional[str] = Cookie(None)):
    current_sid = ensure_sid(response, sid, request)
    payment_status = None
    if PAYMENTS_ENABLED:
        candidates: List[str] = []
        for candidate in [request.query_params.get("payment_id", ""), request.cookies.get("last_payment_id", "")]:
            candidate = (candidate or "").strip()
            if candidate and candidate not in candidates:
                candidates.append(candidate)
        for candidate in await asyncio.to_thread(_recent_payment_ids, current_sid, 8):
            if candidate not in candidates:
                candidates.append(candidate)

        for pid in candidates[:10]:
            real = await _verify_payment(pid)
            if not real:
                continue
            state = getattr(real, "status", None)
            if state in ("canceled", "succeeded"):
                payment_status = state
                await asyncio.to_thread(_update_payment_status, pid, state)
            ok, _ = _validate_paid_payment(real) if state == "succeeded" else (False, "")
            if not ok:
                continue
            row = await asyncio.to_thread(_fetch_payment_row, pid)
            target_sid = _payment_metadata_sid(real) or (row["session_id"] if row else "")
            if _valid_session_id(target_sid):
                await aactivate_unlimited(target_sid)
                await asyncio.to_thread(_update_payment_status, pid, "succeeded")
                _set_payment_cookies(response, target_sid, pid, request)
                current_sid = target_sid
                payment_status = "succeeded"
                break

    unlimited = await ais_unlimited(current_sid)
    return _render("success.html", request, {
        "unlimited": unlimited,
        "payment_status": payment_status or ("active" if unlimited else "pending"),
    })


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=_int_env("APP_PORT", 8000, 1, 65535),
        reload=False,
        workers=1,
        proxy_headers=True,
        forwarded_allow_ips=_clean_env("FORWARDED_ALLOW_IPS", "127.0.0.1"),
        timeout_keep_alive=65,
    )
