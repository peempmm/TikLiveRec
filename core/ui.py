"""Clean, emoji-free Telegram UI cards and inline keyboards for TikLiveRec."""

from __future__ import annotations

import math
from typing import Any, Optional, Sequence

from telethon import Button

from .config import ARG_PROMPTS, HELP_TEXT
from .util import fmt_dur, html_escape, human_size, progress_bar

WATCHLIST_PER_PAGE = 8


def _short(name: str, limit: int = 16) -> str:
    return name if len(name) <= limit else (name[: limit - 1] + "…")


def user_link(user: str) -> str:
    esc = html_escape(user)
    return f'<a href="https://www.tiktok.com/@{esc}">@{esc}</a>'


def _cb(payload: str) -> bytes:
    """Encode callback_data safely within Telegram's 64-byte limit."""
    return payload.encode("utf-8")[:64]


def _truncate_title(title: str, limit: int = 80) -> str:
    t = title.strip()
    if len(t) > limit:
        t = t[: limit - 1] + "…"
    return html_escape(t)


def webapp_button(text: str, url: str) -> Any:
    """Build a Telegram Mini App inline button compatible with Telethon 1.36–1.46+."""
    from telethon import types

    if hasattr(types, "KeyboardInlineButton") and hasattr(
        types, "InlineButtonTypeWebView"
    ):
        style = (
            types.KeyboardButtonStyle(bg_primary=True)
            if hasattr(types, "KeyboardButtonStyle")
            else None
        )
        return types.KeyboardInlineButton(
            text=text,
            type=types.InlineButtonTypeWebView(url=url),
            style=style,
        )
    if hasattr(types, "KeyboardButtonWebView"):
        return types.KeyboardButtonWebView(text=text, url=url)
    return Button.url(text, url)


# ---------------------------------------------------------------------------
# Main Dashboard / Menu
# ---------------------------------------------------------------------------


def render_menu(
    active_count: int,
    watch_count: int,
    free_bytes: Optional[int],
    webapp_url: str = "",
) -> tuple[str, list[list[Any]]]:
    live_line = (
        f"[REC] Recording: <b>{active_count}</b> channel(s)"
        if active_count > 0
        else "[IDLE] Recording: <b>None</b>"
    )
    disk_str = human_size(free_bytes) if free_bytes is not None else "—"
    text = (
        "<b>TikLiveRec</b>\n"
        f"<blockquote>{live_line}\n"
        f"Watchlist: <b>{watch_count}</b> channel(s)\n"
        f"Free space: <b>{disk_str}</b></blockquote>\n"
        "<i>Send @username or paste a TikTok link in chat</i>"
    )
    status_label = (
        f"● Recording ({active_count})" if active_count > 0 else "Recording status"
    )
    wl_label = f"Watchlist ({watch_count})" if watch_count > 0 else "Watchlist"
    buttons: list[list[Any]] = []
    if webapp_url.strip().startswith("https://"):
        buttons.append([webapp_button("Open Mini App", webapp_url.strip())])
    buttons.extend(
        [
            [
                Button.inline(status_label, data=_cb("st")),
                Button.inline(wl_label, data=_cb("wl:0")),
            ],
            [
                Button.inline("Record live now", data=_cb("ask:rec")),
                Button.inline("+ Add Watchlist", data=_cb("ask:aw")),
            ],
            [
                Button.inline("System status", data=_cb("hl")),
                Button.inline("How to use", data=_cb("hp")),
            ],
        ]
    )
    return text, buttons


# ---------------------------------------------------------------------------
# Active Recordings Status
# ---------------------------------------------------------------------------


