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
WEBAPP_DIR = ROOT / "webapp"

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
    "<b>Help</b>\n\n"
    "<blockquote><b>Quickest way:</b> Send <code>@username</code> or paste a "
    "TikTok link directly in chat. The bot will show action buttons immediately.</blockquote>\n\n"
    "<b>Main commands</b>\n"
    "• /menu — Open the main menu\n"
    "• /status — Show active recordings with clip/stop buttons\n"
    "• /watchlist — Manage your watchlist with buttons\n"
    "• /rec <code>@user</code> — Record a live immediately\n"
    "• /snap <code>@user [seconds]</code> — Capture a clip while recording\n"
    "• /stop <code>@user</code> — Stop recording and send the file\n"
    "• /addwatch <code>@user1 @user2</code> — Add to Watchlist (multiple allowed)\n"
    "• /removewatch <code>@user</code> — Remove from Watchlist\n"
    "• /health — Show disk space and system status"
)

ARG_PROMPTS: dict[str, str] = {
    "rec": (
        "<b>Record live now</b>\n"
        "Send <code>@username</code> or paste a TikTok link."
    ),
    "stop": (
        "<b>Stop recording</b>\n"
        "Send the <code>@username</code> you want to stop."
    ),
    "snap": (
        "<b>Capture while recording</b>\n"
        "Send <code>@username</code> (or <code>@username 60</code> for the last 60 seconds)."
    ),
    "watch": (
        "<b>Add to Watchlist</b>\n"
        "Send <code>@username</code> or a TikTok link. <i>(You can send multiple at once)</i>"
    ),
    "addwatch": (
        "<b>Add to Watchlist</b>\n"
        "Send <code>@username</code> or a TikTok link. <i>(You can send multiple at once)</i>"
    ),
    "removewatch": (
        "<b>Remove from Watchlist</b>\n"
        "Send the <code>@username</code> to remove. <i>(You can send multiple at once)</i>"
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
    max_part_bytes: int = 1900 << 20
    delete_after_send: bool = DELETE_AFTER_SEND
    # How to handle mid-stream resolution / aspect-ratio changes (e.g. PK battles):
    #   "auto"     -> lossless split at resolution boundaries (re-encode if flickering)
    #   "split"    -> always lossless split at resolution boundaries
    #   "reencode" -> re-encode onto a uniform letterboxed/pillarboxed canvas
    #   "off"      -> single fast remux without resolution-change splitting
    res_change_mode: str = "auto"
    upload_workers: int = 2
    # Telegram Mini App (embedded aiohttp web server):
    webapp_url: str = ""  # Public HTTPS URL (e.g. https://bot.example.com or Cloudflare Tunnel)
    webapp_host: str = "127.0.0.1"
    webapp_port: int = 8080
