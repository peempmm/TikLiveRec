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
    "TikTok requires login/cookies for this live (status_code 4003110). "
    "Export fresh browser cookies to asset/cookies.json or asset/cookies.txt "
    "(or pass --cookies)."
)

HELP_TEXT = (
    "📖 Commands\n"
    "/rec @username — record a live stream right now\n"
    "/stop @username — stop an active recording and send partial video\n"
    "/snap [@username] [sec] — snapshot a live recording (optional last N seconds)\n"
    "/watchlist — show monitored streamers\n"
    "/addwatch @username — auto-record when this streamer goes live\n"
    "/removewatch @username — remove from watchlist\n"
    "/status — active recordings with live controls\n"
    "/health — disk space, cookies, and bot diagnostics\n"
    "/help — show this message"
)

ARG_PROMPTS: dict[str, str] = {
    "rec": "Send the TikTok username to record (e.g. @username)",
    "stop": "Send the TikTok username to stop recording",
    "snap": "Send the TikTok username to snapshot (optional: @username 60)",
    "watch": "Send the TikTok username to add to the watchlist (e.g. @username)",
    "addwatch": "Send the TikTok username to add to the watchlist (e.g. @username)",
    "removewatch": "Send the TikTok username to remove from the watchlist (e.g. @username)",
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