def render_status(
    active_details: Sequence[tuple[str, float, int, str]],
    now: float,
) -> tuple[str, list[list[Any]]]:
    if not active_details:
        text = (
            "<b>Recording status</b>\n"
            "<blockquote>No active recordings right now</blockquote>"
        )
        buttons = [
            [
                Button.inline("Watchlist", data=_cb("wl:0")),
                Button.inline("Record live", data=_cb("ask:rec")),
            ],
            [
                Button.inline("↻ Refresh", data=_cb("st")),
                Button.inline("Menu", data=_cb("m")),
            ],
        ]
        return text, buttons

    lines: list[str] = []
    buttons: list[list[Any]] = []
    for u, started, sz, _title in active_details:
        elapsed = fmt_dur(max(0.0, now - started))
        size_part = f" · <code>{human_size(sz)}</code>" if sz > 0 else ""
        lines.append(f"• {user_link(u)} — <code>{elapsed}</code>{size_part}")

    if len(active_details) <= 6:
        for u, _started, _sz, _title in active_details:
            short = _short(u, 14)
            buttons.append(
                [
                    Button.inline(f"60s · @{short}", data=_cb(f"s60:{u}")),
                    Button.inline("Stop", data=_cb(f"stp:{u}")),
                    Button.inline("···", data=_cb(f"u:-1:{u}")),
                ]
            )
    else:
        row: list[Any] = []
        for u, _started, _sz, _title in active_details:
            row.append(
                Button.inline(f"● @{_short(u, 15)}", data=_cb(f"u:-1:{u}"))
            )
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)

    buttons.append(
        [
            Button.inline("↻ Refresh", data=_cb("st")),
            Button.inline("Watchlist", data=_cb("wl:0")),
            Button.inline("Menu", data=_cb("m")),
        ]
    )
    body = "\n".join(lines)
    text = (
        f"<b>[REC] Recording {len(active_details)} channel(s)</b>\n"
        f"<blockquote>{body}</blockquote>"
    )
    return text, buttons


# ---------------------------------------------------------------------------
# Paginated Interactive Watchlist
# ---------------------------------------------------------------------------


def render_watchlist(
    users: Sequence[str],
    active_users: set[str],
    page: int = 0,
    per_page: int = WATCHLIST_PER_PAGE,
) -> tuple[str, list[list[Any]]]:
    total = len(users)
    if total == 0:
        text = (
            "<b>Watchlist</b>\n"
            "<blockquote>No followed channels yet\n"
            "Tap <b>+ Add channel</b> or send <code>@username</code>.</blockquote>"
        )
        buttons = [
            [
                Button.inline("+ Add channel", data=_cb("ask:aw")),
                Button.inline("Menu", data=_cb("m")),
            ]
        ]
        return text, buttons

    ordered = sorted(users, key=lambda u: (0 if u in active_users else 1, u))
    total_pages = max(1, math.ceil(total / per_page))
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    slice_users = ordered[start : start + per_page]

    live_cnt = sum(1 for u in users if u in active_users)
    meta_parts = [f"<b>{total}</b> channel(s)"]
    if live_cnt > 0:
        meta_parts.append(f"recording <b>{live_cnt}</b>")
    if total_pages > 1:
        meta_parts.append(f"page <b>{page + 1}/{total_pages}</b>")

    text = (
        "<b>Watchlist</b>\n"
        f"<blockquote>{'  ·  '.join(meta_parts)}</blockquote>\n"
        "<i>Tap a channel below to record, clip, or remove it</i>"
    )

    buttons: list[list[Any]] = []
    row: list[Any] = []
    for u in slice_users:
        prefix = "● " if u in active_users else ""
        label = f"{prefix}@{_short(u, 15)}"
        row.append(Button.inline(label, data=_cb(f"u:{page}:{u}")))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    if total_pages > 1:
        nav: list[Any] = []
        if page > 0:
            nav.append(Button.inline("‹ Prev", data=_cb(f"wl:{page - 1}")))
        else:
            nav.append(Button.inline("·", data=_cb("noop")))
        nav.append(Button.inline(f"{page + 1} / {total_pages}", data=_cb("noop")))
        if page + 1 < total_pages:
            nav.append(Button.inline("Next ›", data=_cb(f"wl:{page + 1}")))
        else:
            nav.append(Button.inline("·", data=_cb("noop")))
        buttons.append(nav)

    buttons.append(
        [
            Button.inline("+ Add channel", data=_cb("ask:aw")),
            Button.inline("↻ Refresh", data=_cb(f"wl:{page}")),
            Button.inline("Menu", data=_cb("m")),
        ]
    )
    return text, buttons


