# TikLiveRec v6 — TikTok Live Recorder Bot

A Telegram bot (Python + Telethon MTProto + ffmpeg) that records TikTok Live automatically. Everything is controlled through one clean command: **`/menu`**. It can upload videos larger than 50 MB (up to ~2 GB per part).

## v6 Highlights

### 1. Simple single-command usage (`/menu`)
- **Only one command: `/menu`** — all features are controlled with buttons in the same message, without spamming the chat.
  - **Recording status:** see live recordings in progress (duration + size in MB) with buttons to clip 60s / clip the full recording / stop recording.
  - **Watchlist:** 8 channels per page (tap `‹ Previous` / `Next ›` to edit the same message), with active recordings pinned to the top. Tap a channel name to record, clip, or remove it.
  - **Record live now / + Add to Watchlist:** tap, then send `@username` or a TikTok link (multiple channels at once are supported).
  - **System status:** view the disk space bar, cookies status, and settings.
- **Chat shortcut:** paste `@username` or a link like `https://www.tiktok.com/@.../live` directly in chat, and the bot immediately shows action buttons.
- **Zero-Spam:** `/menu` edits the same message on every page, live-check status updates in a single message, and Snapshot automatically deletes the "preparing…" message once the clip is sent.

### 2. Fixes for failed recording / missing thumbnails / distorted live aspect ratio
- **More reliable recording:** uses `streamData` from the API directly, does not re-request HTML for offline channels, automatically switches stream fallback (`H.264 HLS → H.264 FLV → HEVC`), and passes `Cookie`/`Referer`/`Origin` + `-rw_timeout 15s` to `ffmpeg`.
- **Thumbnail on every video:** generates and attaches a JPEG thumbnail (`<= 320px`, `<= 195 KB`) for every part, plus `+faststart` and `hvc1`.
- **Correct live aspect ratio:** pins the highest HLS variant + scans keyframes to detect aspect-ratio changes (e.g. PK Battle / screen rotation), then splits parts with `-c copy` (`auto` mode) or re-encodes with letterboxing so the picture is not stretched, and reads real SAR and rotation values.

---

## Install & Run

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp asset/config.example.json asset/config.json
# Edit asset/config.json and set token, api_id, api_hash, and allow (your Telegram User ID)
```

Requires `ffmpeg` and `ffprobe` in `PATH`.

```bash
.venv/bin/python main.py
# Or run in the background (uses flock to prevent duplicate instances):
./run_bg.sh
```

Local runtime files (`asset/config.json`, `asset/watchlist.json`, `asset/cookies.txt`, `asset/state/`, `asset/recordings/`, `asset/logs/`) are not tracked in Git.

---

## Run Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```
