"""Shared username, command, formatting, and security helpers."""

from __future__ import annotations

import html
import os
from typing import Any, Iterable, Optional

from .config import USER_RE
from .log import LOG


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


def part_limit(mb: int) -> int:
    return (mb << 20) if mb > 0 else (1900 << 20)


def caption(user: str, size: int, dur: float, part: int, parts: int) -> str:
    text = (
        f"🎥 #{user} — Live Recording\n"
        f"⏱ Time: {fmt_dur(dur)}\n"
        f"📦 Size: {human_size(size)}"
    )
    if parts > 1:
        text += f"\n📎 Part {part}/{parts}"
    return text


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