# ---------------------------------------------------------------------------
# Single Streamer Quick Action Card
# ---------------------------------------------------------------------------


def render_user_card(
    user: str,
    is_watched: bool,
    active_info: Optional[tuple[float, int, str]],
    now: float,
    back_page: Optional[int] = None,
) -> tuple[str, list[list[Any]]]:
    bp = back_page if back_page is not None else -1
    status_lines: list[str] = []
    if active_info is not None:
        started, sz, title = active_info
        elapsed = fmt_dur(max(0.0, now - started))
        size_part = f" · <code>{human_size(sz)}</code>" if sz > 0 else ""
        status_lines.append(f"[REC] Recording · <code>{elapsed}</code>{size_part}")
        if title.strip():
            status_lines.append(f"<i>{_truncate_title(title)}</i>")
    else:
        status_lines.append("Status: Not recording")

    status_lines.append(
        "Watchlist: Followed" if is_watched else "Watchlist: Not followed"
    )
    text = (
        f"<b>{user_link(user)}</b>\n"
        f"<blockquote>{chr(10).join(status_lines)}</blockquote>"
    )

    buttons: list[list[Any]] = []
    if active_info is not None:
        buttons.append(
            [
                Button.inline("Clip 60s", data=_cb(f"s60:{user}")),
                Button.inline("Clip full", data=_cb(f"sn:{user}")),
            ]
        )
        buttons.append(
            [
                Button.inline("Stop recording", data=_cb(f"stp:{user}")),
                Button.inline("↻ Refresh", data=_cb(f"u:{bp}:{user}")),
            ]
        )
    else:
        buttons.append([Button.inline("Record live now", data=_cb(f"rec:{user}"))])

    if is_watched:
        buttons.append(
            [Button.inline("Remove from Watchlist", data=_cb(f"rw:{bp}:{user}"))]
        )
    else:
        buttons.append(
            [Button.inline("+ Add to Watchlist", data=_cb(f"aw:{bp}:{user}"))]
        )

    if back_page is not None and back_page >= 0:
        buttons.append(
            [
                Button.inline("‹ Back to Watchlist", data=_cb(f"wl:{back_page}")),
                Button.inline("Menu", data=_cb("m")),
            ]
        )
    else:
        buttons.append(
            [
                Button.inline("Watchlist", data=_cb("wl:0")),
                Button.inline("Menu", data=_cb("m")),
            ]
        )
    return text, buttons


# ---------------------------------------------------------------------------
# Snap & Stop Pickers
# ---------------------------------------------------------------------------


def render_snap_picker(
    active_details: Sequence[tuple[str, float, int, str]],
    now: float,
) -> tuple[str, list[list[Any]]]:
    if not active_details:
        text = (
            "<b>Snapshot</b>\n"
            "<blockquote>No active recordings right now</blockquote>"
        )
        return text, [[Button.inline("Menu", data=_cb("m"))]]

    lines = [
        f"• {user_link(u)} — <code>{fmt_dur(max(0.0, now - started))}</code>"
        + (f" · <code>{human_size(sz)}</code>" if sz > 0 else "")
        for u, started, sz, _ in active_details
    ]
    text = (
        "<b>Select a channel to clip</b>\n"
        f"<blockquote>{chr(10).join(lines)}</blockquote>"
    )
    buttons: list[list[Any]] = [
        [
            Button.inline(f"60s · @{_short(u, 13)}", data=_cb(f"s60:{u}")),
            Button.inline("Full clip", data=_cb(f"sn:{u}")),
        ]
        for u, *_ in active_details
    ]
    buttons.append(
        [
            Button.inline("↻ Refresh", data=_cb("sp")),
            Button.inline("Menu", data=_cb("m")),
        ]
    )
    return text, buttons


