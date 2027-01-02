"""Shared username, command, formatting, and security helpers."""

from __future__ import annotations

import html
import os
import re
from typing import Any, Iterable, Optional

from .config import MAX_PART_BYTES, USER_RE
from .log import LOG

_TIKTOK_URL_USER_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.)?tiktok\.com/@([A-Za-z0-9_.\-]{2,40})(?:[/?#]|$)",
    re.IGNORECASE,
)


def trim_at(s: str) -> str:
    return s[1:] if s.startswith("@") else s


def norm_user(s: str) -> Optional[str]:
    """Validate and normalize a TikTok username to lowercase.

    Rejects path traversal sequences (".."), leading dots/hyphens, whitespace,
    and characters outside TikTok's allowed username charset.
    """
    if not isinstance(s, str):
        return None
    cleaned = trim_at(s.strip()).lower()
    if USER_RE.fullmatch(cleaned) is None:
        return None
    return cleaned


def extract_username(token: str) -> Optional[str]:
    """Extract and validate a TikTok username from @name, name, or a TikTok URL."""
    if not isinstance(token, str):
        return None
    raw = token.strip().strip("<>()[]\"',;")
    if not raw:
        return None
    m = _TIKTOK_URL_USER_RE.search(raw)
    if m:
        return norm_user(m.group(1))
    return norm_user(raw)


def extract_usernames(text: str) -> list[str]:
    """Extract unique valid TikTok usernames from text (supports URLs & bulk lists)."""
    if not isinstance(text, str):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[\s,;]+", text.strip()):
        if not part:
            continue
        u = extract_username(part)
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def parse_command(text: str) -> tuple[str, str]:
    """Parse '/cmd@BotName arg1 arg2' -> ('/cmd', 'arg1 arg2')."""
    parts = text.strip().split(None, 1)
    if not parts:
        return "", ""
    cmd = parts[0].lower().split("@", 1)[0]
    arg = parts[1].strip() if len(parts) > 1 else ""
    return cmd, arg


def allow_set(raw: Any) -> set[int]:
    """Parse an allowlist from a comma-separated string or iterable of IDs."""
    out: set[int] = set()
    if raw is None or raw == "":
        return out
    items: Iterable[Any]
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, (list, tuple, set)):
        items = raw
    elif isinstance(raw, int):
        items = [raw]
    else:
        LOG.warning("ignoring invalid allowlist value %r", raw)
        return out
    for part in items:
        s = str(part).strip()
        if not s:
            continue
        try:
            out.add(int(s))
        except ValueError:
            LOG.warning("ignoring invalid user id %r", part)
    return out


def human_size(n: int) -> str:
    k = 1024
    if n >= k * k * k:
        return f"{n / k / k / k:.2f} GB"
    if n >= k * k:
        return f"{n / k / k:.1f} MB"
    if n >= k:
        return f"{n / k:.0f} KB"
    return f"{n} B"


def fmt_dur(dur: float) -> str:
    total = max(0, int(round(dur)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m {s:02d}s"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def progress_bar(pct: float, width: int = 10) -> str:
    """Render a compact unicode progress bar (e.g. '▓▓▓▓░░░░░░')."""
    clamped = max(0.0, min(100.0, pct))
    filled = int(round(clamped / 100.0 * width))
    return "▓" * filled + "░" * (width - filled)


def part_limit(mb: int) -> int:
    return min(mb << 20, MAX_PART_BYTES) if mb > 0 else MAX_PART_BYTES


def caption(user: str, size: int, dur: float, part: int, parts: int) -> str:
    meta = f"{fmt_dur(dur)}  ·  {human_size(size)}"
    if parts > 1:
        meta += f"  ·  Part {part}/{parts}"
    return f"@{user}\n{meta}\n#{user}"


def caption_html(
    user: str, size: int, dur: float, part: int, parts: int, title: str = ""
) -> str:
    u_esc = html.escape(user, quote=False)
    meta = f"{fmt_dur(dur)}  ·  {human_size(size)}"
    if parts > 1:
        meta += f"  ·  Part {part}/{parts}"
    lines = [f"<b>@{u_esc}</b>"]
    if title.strip():
        short_title = title.strip()
        if len(short_title) > 90:
            short_title = short_title[:89] + "…"
        lines.append(f"<i>{html.escape(short_title, quote=False)}</i>")
    lines.append(f"<blockquote>{meta}</blockquote>")
    lines.append(f"#{u_esc}")
    return "\n".join(lines)


def sanitize_header(value: str) -> str:
    """Remove CR/LF to prevent HTTP header injection in ffmpeg -headers."""
    return value.replace("\r", "").replace("\n", "").strip()


def format_ffmpeg_headers(headers: dict[str, str]) -> str:
    """Format a dict of HTTP headers for ffmpeg's -headers option."""
    lines: list[str] = []
    for k, v in headers.items():
        if k.lower() == "user-agent":
            # Passed separately via -user_agent.
            continue
        ck = sanitize_header(str(k))
        cv = sanitize_header(str(v))
        if ck and cv:
            lines.append(f"{ck}: {cv}")
    return ("\r\n".join(lines) + "\r\n") if lines else ""


def html_escape(text: str) -> str:
    return html.escape(text, quote=False)


def safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def file_exists(path: str) -> bool:
    return bool(path) and os.path.isfile(path)


def file_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0
