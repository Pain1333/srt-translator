"""Распознавание речи: видео/аудио -> SRT.

Провайдер: любой OpenAI-совместимый ASR (по умолчанию Groq, whisper-large-v3-turbo).
Аудио извлекается ffmpeg, режется на фрагменты ASR_CHUNK_SEC и распознаётся по частям,
поэтому длинные записи (1-2 часа) не упираются в лимит размера запроса.
"""
from __future__ import annotations

import asyncio
import glob
import logging
import os
import shutil
import subprocess
import tempfile
from typing import List, Optional, Tuple

from openai import AsyncOpenAI

log = logging.getLogger("media")

# ---------- настройки ----------
GROQ_API_KEY = (os.getenv("GROQ_API_KEY") or "").strip()
OPENAI_API_KEY = (os.getenv("OPENAI_API_KEY") or "").strip()
ASR_API_KEY = GROQ_API_KEY or OPENAI_API_KEY
ASR_BASE_URL = (os.getenv("GROQ_BASE") or os.getenv("ASR_BASE_URL")
                or "https://api.groq.com/openai/v1").rstrip("/")
ASR_MODEL = (os.getenv("GROQ_MODEL") or os.getenv("ASR_MODEL")
             or "whisper-large-v3-turbo").strip()
ASR_LANG = (os.getenv("ASR_LANG") or "").strip()
ASR_CHUNK_SEC = max(30, int(os.getenv("ASR_CHUNK_SEC", "600") or 600))
ASR_MAX_SEC = max(60, int(os.getenv("ASR_MAX_SEC", "14400") or 14400))
ASR_MAX_CHARS = max(10, int(os.getenv("ASR_MAX_CHARS", "42") or 42))
ASR_TIMEOUT = float(os.getenv("ASR_TIMEOUT", "180") or 180)
ASR_RETRIES = max(0, int(os.getenv("ASR_RETRIES", "2") or 2))

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".flv", ".wmv", ".ts", ".mpg", ".mpeg"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac", ".opus",
              ".amr", ".wma", ".3gp", ".aiff", ".aif", ".caf", ".m4b", ".oga"}
ALL_EXTS = VIDEO_EXTS | AUDIO_EXTS

_client: Optional[AsyncOpenAI] = None
if ASR_API_KEY:
    _client = AsyncOpenAI(api_key=ASR_API_KEY, base_url=ASR_BASE_URL,
                          timeout=ASR_TIMEOUT, max_retries=0)


# ---------- ffmpeg ----------
def _ffmpeg() -> str:
    return os.getenv("FFMPEG_BIN", "ffmpeg")


def _ffprobe() -> str:
    return os.getenv("FFPROBE_BIN", "ffprobe")


def _run(cmd: List[str], timeout: float = 1800) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _duration(path: str) -> float:
    """Длительность файла в секундах; 0.0 если определить не удалось."""
    try:
        r = _run([_ffprobe(), "-v", "error", "-show_entries", "format=duration",
                  "-of", "default=noprint_wrappers=1:nokey=1", path], timeout=60)
        if r.returncode == 0 and r.stdout.strip():
            return max(0.0, float(r.stdout.strip()))
    except Exception as e:
        log.warning("ffprobe duration: %s", e)
    return 0.0


def _extract_and_split(src: str, outdir: str, chunk_sec: int) -> List[str]:
    """Извлекает аудио и сразу режет его на фрагменты chunk_sec секунд."""
    pattern = os.path.join(outdir, "chunk_%04d.mp3")
    cmd = [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-i", src,
           "-vn", "-ac", "1", "-ar", "16000",
           "-c:a", "libmp3lame", "-b:a", "32k",
           "-f", "segment", "-segment_time", str(chunk_sec),
           "-reset_timestamps", "1", pattern, "-y"]
    r = _run(cmd)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg: {(r.stderr or '')[:400]}")
    return sorted(glob.glob(os.path.join(outdir, "chunk_*.mp3")))


# ---------- распознавание ----------
def _segments_of(resp) -> List[dict]:
    out: List[dict] = []
    for seg in getattr(resp, "segments", None) or []:
        s = getattr(seg, "start", None)
        e = getattr(seg, "end", None)
        t = (getattr(seg, "text", "") or "").strip()
        if s is None or e is None or not t:
            continue
        out.append({"start": float(s), "end": float(e), "text": t})
    if not out:
        t = (getattr(resp, "text", "") or "").strip()
        if t:
            out = [{"start": 0.0, "end": 0.0, "text": t}]
    return out