def render_stop_picker(
    active_details: Sequence[tuple[str, float, int, str]],
    now: float,
) -> tuple[str, list[list[Any]]]:
    if not active_details:
        text = (
            "<b>Stop recording</b>\n"
            "<blockquote>No active recordings right now</blockquote>"
        )
        return text, [[Button.inline("Menu", data=_cb("m"))]]

    text = (
        "<b>Select a channel to stop</b>\n"
        "<i>Tap twice to confirm</i>"
    )
    buttons: list[list[Any]] = [
        [
            Button.inline(
                f"Stop @{_short(u, 16)} ({fmt_dur(max(0.0, now - started))})",
                data=_cb(f"stp:{u}"),
            )
        ]
        for u, started, _sz, _ in active_details
    ]
    buttons.append([Button.inline("Menu", data=_cb("m"))])
    return text, buttons


# ---------------------------------------------------------------------------
# Health, Help, Prompts, and Live Notifications
# ---------------------------------------------------------------------------


def render_health(
    free_bytes: Optional[int],
    total_bytes: Optional[int],
    cookie_cnt: int,
    has_session: bool,
    active_cnt: int,
    watch_cnt: int,
    res_mode: str,
    max_part: int,
) -> tuple[str, list[list[Any]]]:
    if free_bytes is not None and total_bytes and total_bytes > 0:
        used_pct = (total_bytes - free_bytes) / total_bytes * 100.0
        disk_block = (
            f"Free space: <b>{human_size(free_bytes)}</b> / {human_size(total_bytes)}\n"
            f"<code>{progress_bar(used_pct)}</code> {used_pct:.0f}%"
        )
    else:
        disk_block = "Disk: <i>unavailable</i>"

    cookie_status = "OK (has sessionid)" if has_session else "WARN (no sessionid)"
    text = (
        "<b>System status</b>\n"
        f"<blockquote>{disk_block}\n"
        f"Cookies: <b>{cookie_cnt}</b> · {cookie_status}\n"
        f"Recording: <b>{active_cnt}</b>  ·  Watchlist: <b>{watch_cnt}</b>\n"
        f"Aspect mode: <code>{html_escape(res_mode)}</code>  ·  Max part: <b>{human_size(max_part)}</b></blockquote>"
    )
    buttons = [
        [
            Button.inline("↻ Refresh", data=_cb("hl")),
            Button.inline("Menu", data=_cb("m")),
        ]
    ]
    return text, buttons


def render_help() -> tuple[str, list[list[Any]]]:
    return HELP_TEXT, [[Button.inline("‹ Back to menu", data=_cb("m"))]]


def render_prompt(cmd: str) -> tuple[str, list[list[Any]]]:
    text = ARG_PROMPTS.get(cmd, "Send <code>@username</code> or paste a TikTok link.")
    buttons = [[Button.inline("× Cancel", data=_cb("cxl"))]]
    return text, buttons


def render_recording_started(
    user: str, title: str = "", auto: bool = False
) -> tuple[str, list[list[Any]]]:
    tag = "  <i>(Auto-Watch)</i>" if auto else ""
    lines = [f"<b>[REC] Started recording {user_link(user)}</b>{tag}"]
    if title.strip():
        lines.append(f"<i>{_truncate_title(title)}</i>")
    lines.append("<blockquote>The video will be sent to this chat as soon as the live ends.</blockquote>")
    buttons = [
        [
            Button.inline("Clip 60s", data=_cb(f"s60:{user}")),
            Button.inline("Stop", data=_cb(f"stp:{user}")),
            Button.inline("···", data=_cb(f"u:-1:{user}")),
        ]
    ]
    return "\n".join(lines), buttons


def render_not_live(
    user: str, is_watched: bool
) -> tuple[str, list[list[Any]]]:
    if is_watched:
        text = (
            f"<b>{user_link(user)}</b> is not live right now\n"
            "<i>Already in Watchlist — will record automatically when live</i>"
        )
        buttons = [
            [
                Button.inline("↻ Check again", data=_cb(f"rec:{user}")),
                Button.inline("Menu", data=_cb("m")),
            ]
        ]
    else:
        text = f"<b>{user_link(user)}</b> is not live right now"
        buttons = [
            [
                Button.inline("+ Add to Watchlist", data=_cb(f"aw:-1:{user}")),
                Button.inline("↻ Check again", data=_cb(f"rec:{user}")),
            ]
        ]
    return text, buttons
