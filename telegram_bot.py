"""Telegram-бот: файл субтитров -> перевод. Long polling, Bot API, без новых зависимостей."""
import asyncio, io, logging, os, time
from typing import Optional
import httpx

log = logging.getLogger("tg")

TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TG_API = os.getenv("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")
TG_DEFAULT_LANG = os.getenv("TELEGRAM_DEFAULT_LANG", "en").strip() or "en"
TG_MAX_FILE_MB = max(1, int(os.getenv("TELEGRAM_MAX_FILE_MB", "20") or 20))
TG_POLL_TIMEOUT = 25
TG_ENABLED = bool(TG_TOKEN)
TG_CONCURRENCY = 2

_chat_lang: dict[int, str] = {}
_chat_locks: dict[int, asyncio.Lock] = {}
_sem = asyncio.Semaphore(TG_CONCURRENCY)
_http: Optional[httpx.AsyncClient] = None


def _client() -> httpx.AsyncClient:
    """Вернуть общий HTTP-клиент (создаётся лениво, timeout 60 / connect 15)."""
    global _http
    if _http is None or _http.is_closed:
        _http = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=15.0))
    return _http


def _lock_for(chat_id: int) -> asyncio.Lock:
    """Вернуть lock для чата (создаётся при первом обращении)."""
    lock = _chat_locks.get(chat_id)
    if lock is None:
        lock = asyncio.Lock()
        _chat_locks[chat_id] = lock
    return lock


def _ext(name: str) -> str:
    """Вернуть расширение файла в нижнем регистре ('.ext') или пустую строку."""
    low = (name or "").strip().lower()
    if "." not in low:
        return ""
    return "." + low.rsplit(".", 1)[-1]


def _lang_text() -> str:
    """Список языков из main.LANGUAGES строкой «код — Название» (до 3500 символов)."""
    try:
        import main
        langs = main.LANGUAGES or {}
    except Exception as e:
        log.warning("LANGUAGES недоступны: %s", e)
        return ""
    return ", ".join(f"{code} — {title}" for code, title in langs.items())[:3500]


def _lang_title(code: str) -> str:
    """Вернуть название языка по коду (или сам код, если названия нет)."""
    try:
        import main
        return (main.LANGUAGES or {}).get(code, code)
    except Exception:
        return code


async def _call(method: str, params: dict | None = None) -> dict:
    """POST JSON к методу Bot API и вернуть разобранный ответ."""
    url = f"{TG_API}/bot{TG_TOKEN}/{method}"
    resp = await _client().post(url, json=params or {})
    if resp.status_code != 200:
        log.warning("api %s -> %s %s", method, resp.status_code, resp.text[:300])
        raise RuntimeError(f"Telegram API {method}: HTTP {resp.status_code}")
    return resp.json()


async def _call_multipart(method: str, fields: dict, files: dict) -> dict:
    """POST multipart-запрос к методу Bot API (для sendDocument)."""
    data = {k: ("" if v is None else str(v)) for k, v in (fields or {}).items()}
    url = f"{TG_API}/bot{TG_TOKEN}/{method}"
    resp = await _client().post(url, data=data, files=files)
    if resp.status_code != 200:
        log.warning("api %s -> %s %s", method, resp.status_code, resp.text[:300])
        raise RuntimeError(f"Telegram API {method}: HTTP {resp.status_code}")
    return resp.json()


async def send_message(chat_id: int, text: str) -> None:
    """Отправить текстовое сообщение: без parse_mode, до 4000 символов."""
    body = (text or "").strip()[:4000] or "…"
    try:
        await _call("sendMessage", {"chat_id": chat_id, "text": body, "disable_web_page_preview": True})
    except Exception as e:
        log.warning("sendMessage %s: %s", chat_id, e)


async def send_action(chat_id: int, action: str = "typing") -> None:
    """Показать в чате статус (например, typing) — ошибки игнорируются."""
    try:
        await _call("sendChatAction", {"chat_id": chat_id, "action": action})
    except Exception as e:
        log.warning("sendChatAction %s: %s", chat_id, e)


async def send_document(chat_id: int, filename: str, data: bytes, caption: str = "") -> None:
    """Отправить файл в чат через multipart sendDocument."""
    fields: dict = {"chat_id": chat_id}
    if caption:
        fields["caption"] = caption[:1000]
    files = {"document": (filename or "file", data, "application/octet-stream")}
    await _call_multipart("sendDocument", fields, files)


