"""Embedded aiohttp server and Telegram WebApp (Mini App) REST API."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import parse_qsl

from aiohttp import web

from .config import WEBAPP_DIR
from .log import LOG
from .util import extract_username, extract_usernames, human_size, norm_user, safe_int

if TYPE_CHECKING:
    from .bot import App

_INIT_DATA_MAX_AGE = 86400  # 24 hours


def verify_telegram_init_data(
    init_data: str,
    bot_token: str,
    max_age_sec: int = _INIT_DATA_MAX_AGE,
    now: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    """Verify Telegram WebApp initData using official HMAC-SHA256 specification.

    Returns the parsed user dict (at minimum containing int 'id') if valid,
    or None if missing, tampered, or expired.
    """
    if not init_data or not bot_token:
        return None
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", "")
    if not received_hash:
        return None

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(
        b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256
    ).digest()
    expected_hash = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected_hash, received_hash):
        return None

    auth_date = safe_int(pairs.get("auth_date"), 0)
    current = time.time() if now is None else now
    if auth_date <= 0 or (current - auth_date) > max_age_sec or (auth_date - current) > 300:
        return None

    raw_user = pairs.get("user", "")
    if not raw_user:
        return None
    try:
        user_obj = json.loads(raw_user)
    except ValueError:
        return None
    if not isinstance(user_obj, dict) or not user_obj.get("id"):
        return None
    try:
        user_obj["id"] = int(user_obj["id"])
    except (TypeError, ValueError):
        return None
    return user_obj


class MiniAppServer:
    """Serves the Telegram Mini App frontend and authenticated control API."""

    def __init__(
        self,
        app: "App",
        bot_token: str,
        host: str = "127.0.0.1",
        port: int = 8080,
        static_dir: Path = WEBAPP_DIR,
    ) -> None:
        self.bot_app = app
        self.bot_token = bot_token
        self.host = host
        self.port = port
        self.static_dir = static_dir
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None

    def build_web_app(self) -> web.Application:
        wapp = web.Application()
        wapp.router.add_get("/", self.handle_index)
        wapp.router.add_get("/healthz", self.handle_healthz)
        wapp.router.add_get("/api/state", self.handle_state)
        wapp.router.add_post("/api/rec", self.handle_rec)
        wapp.router.add_post("/api/stop", self.handle_stop)
        wapp.router.add_post("/api/snap", self.handle_snap)
        wapp.router.add_post("/api/watchlist/add", self.handle_watch_add)
        wapp.router.add_post("/api/watchlist/remove", self.handle_watch_remove)
        wapp.router.add_post("/api/check", self.handle_check)
        return wapp

    async def start(self) -> None:
        wapp = self.build_web_app()
        self._runner = web.AppRunner(wapp, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port)
        await self._site.start()
        LOG.info("Mini App server listening on http://%s:%d", self.host, self.port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    # -- auth & helpers --------------------------------------------------------

    def _authenticate(
        self, request: web.Request
    ) -> tuple[Optional[dict[str, Any]], Optional[web.Response]]:
        init_data = request.headers.get("X-Telegram-Init-Data", "").strip()
        user = verify_telegram_init_data(init_data, self.bot_token)
        if user is None:
            return None, web.json_response(
                {"ok": False, "error": "Please open this via the Telegram Mini App"},
                status=401,
            )
        if not self.bot_app.allowed(user["id"]):
            return None, web.json_response(
                {
                    "ok": False,
                    "error": f"Account ({user['id']}) is not allowed to use this bot",
                },
                status=403,
            )
        return user, None

    @staticmethod
    async def _read_json(request: web.Request) -> dict[str, Any]:
        try:
            data = await request.json()
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    # -- routes ----------------------------------------------------------------

    async def handle_index(self, _request: web.Request) -> web.StreamResponse:
        index_path = self.static_dir / "index.html"
        if not index_path.is_file():
            return web.Response(text="Mini App index.html not found", status=404)
        return web.FileResponse(
            index_path,
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def handle_healthz(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def handle_state(self, request: web.Request) -> web.Response:
        tg_user, err = self._authenticate(request)
        if err is not None:
            return err

        now = time.time()
        details = self.bot_app.rec.active_details()
        active_set = {u for u, *_ in details}

        active_payload = [
            {
                "user": u,
                "started": started,
                "elapsed": max(0, int(now - started)),
                "size": sz,
                "size_text": human_size(sz),
                "title": title,
            }
            for u, started, sz, title in details
        ]

        wl_items = self.bot_app.watch.items()
        wl_items.sort(key=lambda pair: (0 if pair[0] in active_set else 1, pair[0]))
        watchlist_payload = [
            {
                "user": u,
                "recording": u in active_set,
                "deliverable": p.input_peer() is not None,
            }
            for u, p in wl_items
        ]

        try:
            usage = shutil.disk_usage(self.bot_app.rec.dir)
            free_b, total_b = usage.free, usage.total
            used_pct = round((total_b - free_b) / total_b * 100.0, 1) if total_b else 0.0
        except OSError:
            free_b, total_b, used_pct = 0, 0, 0.0

        return web.json_response(
            {
                "ok": True,
                "now": now,
                "user": {
                    "id": tg_user["id"],
                    "first_name": tg_user.get("first_name", ""),
                    "username": tg_user.get("username", ""),
                },
                "active": active_payload,
                "watchlist": watchlist_payload,
                "system": {
                    "disk_free": free_b,
                    "disk_total": total_b,
                    "disk_free_text": human_size(free_b) if total_b else "—",
                    "disk_total_text": human_size(total_b) if total_b else "—",
                    "disk_used_pct": used_pct,
                    "cookies_count": len(self.bot_app.tiktok.cookies),
                    "has_session_cookie": self.bot_app.tiktok.has_session_cookie(),
                    "res_change_mode": self.bot_app.rec.res_change_mode,
                    "max_part_bytes": self.bot_app.max_part,
                    "max_part_text": human_size(self.bot_app.max_part),
                    "delete_after_send": self.bot_app.delete_after_send,
                },
            }
        )

    async def handle_rec(self, request: web.Request) -> web.Response:
        tg_user, err = self._authenticate(request)
        if err is not None:
            return err

        body = await self._read_json(request)
        raw_user = str(body.get("user") or body.get("input") or "").strip()
        if not raw_user:
            return web.json_response(
                {"ok": False, "error": "Please enter @username or a TikTok link"},
                status=400,
            )

        peer = await self.bot_app.resolve_user_peer(tg_user["id"])
        if peer is None:
            return web.json_response(
                {
                    "ok": False,
                    "error": "Please send /start to the bot in chat at least once so it can deliver videos",
                },
                status=400,
            )

        status, norm_u, detail = await self.bot_app.start_recording_for(peer, raw_user)
        if status == "started":
            return web.json_response(
                {
                    "ok": True,
                    "status": "started",
                    "user": norm_u,
                    "title": detail,
                    "message": f"Started recording @{norm_u} — the video will be sent to chat when the live ends",
                }
            )
        if status == "busy":
            return web.json_response(
                {
                    "ok": True,
                    "status": "busy",
                    "user": norm_u,
                    "message": f"@{norm_u} is already recording",
                }
            )
        if status == "offline":
            return web.json_response(
                {
                    "ok": False,
                    "status": "offline",
                    "user": norm_u,
                    "error": f"@{norm_u} is not live right now",
                }
            )
        if status == "not_found":
            return web.json_response(
                {
                    "ok": False,
                    "status": "not_found",
                    "user": norm_u,
                    "error": f"Account @{norm_u} not found on TikTok",
                }
            )
        return web.json_response(
            {"ok": False, "status": "error", "user": norm_u, "error": detail}
        )

    async def handle_stop(self, request: web.Request) -> web.Response:
        _tg_user, err = self._authenticate(request)
        if err is not None:
            return err

        body = await self._read_json(request)
        user = extract_username(str(body.get("user") or ""))
        if user is None:
            return web.json_response(
                {"ok": False, "error": "Invalid username"}, status=400
            )
        stopped = self.bot_app.rec.stop(user)
        if not stopped:
            return web.json_response(
                {"ok": False, "error": f"@{user} is not recording"}
            )
        return web.json_response(
            {
                "ok": True,
                "user": user,
                "message": f"Stopping recording for @{user} — the captured part will be sent to chat",
            }
        )

    async def handle_snap(self, request: web.Request) -> web.Response:
        tg_user, err = self._authenticate(request)
        if err is not None:
            return err

        body = await self._read_json(request)
        user = extract_username(str(body.get("user") or ""))
        tail_seconds = max(0, safe_int(body.get("tail_seconds"), 0))
        if user is None:
            return web.json_response(
                {"ok": False, "error": "Invalid username"}, status=400
            )
        if not self.bot_app.rec.is_recording(user):
            return web.json_response(
                {"ok": False, "error": f"@{user} is not recording"}
            )
        peer = await self.bot_app.resolve_user_peer(tg_user["id"])
        if peer is None:
            return web.json_response(
                {
                    "ok": False,
                    "error": "Please send /start to the bot first so it can send Snapshot",
                },
                status=400,
            )
        self.bot_app.spawn(
            self.bot_app.send_snap(peer, user, tail_seconds=tail_seconds)
        )
        label = f" (last {tail_seconds}s)" if tail_seconds > 0 else " (full clip)"
        return web.json_response(
            {
                "ok": True,
                "user": user,
                "message": f"Preparing Snapshot @{user}{label} — sending to chat…",
            }
        )

    async def handle_watch_add(self, request: web.Request) -> web.Response:
        tg_user, err = self._authenticate(request)
        if err is not None:
            return err

        body = await self._read_json(request)
        raw = str(body.get("input") or body.get("user") or "").strip()
        users = extract_usernames(raw)
        if not users:
            return web.json_response(
                {"ok": False, "error": "Please enter a valid @username or TikTok link"},
                status=400,
            )
        peer = await self.bot_app.resolve_user_peer(tg_user["id"])
        if peer is None:
            return web.json_response(
                {
                    "ok": False,
                    "error": "Please send /start to the bot at least once before adding to Watchlist",
                },
                status=400,
            )
        added = [u for u in users if self.bot_app.watch.add(u, peer)]
        msg = (
            f"Added @{added[0]} to Watchlist"
            if len(added) == 1
            else f"Added {len(added)} channel(s) to Watchlist"
        )
        return web.json_response({"ok": True, "added": added, "message": msg})

    async def handle_watch_remove(self, request: web.Request) -> web.Response:
        _tg_user, err = self._authenticate(request)
        if err is not None:
            return err

        body = await self._read_json(request)
        raw = str(body.get("user") or body.get("input") or "").strip()
        users = extract_usernames(raw)
        if not users:
            return web.json_response(
                {"ok": False, "error": "Invalid username"}, status=400
            )
        removed = [u for u in users if self.bot_app.watch.remove(u)]
        if not removed:
            return web.json_response(
                {"ok": False, "error": "No matching channels in Watchlist"}
            )
        msg = (
            f"Removed @{removed[0]} from Watchlist"
            if len(removed) == 1
            else f"Removed {len(removed)} channel(s) from Watchlist"
        )
        return web.json_response({"ok": True, "removed": removed, "message": msg})

    async def handle_check(self, request: web.Request) -> web.Response:
        _tg_user, err = self._authenticate(request)
        if err is not None:
            return err

        body = await self._read_json(request)
        user = extract_username(str(body.get("user") or ""))
        if user is None:
            return web.json_response(
                {"ok": False, "error": "Invalid username"}, status=400
            )
        try:
            info = await asyncio.wait_for(self.bot_app.tiktok.check_live(user), timeout=25)
        except Exception as exc:  # noqa: BLE001
            return web.json_response(
                {"ok": False, "error": f"Failed to check @{user}: {exc}"}
            )
        return web.json_response(
            {
                "ok": True,
                "user": user,
                "live": info.live,
                "exists": info.user_exists,
                "title": info.title,
                "restricted": info.restricted,
            }
        )
