import os
import asyncio
import tempfile
import subprocess
import logging
from typing import Optional, List, Tuple

from openai import AsyncOpenAI

log = logging.getLogger("media")

WHISPER_MODEL = os.getenv("WHISPER_MODEL", "openai/whisper-large-v3-turbo")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
WHISPER_MAX_SIZE = 25 * 1024 * 1024
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".flv", ".wmv"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac", ".opus"}

_whisper_client: Optional[AsyncOpenAI] = None
if OPENAI_API_KEY:
    _whisper_client = AsyncOpenAI(api_key=OPENAI_API_KEY)


def _run_ffmpeg(video_path: str, audio_path: str) -> None:
    cmd = ["ffmpeg", "-i", video_path, "-vn", "-acodec", "pcm_s16le",
           "-ar", "16000", "-ac", "1", "-f", "wav", audio_path,
           "-y", "-loglevel", "error"]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr[:500]}")


async def _transcribe_wav(wav_path: str, target_lang: Optional[str] = None) -> List[dict]:
    if not _whisper_client:
        raise RuntimeError("OPENAI_API_KEY не задан — транскрипция недоступна")
    size = os.path.getsize(wav_path)
    if size > WHISPER_MAX_SIZE:
        raise ValueError(f"Аудио {size // (1024*1024)} МБ превышает лимит Whisper.")
    kwargs = {"model": WHISPER_MODEL, "response_format": "verbose_json",
              "timestamp_granularities": ["segment"]}
    if target_lang:
        kwargs["language"] = target_lang.split("-")[0]
    with open(wav_path, "rb") as f:
        resp = await _whisper_client.audio.transcriptions.create(file=f, **kwargs)
    segments = []
    for seg in getattr(resp, "segments", []) or []:
        start = getattr(seg, "start", None)
        end = getattr(seg, "end", None)
        text = getattr(seg, "text", "").strip()
        if start is None or end is None or not text:
            continue
        segments.append({"start": float(start), "end": float(end), "text": text})
    if not segments and getattr(resp, "text", ""):
        segments = [{"start": 0.0, "end": 0.0, "text": resp.text.strip()}]
    return segments


def _seconds_to_srt_ts(sec: float) -> str:
    total_ms = int(sec * 1000)
    return f"{total_ms // 3600000:02d}:{(total_ms % 3600000) // 60000:02d}:{(total_ms % 60000) // 1000:02d},{total_ms % 1000:03d}"


def segments_to_srt(segments: List[dict]) -> str:
    lines = []
    for i, seg in enumerate(segments, 1):
        lines.append(str(i))
        lines.append(f"{_seconds_to_srt_ts(seg['start'])} --> {_seconds_to_srt_ts(seg['end'])}")
        lines.append(seg["text"].strip())
        lines.append("")
    return "\n".join(lines).strip() + "\n"


async def video_to_srt(video_bytes: bytes, filename: str,
                       target_lang: Optional[str] = None) -> Tuple[bytes, str]:
    ext = "." + filename.rsplit(".", 1)[-1].lower()
    if ext not in VIDEO_EXTS and ext not in AUDIO_EXTS:
        raise ValueError(f"Неподдерживаемый формат: {ext}")
    if not _whisper_client:
        raise RuntimeError("Whisper не настроен: добавьте OPENAI_API_KEY")
    fd_in, input_path = tempfile.mkstemp(suffix=ext)
    with os.fdopen(fd_in, "wb") as f:
        f.write(video_bytes)
    fd_aud, audio_path = tempfile.mkstemp(suffix=".wav")
    os.close(fd_aud)
    try:
        await asyncio.to_thread(_run_ffmpeg, input_path, audio_path)
        segments = await _transcribe_wav(audio_path, target_lang)
        if not segments:
            raise ValueError("Whisper не вернул ни одного сегмента")
        return segments_to_srt(segments).encode("utf-8"), f"Распознано сегментов: {len(segments)}"
    finally:
        for p in (input_path, audio_path):
            try:
                if os.path.exists(p):
                    os.unlink(p)
            except Exception:
                pass
