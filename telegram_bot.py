"""Telegram-бот: файл субтитров -> перевод. Stdlib + httpx."""
import asyncio
import html
import logging
import os
from typing import Optional

import httpx

log = logging.getLogger("tg")
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
API = (os.getenv("TELEGRAM_API_BASE", "https://api.telegram.org") or "").rstrip("/")
DEFAULT_LANG = (os.getenv("TELEGRAM_DEFAULT_LANG", "ru") or "ru").strip() or "ru"
MAX_MB = max(1, int(os.getenv("TELEGRAM_MAX_FILE_MB", "20") or 20))
SUPPORTED = (".srt", ".ass", ".ssa", ".vtt", ".sub", ".lrc")

DEFAULT_ENGINE = (os.getenv("TELEGRAM_DEFAULT_ENGINE", "yandexgpt") or "yandexgpt").strip()
ENGINES = {"yandexgpt": "🎯 YandexGPT", "gigachat": "🧠 GigaChat", "hybrid": "⚡ Гибрид"}
_engine: dict = {}


def _cur_engine(chat_id: int) -> str:
    code = _engine.get(chat_id, DEFAULT_ENGINE)
    return code if code in ENGINES else "yandexgpt"

_http: Optional[httpx.AsyncClient] = None
_lang: dict = {}
_locks: dict = {}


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
    return html.escape("" if v is None else str(v), quote=False)


def _client() -> httpx.AsyncClient:
    global _http
    if _http is None or _http.is_closed:
        _http = httpx.AsyncClient(timeout=httpx.Timeout(115.0, connect=15.0))
    return _http


async def _call(method: str, params: Optional[dict] = None) -> dict:
    r = await _client().post(f"{API}/bot{TOKEN}/{method}", json=params or {})
    if r.status_code != 200:
        log.warning("api %s: %s %s", method, r.status_code, r.text[:300])
        raise RuntimeError(f"Telegram API {method}: HTTP {r.status_code}")
    return r.json()


async def _multipart(method: str, fields: dict, files: dict) -> dict:
    data = {k: ("" if v is None else str(v)) for k, v in fields.items()}
    r = await _client().post(f"{API}/bot{TOKEN}/{method}", data=data, files=files)
    if r.status_code != 200:
        log.warning("api %s: %s %s", method, r.status_code, r.text[:300])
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
        [btn("🧠 Движок", "screen:engine"), btn("🔑 Код доступа", "screen:code")],
        [btn("❓ Помощь", "screen:help")],
    ])