async def _transcribe_chunk(path: str) -> List[dict]:
    if _client is None:
        raise RuntimeError("Распознавание не настроено: добавьте GROQ_API_KEY (console.groq.com)")
    kwargs = {"model": ASR_MODEL, "response_format": "verbose_json"}
    if ASR_LANG:
        kwargs["language"] = ASR_LANG.split("-")[0]
    last: Optional[Exception] = None
    for attempt in range(ASR_RETRIES + 1):
        try:
            with open(path, "rb") as f:
                resp = await _client.audio.transcriptions.create(file=f, **kwargs)
            return _segments_of(resp)
        except Exception as e:
            last = e
            log.warning("ASR %s: попытка %d/%d — %s",
                        os.path.basename(path), attempt + 1, ASR_RETRIES + 1, e)
            if attempt < ASR_RETRIES:
                await asyncio.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"ASR: {last}")


# ---------- сборка SRT ----------
def _seconds_to_srt_ts(sec: float) -> str:
    total_ms = int(max(0.0, sec) * 1000)
    return (f"{total_ms // 3600000:02d}:{(total_ms % 3600000) // 60000:02d}:"
            f"{(total_ms % 60000) // 1000:02d},{total_ms % 1000:03d}")


def _split_long(segments: List[dict], max_chars: int) -> List[dict]:
    """Делит длинные реплики на части, распределяя время пропорционально длине."""
    out: List[dict] = []
    for seg in segments:
        text = " ".join((seg.get("text") or "").split())
        start, end = float(seg.get("start") or 0.0), float(seg.get("end") or 0.0)
        if not text:
            continue
        if len(text) <= max_chars or end <= start:
            out.append({"start": start, "end": end, "text": text})
            continue
        parts: List[str] = []
        cur: List[str] = []
        for w in text.split():
            cand = " ".join(cur + [w]).strip()
            if cur and len(cand) > max_chars:
                parts.append(" ".join(cur))
                cur = [w]
            else:
                cur.append(w)
        if cur:
            parts.append(" ".join(cur))
        total = sum(len(p) for p in parts) or 1
        t = start
        for p in parts:
            share = (end - start) * (len(p) / total)
            out.append({"start": t, "end": min(end, t + share), "text": p})
            t += share
    return out


def segments_to_srt(segments: List[dict]) -> str:
    lines: List[str] = []
    for i, seg in enumerate(segments, 1):
        lines.append(str(i))
        lines.append(f"{_seconds_to_srt_ts(seg['start'])} --> {_seconds_to_srt_ts(seg['end'])}")
        lines.append((seg.get("text") or "").strip())
        lines.append("")
    return "\n".join(lines).strip() + "\n"


# ---------- публичная функция ----------
async def video_to_srt(video_bytes: bytes, filename: str,
                       target_lang: Optional[str] = None) -> Tuple[bytes, str]:
    """Видео/аудио -> SRT. target_lang не используется для распознавания:
    язык исходной речи задаётся ASR_LANG, иначе определяется автоматически."""
    ext = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in (filename or "") else ""
    if ext not in ALL_EXTS:
        raise ValueError(f"Неподдерживаемый формат: {ext or filename}")
    if _client is None:
        raise RuntimeError("Распознавание не настроено: добавьте GROQ_API_KEY (console.groq.com)")

    workdir = tempfile.mkdtemp(prefix="asr_")
    src = os.path.join(workdir, "input" + (ext or ".bin"))
    try:
        with open(src, "wb") as f:
            f.write(video_bytes)
        dur = await asyncio.to_thread(_duration, src)
        if dur and dur > ASR_MAX_SEC:
            raise ValueError(f"Запись длиннее {ASR_MAX_SEC // 60} мин — разбейте на части")
        chunks = await asyncio.to_thread(_extract_and_split, src, workdir, ASR_CHUNK_SEC)
        if not chunks:
            raise RuntimeError("ffmpeg не извлёк аудио — проверьте файл")
        segments: List[dict] = []
        offset = 0.0
        for ch in chunks:
            part = await _transcribe_chunk(ch)
            for s in part:
                segments.append({"start": s["start"] + offset,
                                 "end": s["end"] + offset,
                                 "text": s["text"]})
            offset += (await asyncio.to_thread(_duration, ch)) or ASR_CHUNK_SEC
        if not segments:
            raise ValueError("Речь не распознана — возможно, в записи нет голоса")
        segments = _split_long(segments, ASR_MAX_CHARS)
        srt = segments_to_srt(segments).encode("utf-8")
        info = (f"Распознано {int(dur // 60)} мин {int(dur % 60)} с · "
                f"{len(segments)} реплик · {ASR_MODEL} · фрагментов: {len(chunks)}")
        return srt, info
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
