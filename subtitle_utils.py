import os
import re
import unicodedata
from typing import Dict, List, Optional, Tuple

_SRT_TS_DOT_RE = re.compile(r"^(\d{2}):(\d{2}):(\d{2})[.,](\d{3})$")

ASS_TAG_RE = re.compile(r"\{\\[^}]*\}")

BRACE_RE = re.compile(r"\{[^}]*\}")

_NUM_LINE_RE = re.compile(r"^\s*[\[\(]?(\d{1,4})[\]\)]?\s*[\.\)\:\-–—]\s+(.+)$")

_NUM_LINE_RE2 = re.compile(r"^\s*(\d{1,4})\s*[\.\)\:\-–—]\s*(.+)$")

_NOISE_RE = re.compile(r"^(вот|перевод|итого|примечан|note|translation|here)", re.I)

_UNTRANSLATED_WHITELIST_RE = re.compile(r"\b(?:Wi-?Fi|COVID|iPhone|iPad|Android|URL|HTTP|HTTPS|API|PDF|USB|HTML|CSS|JS|SEO|GPS|VPN|OK|DVD|TV|PC|ID|IT)\b", re.I)

def strip_ass_tags(t):
    return ASS_TAG_RE.sub("", t)

def count_ass_tags(t):
    return len(ASS_TAG_RE.findall(t))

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
        s = re.sub(r"^\s*[\[\(](\d{1,4})[\]\)]\s*", r"\1. ", s)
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
                _cand = (by_num[last_num] + " " + s).strip()
                if len(_cand) <= max(len(by_num[last_num]) * 2 + 40, 240):
                    by_num[last_num] = _cand
            continue
        if not started:
            plain.append(s)
    if len(by_num) == expected and set(by_num) == set(range(1, expected + 1)):
        return [by_num[i] for i in range(1, expected + 1)]
    if not by_num and len(plain) == expected:
        return plain
    return None

def auto_wrap(text: str, max_chars: int = 42, is_ass: bool = False) -> str:
    visible = BRACE_RE.sub("", text)
    if len(visible) <= max_chars:
        return text
    words = visible.split()
    if len(words) < 2:
        return _hard_wrap(text, max_chars, is_ass)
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

def _hard_wrap(text: str, max_chars: int, is_ass: bool = False) -> str:
    visible = BRACE_RE.sub("", text)
    if len(visible) <= max_chars:
        return text
    if " " in visible.strip() and not is_ass:
        return text
    sep = "\\N" if is_ass else "\n"
    parts, cur, count, i = [], [], 0, 0
    while i < len(text):
        m = BRACE_RE.match(text, i)
        if m:
            cur.append(m.group(0))
            i = m.end()
            continue
        ch = text[i]
        cur.append(ch)
        if not ch.isspace():
            count += 1
        if count >= max_chars:
            parts.append("".join(cur))
            cur, count = [], 0
        i += 1
    if cur:
        parts.append("".join(cur))
    return sep.join(p.strip() for p in parts if p.strip())

def detect_untranslated(text: str, target_lang: str) -> bool:
    if not text.strip():
        return False
    # скобки с латинским оригиналом (Связи (Connections)) — не признак непереведённого
    _t = re.sub(r"\([^()]*[A-Za-z][^()]*\)", " ", text)
    cleaned = _UNTRANSLATED_WHITELIST_RE.sub("", _t)
    if target_lang == "ru":
        _letters = [c for c in cleaned if c.isalpha()]
        if not _letters:
            return False
        _latin = sum(1 for c in _letters if "a" <= c.lower() <= "z")
        return (_latin / len(_letters)) > 0.5
    if target_lang == "en":
        return bool(re.search(r"[\u0400-\u04FF\u3040-\u30FF\uAC00-\uD7AF]{2,}", cleaned))
    return bool(re.search(r"[\u0400-\u04FF\u3040-\u30FF\uAC00-\uD7AF]{3,}", cleaned))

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

def normalize_srt_timestamps(text: str) -> str:
    return _SRT_TS_DOT_RE.sub(r"\1,\2", text)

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

def _strip_n(s):
    return s.replace(r"\N", " ") if isinstance(s, str) else s


def calculate_cps(text: str, duration_ms: float) -> float:
    return len(text) / (duration_ms / 1000.0) if duration_ms > 0 else 0.0