def lang_kb(chat_id: int) -> dict:
    rows, row = [], []
    for code, name in _langs().items():
        mark = "✅ " if code == _cur(chat_id) else ""
        row.append(btn(f"{mark}{code}", f"lang:{code}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([btn("⬅️ Назад", "screen:menu")])
    return kb(rows)


def engine_kb(chat_id: int) -> dict:
    cur = _cur_engine(chat_id)
    rows = []
    for code, label in ENGINES.items():
        mark = "✅ " if code == cur else ""
        rows.append([btn(mark + label, "engine:" + code)])
    rows.append([btn("⬅️ Назад", "screen:menu")])
    return kb(rows)


def pay_kb() -> dict:
    url = str(getattr(M(), "BASE_URL", "") or "")
    if url:
        return kb([[{"text": "💳 Открыть сайт", "url": url}], [btn("⬅️ Назад", "screen:menu")]])
    return kb([[btn("⬅️ Назад", "screen:menu")]])


async def trials_text(sid: str) -> str:
    m = M()
    if not m:
        return "—"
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


CODE_REASONS = {
    "not_found": "❌ Код не найден. Проверьте символы.",
    "used": "❌ Код уже использован.",
    "disabled": "❌ Коды доступа отключены.",
    "no_session": "❌ Нет сессии.",
    "db": "❌ Ошибка базы. Попробуйте позже.",
}


def clean_code(text: str) -> str:
    parts = (text or "").split(maxsplit=1)
    raw = parts[1] if len(parts) > 1 else ""
    return "".join(ch for ch in raw.upper() if ch.isalnum())[:32]


async def code_text(chat_id: int) -> str:
    m = M()
    sid = f"tg:{chat_id}"
    base = str(getattr(m, "BASE_URL", "") or "")
    if not m:
        return "⚠️ Сервис недоступен. Попробуйте позже."
    try:
        if not await m.ais_unlimited(sid):
            return (
                "🔑 <b>Код доступа</b>\n\n"
                "Код выдаётся после оплаты подписки на сайте.\n"
                "299 ₽ / 30 дней: " + base + "/pay"
            )
        info = await asyncio.to_thread(m._ensure_code_sync, sid) or {}
    except Exception as e:
        log.exception("code_text: %s", e)
        return "⚠️ Не удалось получить код. Попробуйте позже."
    code = str(info.get("code") or "").strip()
    if not code:
        return "⚠️ Код пока не создан. Откройте " + base + "/my"
    return (
        "🔑 <b>Код доступа для бота</b>\n\n"
        "<code>" + _esc(code) + "</code>\n\n"
        "Введите его так: <code>/code " + _esc(code) + "</code>\n"
        "Подписка привяжется к этому чату."
    )


async def handle_code(chat_id: int, text: str) -> None:
    m = M()
    code = clean_code(text)
    if not m:
        await send(chat_id, "⚠️ Сервис недоступен", main_kb())
        return
    if not code:
        await send(chat_id, "Отправьте так: <code>/code ВАШКОД</code>", main_kb())
        return
    try:
        res = await asyncio.to_thread(m.redeem_code_sync, code, f"tg:{chat_id}") or {}
    except Exception as e:
        log.exception("handle_code %s: %s", code[:3], e)
        await send(chat_id, "⚠️ Не удалось проверить код. Попробуйте позже.", main_kb())
        return
    if res.get("ok"):
        until = str(res.get("until") or "")[:10]
        await send(chat_id, "✅ <b>Подписка активирована</b>\nДействует до: <b>" + _esc(until) + "</b>", main_kb())
    else:
        await send(chat_id, CODE_REASONS.get(str(res.get("reason") or ""), "❌ Не удалось применить код."), main_kb())


async def screen(chat_id: int, mid: Optional[int], name: str) -> None:
    if name == "lang":
        cur = _cur(chat_id)
        body = "<b>🌍 Язык перевода</b>\nТекущий: <b>{} — {}</b>\nВыберите язык кнопкой ниже."
        await edit(chat_id, mid, body.format(cur, _esc(_langs().get(cur, cur))), lang_kb(chat_id))
    elif name == "stats":
        sid = f"tg:{chat_id}"
        body = (
            "📊 <b>Статистика</b>\n\n"
            "Язык: <b>{}</b>\n"
            "Подписка: <b>{}</b>\n"
            "Попыток осталось: <b>{}</b>\n"
            "Лимит файла: <b>{} МБ</b>"
        )
        try:
            sub = "активна" if await M().ais_unlimited(sid) else "нет"
        except Exception:
            sub = "—"
        await edit(chat_id, mid, body.format(_cur(chat_id), sub, await trials_text(sid), MAX_MB), main_kb())
    elif name == "engine":
        body = (
            "<b>🧠 Движок перевода</b>\n"
            "Текущий: <b>{}</b>\n\n"
            "🎯 YandexGPT — быстро\n"
            "🧠 GigaChat — качество\n"
            "⚡ Гибрид — YandexGPT + редактура GigaChat (медленнее)"
        )
        await edit(chat_id, mid, body.format(_esc(ENGINES.get(_cur_engine(chat_id), "yandexgpt"))), engine_kb(chat_id))
    elif name == "code":
        await edit(chat_id, mid, await code_text(chat_id), main_kb())
    elif name == "pay":
        body = "💳 <b>Подписка</b>\n\n299 ₽ за 30 дней.\nОформляется на сайте — после оплаты возьмите код на странице «Моя подписка» и введите его здесь."
        await edit(chat_id, mid, body, pay_kb())
    elif name == "help":
        body = (
            "❓ <b>Помощь</b>\n\n"
            "Отправьте файл субтитров — получите перевод.\n\n"
            "<b>Команды</b>\n"
            "/start — меню\n"
            "/lang — язык перевода\n"
            "/stats — статистика\n"
            "/code ВАШКОД — активировать подписку\n"
            "/help — помощь\n\n"
            "Форматы: <code>.srt .ass .ssa .vtt .sub .lrc</code>, до {} МБ"
        )
        await edit(chat_id, mid, body.format(MAX_MB), main_kb())
    else:
        await edit(chat_id, mid, await menu_text(chat_id), main_kb())


async def handle_command(chat_id: int, text: str) -> None:
    parts = (text or "").strip().split(maxsplit=1)
    cmd = parts[0].lower().lstrip("/").split("@")[0] if parts else ""
    if cmd in ("start", "menu"):
        await send(chat_id, await menu_text(chat_id), main_kb())
    elif cmd == "lang":
        await screen(chat_id, None, "lang")
    elif cmd == "stats":
        await screen(chat_id, None, "stats")
    elif cmd == "engine":
        await screen(chat_id, None, "engine")
    elif cmd == "code":
        await handle_code(chat_id, text)
    elif cmd == "pay":
        await screen(chat_id, None, "pay")
    else:
        await screen(chat_id, None, "help")


async def handle_callback(cq: dict) -> None:
    data = (cq.get("data") or "").strip()
    msg = cq.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    mid = msg.get("message_id")
    if isinstance(chat_id, int):
        if data.startswith("lang:") and len(data) > 5:
            code = data[5:]
            if code in _langs():
                _lang[chat_id] = code
            await edit(chat_id, mid, await menu_text(chat_id), main_kb())
        elif data.startswith("engine:"):
            code = data[7:]
            if code in ENGINES:
                _engine[chat_id] = code
                await edit(chat_id, mid, "Движок: <b>" + _esc(ENGINES[code]) + "</b>", main_kb())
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
        await send(chat_id, "⚠️ Формат <b>" + _esc(ext or name) + "</b> не поддерживается. Нужен: <code>.srt .ass .ssa .vtt .sub .lrc</code>", main_kb())
        return
    if int(doc.get("file_size") or 0) > MAX_MB * 1024 * 1024:
        await send(chat_id, f"⚠️ Файл больше {MAX_MB} МБ", main_kb())
        return
    m = M()
    sid = f"tg:{chat_id}"
    lang = _cur(chat_id)
    if not m:
        await send(chat_id, "⚠️ Сервис недоступен", main_kb())
        return
    consumed = False
    if not await m.ais_unlimited(sid):
        consumed = bool(await m.atry_consume_trial(sid))
        if not consumed:
            await send(chat_id, "⛔️ Бесплатные попытки исчерпаны.\nПодписка: 299 ₽ / 30 дней.\nКод доступа — в меню «🔑 Код доступа».", pay_kb())
            return
    _locks.setdefault(chat_id, asyncio.Lock())
    async with _locks[chat_id]:
        await send(chat_id, "⏳ Читаю файл…")
        try:
            raw = await download(doc.get("file_id"))
            out_ext, parsed, n, _ = await asyncio.to_thread(m.parse_file_to_events, raw, name)
            task = m.Task(sid=sid, engine=_cur_engine(chat_id))
            out_text, rows, _ = await m.translate_parsed(parsed, out_ext, lang, "original", task, 0, n, False, None)
            _lat = sum(1 for c in out_text if "a" <= c.lower() <= "z")
            _alp = sum(1 for c in out_text if c.isalpha())
            if _alp and _lat / _alp > 0.45 and lang == "ru":
                if consumed:
                    await asyncio.to_thread(m._refund_trial_both, sid, "", "")
                await send(chat_id, "⚠️ Текст остался на английском — похоже, в кэше плохие записи. Попытка не списана, попробуйте после чистки кэша.", main_kb())
                return
            fb = sum(1 for r in rows if r.get("fallback"))
            if rows and fb >= 0.9 * len(rows):
                if consumed:
                    await asyncio.to_thread(m._refund_trial_both, sid, "", "")
                await send(chat_id, "⚠️ Движок не перевёл файл — <b>попытка не списана</b>. Попробуйте позже.", main_kb())
                return
            base = name.rsplit(".", 1)[0]
            fname = f"{base}_{lang}{out_ext}"
            data = out_text.encode("utf-8")
            await _multipart("sendDocument", {
                "chat_id": chat_id,
                "caption": f"✅ Готово: <b>{len(rows)}</b> строк, язык <b>{lang}</b>",
                "parse_mode": "HTML",
            }, {"document": (fname, data, "application/octet-stream")})
            await send(chat_id, f"Осталось попыток: <b>{await trials_text(sid)}</b>", main_kb())
        except Exception as e:
            log.exception("document %s: %s", chat_id, e)
            if consumed:
                await asyncio.to_thread(m._refund_trial_both, sid, "", "")
            await send(chat_id, "⚠️ Ошибка: <code>" + _esc(str(e)[:300]) + "</code>\nПопытка не списана.", main_kb())


async def handle_update(u: dict) -> None:
    msg = u.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    if not isinstance(chat_id, int):
        return
    text = (msg.get("text") or "").strip()
    log.info("update: chat=%s document=%s text=%r", chat_id, bool(msg.get("document")), text[:60])
    if msg.get("document"):
        await handle_document(chat_id, msg["document"])
    elif text.startswith("/"):
        await handle_command(chat_id, text)
    elif text:
        await send(chat_id, await menu_text(chat_id), main_kb())


async def set_my_commands() -> None:
    try:
        await _call("setMyCommands", {"commands": [
            {"command": "start", "description": "🏠 Главное меню"},
            {"command": "lang", "description": "🌍 Язык перевода"},
            {"command": "engine", "description": "🧠 Движок перевода"},
            {"command": "stats", "description": "📊 Статистика"},
            {"command": "code", "description": "🔑 Код доступа"},
            {"command": "help", "description": "❓ Помощь"},
        ]})
        log.info("setMyCommands: 6 команд")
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
                res = await _call("getUpdates", {
                    "offset": offset,
                    "timeout": 25,
                    "allowed_updates": ["message", "callback_query"],
                })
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
                _txt = str(e)
                if "409" in _txt:
                    log.error("getUpdates 409 — работает второй поллер: %s", _txt)
                    await asyncio.sleep(5)
                    continue
                log.warning("getUpdates: %s", _txt)
                await asyncio.sleep(min(30, 2 ** errors))
    finally:
        log.info("Telegram bot остановлен")
        if _http is not None and not _http.is_closed:
            await _http.aclose()


start_polling = bot_loop
start_bot = bot_loop
run = bot_loop