async def download_file(file_id: str) -> bytes:
    """Скачать файл по file_id через getFile и вернуть его байты."""
    if not file_id:
        raise ValueError("нет file_id")
    res = await _call("getFile", {"file_id": file_id})
    info = res.get("result") or {}
    file_path = info.get("file_path")
    if not file_path:
        raise RuntimeError("Telegram не вернул file_path")
    limit = TG_MAX_FILE_MB * 1024 * 1024
    if int(info.get("file_size") or 0) > limit:
        raise ValueError(f"файл больше {TG_MAX_FILE_MB} МБ")
    resp = await _client().get(f"{TG_API}/file/bot{TG_TOKEN}/{file_path}")
    if resp.status_code != 200:
        log.warning("download %s -> %s", file_path, resp.status_code)
        raise RuntimeError("не удалось скачать файл из Telegram")
    data = resp.content
    if len(data) > limit:
        raise ValueError(f"файл больше {TG_MAX_FILE_MB} МБ")
    return data


async def _refund(sid: str) -> None:
    """Вернуть списанную попытку через main._refund_trial_both в отдельном потоке."""
    try:
        import main
        await asyncio.to_thread(main._refund_trial_both, sid, "")
    except Exception as e:
        log.warning("refund %s: %s", sid, e)


async def handle_command(chat_id: int, text: str) -> None:
    """Обработать команду (/start, /help, /lang, /stats) и ответить пользователю."""
    parts = (text or "").strip().split()
    cmd = parts[0].split("@")[0].lower() if parts else ""
    arg = parts[1].lower() if len(parts) > 1 else ""
    lang = _chat_lang.get(chat_id) or TG_DEFAULT_LANG

    if cmd in ("/start", "/help"):
        lines = [
            "Привет! Пришлите файл субтитров (.srt .ass .ssa .vtt .sub .lrc) — верну перевод.",
            f"Язык перевода: {lang} — {_lang_title(lang)}. Сменить: /lang en",
            f"Лимит файла: {TG_MAX_FILE_MB} МБ.",
        ]
        try:
            import main
            lines.append(f"Бесплатных попыток на чат: {main.FREE_TRIALS}, строк в файле: до {main.MAX_INPUT_LINES}.")
            lines.append(f"Подписка 299 ₽/30 дней: {main.BASE_URL}")
        except Exception as e:
            log.warning("help %s: %s", chat_id, e)
        lines.append("Команды: /start, /help, /lang, /stats")
        await send_message(chat_id, "\n".join(lines))
        return

    if cmd == "/lang":
        try:
            import main
            langs = main.LANGUAGES or {}
        except Exception as e:
            log.warning("lang %s: %s", chat_id, e)
            await send_message(chat_id, "Список языков сейчас недоступен, попробуйте позже.")
            return
        if not arg:
            await send_message(chat_id, f"Текущий язык: {lang} — {langs.get(lang, lang)}.\nДоступные: {_lang_text()}\nСменить: /lang en")
            return
        picked = ""
        for code in langs:
            if code.lower() == arg:
                picked = code
                break
        if not picked:
            await send_message(chat_id, f"Язык {arg[:20]} не поддерживается. Доступные: {_lang_text()}")
            return
        _chat_lang[chat_id] = picked
        await send_message(chat_id, f"Готово: язык перевода — {picked} ({langs.get(picked, picked)}).")
        return

    if cmd == "/stats":
        lines = [f"Язык перевода: {lang} — {_lang_title(lang)}", f"Лимит файла: {TG_MAX_FILE_MB} МБ"]
        sid = f"tg:{chat_id}"
        try:
            import main
            unlimited = await main.ais_unlimited(sid)
            left = await main.atrials_left(sid)
            lines.append("Подписка: активна, без лимита" if unlimited else f"Осталось бесплатных попыток: {left if left is not None else '—'}")
            lines.append(f"Максимум строк в файле: {main.MAX_INPUT_LINES}")
        except Exception as e:
            log.warning("stats %s: %s", chat_id, e)
            lines.append("Статистика временно недоступна.")
        await send_message(chat_id, "\n".join(lines))
        return

    await send_message(chat_id, "Неизвестная команда. Доступно: /start, /help, /lang, /stats")


