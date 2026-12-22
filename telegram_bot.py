"""Telegram-бот: файл субтитров -> перевод. Stdlib + httpx."""
import asyncio, html, logging, os
from typing import Optional

import httpx

log = logging.getLogger("tg")
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
API = (os.getenv("TELEGRAM_API_BASE", "https://api.telegram.org") or "").rstrip("/")
DEFAULT_LANG = (os.getenv("TELEGRAM_DEFAULT_LANG", "ru") or "ru").strip() or "ru"
MAX_MB = max(1, int(os.getenv("TELEGRAM_MAX_FILE_MB", "20") or 20))
SUPPORTED = (".srt", ".ass", ".ssa", ".vtt", ".sub", ".lrc")

_http: Optional[httpx.AsyncClient] = None
_lang: dict[int, str] = {}
_locks: dict[int, asyncio.Lock] = {}


def M():
    try:
        import main
        return main
    except Exception as e:
        log.warning("main недоступен: %s", e)
        return None


def _langs() -> dict:
    return dict(getattr(M(), "LANGUAGES", {}) or {})


def _cur(chat_id: int) -> str:
    code = _lang.get(chat_id, DEFAULT_LANG)
    return code if code in _langs() else DEFAULT_LANG


def _esc(v) -> str:
    return html.escape(v if isinstance(v, str) else str(v), quote=False)


def _client() -> httpx.AsyncClient:
    global _http
    if _http is None or _http.is_closed:
        _http = httpx.AsyncClient(timeout=httpx.Timeout(70.0, connect=15.0))
    return _http


async def _call(method: str, params: dict | None = None) -> dict:
    r = await _client().post(f"{API}/bot{TOKEN}/{method}", json=params or {})
    if r.status_code != 200:
        log.warning("api %s: HTTP %s %s", method, r.status_code, r.text[:300])
        raise RuntimeError(f"Telegram API {method}: HTTP {r.status_code}")
    return r.json()


async def _multipart(method: str, fields: dict, files: dict) -> dict:
    data = {k: ("" if v is None else str(v)) for k, v in fields.items()}
    r = await _client().post(f"{API}/bot{TOKEN}/{method}", data=data, files=files)
    if r.status_code != 200:
        log.warning("api %s: HTTP %s %s", method, r.status_code, r.text[:300])
        raise RuntimeError(f"Telegram API {method}: HTTP {r.status_code}")
    return r.json()


async def send(chat_id: int, text: str, kb: Optional[dict] = None) -> None:
    p = {"chat_id": chat_id, "text": (text or "…")[:3900], "disable_web_page_preview": True}
    if kb:
        p["reply_markup"] = kb
    try:
        await _call("sendMessage", {**p, "parse_mode": "HTML"})
    except Exception:
        await _call("sendMessage", {**p, "text": html.unescape(text or "…")[:3900]})


async def edit(chat_id: int, mid: Optional[int], text: str, kb: Optional[dict] = None) -> None:
    p = {"chat_id": chat_id, "text": (text or "…")[:3900]}
    if isinstance(mid, int):
        p["message_id"] = mid
        if kb:
            p["reply_markup"] = kb
        try:
            await _call("editMessageText", {**p, "parse_mode": "HTML"})
            return
        except Exception:
            pass
    await send(chat_id, text, kb)


def kb(rows: list) -> dict:
    return {"inline_keyboard": rows}


def btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


def main_kb() -> dict:
    return kb([
        [btn("🌍 Язык", "screen:lang"), btn("📊 Статистика", "screen:stats")],
        [btn("💳 Подписка", "screen:pay"), btn("❓ Помощь", "screen:help")],
    ])


