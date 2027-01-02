"""Static configuration, paths, and runtime settings for TikLiveRec."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

# Project root (folder containing main.py) and asset directory.
ROOT = Path(__file__).resolve().parent.parent
ASSET = ROOT / "asset"

CONFIG_FILE = ASSET / "config.json"
WATCHLIST_FILE = ASSET / "watchlist.json"
COOKIE_FILE = ASSET / "cookies.txt"
COOKIE_JSON = ASSET / "cookies.json"
RECORDINGS = ASSET / "recordings"
STATE = ASSET / "state"
LOGS = ASSET / "logs"

LIVE_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

LIVE_HEADERS: dict[str, str] = {
    "User-Agent": LIVE_UA,
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,image/apng,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.tiktok.com/",
    "Origin": "https://www.tiktok.com",
}

# Media & Telegram limits.
ALBUM_MAX = 10
MIN_FREE_BYTES = 100 * 1024 * 1024  # 100 MiB safety floor
UPLOAD_PART_SIZE = 512 * 1024
MAX_FILE_PARTS = 4000
MAX_UPLOAD_BYTES = UPLOAD_PART_SIZE * MAX_FILE_PARTS
MAX_PART_BYTES = 1900 << 20
THUMB_MAX_DIM = 320
THUMB_MAX_BYTES = 195 * 1024  # Telegram thumbnail limit is 200 KB
COLLAGE_CELL_SCALE = (
    "scale=360:480:force_original_aspect_ratio=increase,crop=360:480"
)
PREVIEW_FRAME_SCALE = COLLAGE_CELL_SCALE
DELETE_AFTER_SEND = True

# Strict TikTok username validation:
# - 2..40 chars, must start with alphanumeric or underscore
# - forbids ".." (blocks path traversal like "../" or "..")
# - forbids leading "-" or "."
USER_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_][A-Za-z0-9_.\-]{1,39}$")

RESTRICTED_HINT = (
    "This live requires a logged-in account (TikTok 4003110) — "
    "please update cookies in asset/cookies.json or asset/cookies.txt"
)

HELP_TEXT = (
    "<b>How to use</b>\n\n"
    "<blockquote>Send /menu to open the main menu and control everything with buttons</blockquote>\n\n"
    "<b>Chat shortcuts</b>\n"
    "• Send <code>@username</code> or paste a TikTok link directly in chat to record, clip, or manage a channel\n"
    "• Send multiple names at once (separated by spaces or new lines) to add them to Watchlist together\n\n"
    "<b>Main menu (/menu)</b>\n"
    "• <b>Recording status</b> — view active recordings, clip 60s / full clip, or stop recording\n"
    "• <b>Watchlist</b> — view and manage followed channels with pages\n"
    "• <b>Record live now</b> — start recording a live immediately\n"
    "• <b>+ Add Watchlist</b> — add channels for automatic recording\n"
    "• <b>System status</b> — check disk space and cookie status"
)

ARG_PROMPTS: dict[str, str] = {
    "rec": (
        "<b>Record live now</b>\n"
        "Send <code>@username</code> or paste a TikTok link."
    ),
    "addwatch": (
        "<b>Add to Watchlist</b>\n"
        "Send <code>@username</code> or a TikTok link. <i>(You can send multiple at once)</i>"
    ),
}


@dataclass
class Settings:
    """Runtime configuration resolved from config.json, environment, and CLI."""

    token: str = ""
    api_id: int = 0
    api_hash: str = ""
    allow: set[int] = field(default_factory=set)
    allow_all: bool = False
    recordings_dir: Path = RECORDINGS
    watchlist_file: Path = WATCHLIST_FILE
    state_dir: Path = STATE
    logs_dir: Path = LOGS
    session_id: str = ""
    cookies: str = ""
    poll_interval: int = 180
    poll_delay: float = 2.0
    max_part_bytes: int = MAX_PART_BYTES
    delete_after_send: bool = DELETE_AFTER_SEND
    # How to handle mid-stream resolution / aspect-ratio changes (e.g. PK battles):
    #   "auto"     -> lossless split at resolution boundaries (re-encode if flickering)
    #   "split"    -> always lossless split at resolution boundaries
    #   "reencode" -> re-encode onto a uniform letterboxed/pillarboxed canvas
    #   "off"      -> single fast remux without resolution-change splitting
    res_change_mode: str = "auto"
    upload_workers: int = 2