async def handle_document(chat_id: int, doc: dict) -> None:
    """Обработать документ: проверить формат, списать попытку, перевести и вернуть файл."""
    try:
        import main
    except Exception as e:
        log.exception("импорт main: %s", e)
        await send_message(chat_id, "Сервис перевода временно недоступен, попробуйте позже.")
        return

    name = doc.get("file_name") or "file"
    ext = _ext(name)
    size = int(doc.get("file_size") or 0)
    base_url = getattr(main, "BASE_URL", "") or ""

    if ext not in main.SUPPORTED_EXT:
        await send_message(chat_id, f"Это не субтитры. Поддерживаются: .srt .ass .ssa .vtt .sub .lrc. Аудио и видео распознаются на сайте {base_url}")
        return

    limit = TG_MAX_FILE_MB * 1024 * 1024
    if size > limit:
        await send_message(chat_id, f"Файл больше {TG_MAX_FILE_MB} МБ. Пришлите файл меньше или загрузите его на сайте {base_url}")
        return

    lang = _chat_lang.get(chat_id) or TG_DEFAULT_LANG
    sid = f"tg:{chat_id}"
    consumed = False
    unlimited = False
    try:
        unlimited = bool(await main.ais_unlimited(sid))
        if not unlimited:
            consumed = bool(await main.atry_consume_trial(sid))
            if not consumed:
                await send_message(chat_id, f"Бесплатные попытки исчерпаны. Подписка 299 ₽/30 дней: {base_url}")
                return

        if main.yandexgpt_client is None:
            if consumed:
                await _refund(sid)
                consumed = False
            await send_message(chat_id, "Движок перевода сейчас недоступен — попытка не списана, попробуйте позже.")
            return

        raw = await download_file(doc.get("file_id") or "")
        await send_action(chat_id, "typing")

        async with _sem:
            async with _lock_for(chat_id):
                out_ext, parsed, n, _ = await asyncio.to_thread(main.parse_file_to_events, raw, name)
                task = main.Task(sid=sid)
                task.engine = "yandexgpt"
                out_text, rows, _ = await main.translate_parsed(parsed, out_ext, lang, "original", task, 0, n, False, None)

        rows = rows or []
        fallback = sum(1 for r in rows if r.get("fallback"))
        if n and fallback >= 0.9 * n:
            if consumed:
                await _refund(sid)
                consumed = False
            await send_message(chat_id, f"Движок не перевёл {fallback} из {n} строк — попытка не списана, попробуйте позже.")
            return

        stem = name.rsplit(".", 1)[0] if "." in name else name
        out_name = f"{stem}_{lang}{out_ext or ext}"
        data = out_text if isinstance(out_text, bytes) else str(out_text).encode("utf-8")
        left = await main.atrials_left(sid)
        left_text = "без лимита" if unlimited else ("—" if left is None else str(left))
        caption = f"Готово: {n} строк, язык {lang}, движок YandexGPT. Осталось попыток: {left_text}"
        await send_document(chat_id, out_name, data, caption)
    except Exception as e:
        if consumed:
            await _refund(sid)
        log.exception("handle_document %s: %s", chat_id, e)
        await send_message(chat_id, f"Ошибка: {str(e)[:300]}")


async def handle_update(update: dict) -> None:
    """Разобрать один update: команды, текст или документ; остальное игнорировать."""
    if not isinstance(update, dict):
        return
    msg = update.get("message")
    if not isinstance(msg, dict):
        return
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    if not isinstance(chat_id, int):
        return
    text = msg.get("text")
    if isinstance(text, str) and text.strip().startswith("/"):
        await handle_command(chat_id, text.strip())
        return
    doc = msg.get("document")
    if isinstance(doc, dict):
        await handle_document(chat_id, doc)
        return
    if isinstance(text, str) and text.strip():
        await send_message(chat_id, "Пришлите файл субтитров (.srt .ass .ssa .vtt .sub .lrc) — переведу. Команды: /help")


async def bot_loop() -> None:
    """Бесконечный long polling getUpdates; без токена просто логирует и выходит."""
    global _http
    if not TG_TOKEN:
        log.info("TELEGRAM_BOT_TOKEN не задан — бот не запущен")
        return
    log.info("Telegram bot: long polling, token=%s… (%d символов), lang=%s, limit=%d МБ", TG_TOKEN[:4], len(TG_TOKEN), TG_DEFAULT_LANG, TG_MAX_FILE_MB)
    offset = 0
    try:
        while True:
            try:
                params = {"offset": offset, "timeout": TG_POLL_TIMEOUT, "allowed_updates": ["message"]}
                resp = await _call("getUpdates", params)
                for upd in (resp.get("result") or []):
                    uid = upd.get("update_id")
                    if isinstance(uid, int) and uid >= offset:
                        offset = uid + 1
                    try:
                        await handle_update(upd)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        log.exception("update %s", uid)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("getUpdates: %s", e)
                await asyncio.sleep(5)
    except asyncio.CancelledError:
        log.info("Telegram bot остановлен")
        raise
    finally:
        if _http is not None and not _http.is_closed:
            try:
                await _http.aclose()
            except Exception:
                pass
        _http = None


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(bot_loop())