def lang_kb(chat_id: int) -> dict:
    items = list(_langs().items())
    rows, row = [], []
    for code, name in items:
        mark = "✅ " if code == _cur(chat_id) else ""
        row.append(btn(f"{mark}{code}", f"lang:{code}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([btn("⬅️ Назад", "screen:menu")])
    return kb(rows)


def pay_kb() -> dict:
    url = str(getattr(M(), "BASE_URL", "") or "")
    return kb([[{"text": "💳 Открыть сайт", "url": url}], [btn("⬅️ Назад", "screen:menu")]]) if url else kb([[btn("⬅️ Назад", "screen:menu")]])


async def trials_text(sid: str) -> str:
    m = M()
    try:
        if await m.ais_unlimited(sid):
            return "без лимита"
        left = await m.atrials_left(sid)
        return "—" if left is None else str(left)
    except Exception as e:
        log.warning("trials %s: %s", sid, e)
        return "—"


MENU = (
    "👋 <b>Переводчик субтитров</b>\n\n"
    "Пришлите файл субтитров — верну перевод с сохранением тайм-кодов и стилей.\n"
    "Форматы: <code>.srt .ass .ssa .vtt .sub .lrc</code>, до {} МБ\n\n"
    "Осталось попыток: <b>{}</b>"
)


async def menu_text(chat_id: int) -> str:
    return MENU.format(MAX_MB, await trials_text(f"tg:{chat_id}"))


async def screen(chat_id: int, mid: Optional[int], name: str) -> None:
    if name == "lang":
        body = "<b>🌍 Язык перевода</b>\nТекущий: <b>{} — {}</b>\nВыберите язык кнопкой ниже."
        await edit(chat_id, mid, body.format(_cur(chat_id), _esc(_langs().get(_cur(chat_id), _cur(chat_id)))), lang_kb(chat_id))
    elif name == "stats":
        sid = f"tg:{chat_id}"
        body = ("📊 <b>Статистика</b>\n\nЯзык: <b>{}</b>\nПопыток осталось: <b>{}</b>\n"
                "Лимит файла: <b>{} МБ</b>")
        await edit(chat_id, mid, body.format(_cur(chat_id), await trials_text(sid), MAX_MB), main_kb())
    elif name == "pay":
        await edit(chat_id, mid, "💳 <b>Подписка</b>\n\n299 ₽ за 30 дней. Оформляется на сайте: попытки, файлы и бот привязаны к одной почте.\n", pay_kb())
    elif name == "help":
        await edit(chat_id, mid, (
            "❓ <b>Помощь</b>\n\nОтправьте файл субтитров — получите перевод.\n"
            "Команды: /start · /lang · /stats · /help\n\n"
            "<code>.srt .ass .ssa .vtt .sub .lrc</code>, до {} МБ").format(MAX_MB), main_kb())
    else:
        await edit(chat_id, mid, await menu_text(chat_id), main_kb())


async def handle_command(chat_id: int, text: str) -> None:
    cmd = (text or "").strip().split()[0].lower().lstrip("/")
    if cmd in ("start", "menu"):
        await send(chat_id, await menu_text(chat_id), main_kb())
    elif cmd == "lang":
        await screen(chat_id, None, "lang")
    elif cmd == "stats":
        await screen(chat_id, None, "stats")
    else:
        await screen(chat_id, None, "help")


async def handle_callback(cq: dict) -> None:
    data = (cq.get("data") or "").strip()
    msg = cq.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    mid = msg.get("message_id")
    if not isinstance(chat_id, int):
        return
    if data.startswith("lang:") and len(data) > 5:
        code = data[5:]
        if code in _langs():
            _lang[chat_id] = code
        await edit(chat_id, mid, await menu_text(chat_id), main_kb())
    elif data.startswith("screen:"):
        await screen(chat_id, mid, data[7:])
    try:
        await _call("answerCallbackQuery", {"callback_query_id": cq.get("id", "")})
    except Exception:
        pass


async def download(file_id: str) -> bytes:
    info = (await _call("getFile", {"file_id": file_id})).get("result") or {}
    path = info.get("file_path")
    if not path:
        raise RuntimeError("Telegram не вернул путь к файлу")
    r = await _client().get(f"{API}/file/bot{TOKEN}/{path}")
    if r.status_code != 200:
        raise RuntimeError("не удалось скачать файл из Telegram")
    return r.content


async def handle_document(chat_id: int, doc: dict) -> None:
    name = doc.get("file_name") or "file.srt"
    ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in SUPPORTED:
        await send(chat_id, "⚠️ Формат <b>{}</b> не поддерживается. Нужен: <code>.srt .ass .ssa .vtt .sub .lrc</code>".format(_esc(ext or name)), main_kb())
        return
    if int(doc.get("file_size") or 0) > MAX_MB * 1024 * 1024:
        await send(chat_id, f"⚠️ Файл больше {MAX_MB} МБ", main_kb())
        return
    m, sid, lang = M(), f"tg:{chat_id}", _cur(chat_id)
    if not m:
        await send(chat_id, "⚠️ Сервис недоступен", main_kb())
        return
    consumed = False
    if not await m.ais_unlimited(sid):
        consumed = bool(await m.atry_consume_trial(sid))
        if not consumed:
            await send(chat_id, "⛔️ Бесплатные попытки исчерпаны.\nПодписка: 299 ₽ / 30 дней на сайте.", pay_kb())
            return
    _locks.setdefault(chat_id, asyncio.Lock())
    async with _locks[chat_id]:
        await send(chat_id, "⏳ Читаю файл…")
        try:
            raw = await download(doc.get("file_id"))
            out_ext, parsed, n, _ = await asyncio.to_thread(m.parse_file_to_events, raw, name)
            task = m.Task(sid=sid)
            out_text, rows, _ = await m.translate_parsed(parsed, out_ext, lang, "original", task, 0, n, False, None)
            fb = sum(1 for r in rows if r.get("fallback"))
            if rows and fb >= 0.9 * len(rows):
                if consumed:
                    await asyncio.to_thread(m._refund_trial_both, sid, "")
                await send(chat_id, "⚠️ Движок не перевёл файл — <b>попытка не списана</b>. Попробуйте ещё раз позже.", main_kb())
                return
            base = name.rsplit(".", 1)[0]
            fname = f"{base}_{lang}{out_ext}"
            data = out_text.encode("utf-8")
            await _multipart("sendDocument", {
                "chat_id": chat_id, "caption": f"✅ Готово: <b>{len(rows)}</b> строк, язык <b>{lang}</b>",
                "parse_mode": "HTML",
            }, {"document": (fname, data, "application/octet-stream")})
            await send(chat_id, f"Осталось попыток: <b>{await trials_text(sid)}</b>", main_kb())
        except Exception as e:
            log.exception("document %s: %s", chat_id, e)
            if consumed:
                await asyncio.to_thread(m._refund_trial_both, sid, "")
            await send(chat_id, f"⚠️ Ошибка: <code>{_esc(e)[:300]}</code>\nПопытка не списана.", main_kb())


async def handle_update(u: dict) -> None:
    msg = u.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    if not isinstance(chat_id, int):
        return
    if msg.get("document"):
        await handle_document(chat_id, msg["document"])
    elif (msg.get("text") or "").strip().startswith("/"):
        await handle_command(chat_id, msg["text"])
    elif msg.get("text"):
        await send(chat_id, await menu_text(chat_id), main_kb())


async def set_my_commands() -> None:
    try:
        await _call("setMyCommands", {"commands": [
            {"command": "start", "description": "🏠 Главное меню"},
            {"command": "lang", "description": "🌍 Язык перевода"},
            {"command": "stats", "description": "📊 Статистика"},
            {"command": "help", "description": "❓ Помощь"},
        ]})
    except Exception as e:
        log.warning("setMyCommands: %s", e)


async def bot_loop() -> None:
    if not TOKEN:
        log.info("Telegram bot: токен не задан — выключен")
        return
    await set_my_commands()
    log.info("Telegram bot: polling started")
    offset, errors = 0, 0
    try:
        while True:
            try:
                res = await _call("getUpdates", {"offset": offset, "timeout": 25,
                                                "allowed_updates": ["message", "callback_query"]})
                errors = 0
                for u in res.get("result") or []:
                    offset = max(offset, int(u.get("update_id") or 0) + 1)
                    try:
                        if u.get("callback_query"):
                            await handle_callback(u["callback_query"])
                        else:
                            await handle_update(u)
                    except Exception as e:
                        log.exception("update: %s", e)
            except Exception as e:
                errors += 1
                log.warning("getUpdates: %s", e)
                await asyncio.sleep(min(30, 2 ** errors))
    finally:
        log.info("Telegram bot остановлен")
        if _http is not None and not _http.is_closed:
            await _http.aclose()


start_polling = bot_loop
start_bot = bot_loop
run = bot_loop
