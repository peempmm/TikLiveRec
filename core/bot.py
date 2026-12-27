"""Telegram bot application, supervised background loops, and CLI entry point."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import signal
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import Any, Optional

from telethon import Button, TelegramClient, events, functions, types

from .config import (
    ARG_PROMPTS,
    CONFIG_FILE,
    DELETE_AFTER_SEND,
    HELP_TEXT,
    LOGS,
    RECORDINGS,
    STATE,
    WATCHLIST_FILE,
    Settings,
)
from .log import LOG, setup_logging
from .media import drop_local, finalize_stream, is_video_file, split_video
from .models import Peer, Watchlist, peer_from_entity
from .recorder import Recorder
from .tiktok import TikTokClient, TikTokRestricted, default_cookie_source
from .uploader import TelegramUploader
from .util import (
    allow_set,
    file_exists,
    fmt_dur,
    html_escape,
    human_size,
    norm_user,
    parse_command,
    part_limit,
    safe_int,
)

_PENDING_TTL_SEC = 600.0
_CONFIRM_TTL_SEC = 60.0


class App:
    def __init__(
        self,
        client: Any,
        tiktok: TikTokClient,
        recorder: Recorder,
        watchlist: Watchlist,
        uploader: Optional[TelegramUploader] = None,
        allow: Optional[set[int]] = None,
        allow_all: bool = False,
        max_part: int = 1900 << 20,
        delete_after_send: bool = DELETE_AFTER_SEND,
    ) -> None:
        self.client = client
        self.tiktok = tiktok
        self.rec = recorder
        self.watch = watchlist
        self.uploader = uploader or TelegramUploader(client)
        self.allow: set[int] = set(allow or set())
        self.allow_all = allow_all
        self.max_part = max_part
        self.delete_after_send = delete_after_send
        self.mu = threading.Lock()
        # Keyed per (peer.kind, peer.id, sender_id) so group chats don't collide.
        self.pending: dict[tuple[str, int, int], tuple[str, float]] = {}
        self.confirms: dict[tuple[int, str], float] = {}
        self.background: set[asyncio.Task[object]] = set()

    # -- registration & access control -----------------------------------------

    def register(self) -> None:
        @self.client.on(events.NewMessage(incoming=True))
        async def on_message(event: events.NewMessage.Event) -> None:
            await self.on_message(event)

        @self.client.on(events.CallbackQuery())
        async def on_callback(event: events.CallbackQuery.Event) -> None:
            await self.on_callback(event)

    def spawn(self, coro: Any) -> asyncio.Task[object]:
        task: asyncio.Task[object] = asyncio.create_task(coro)
        self.background.add(task)
        task.add_done_callback(self._spawn_done)
        return task

    def _spawn_done(self, task: asyncio.Task[object]) -> None:
        self.background.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            LOG.error("background task failed: %s", exc, exc_info=exc)

    def allowed(self, sender_id: Optional[int]) -> bool:
        if self.allow_all:
            return True
        if not self.allow:
            return False
        return sender_id is not None and sender_id in self.allow

    @staticmethod
    def peer_from_input(ip: Any) -> Peer:
        if isinstance(ip, types.InputPeerUser):
            return Peer("user", ip.user_id, int(ip.access_hash or 0))
        if isinstance(ip, types.InputPeerChannel):
            return Peer("channel", ip.channel_id, int(ip.access_hash or 0))
        if isinstance(ip, types.InputPeerChat):
            return Peer("chat", ip.chat_id, 0)
        return Peer("", 0, 0)

    async def callback_peer(self, event: events.CallbackQuery.Event) -> Peer:
        try:
            chat = await event.get_chat()
        except Exception:  # noqa: BLE001
            chat = None
        peer = peer_from_entity(chat)
        if peer.input_peer() is not None:
            return peer
        try:
            sender = await event.get_input_sender()
        except Exception:  # noqa: BLE001
            return Peer("", 0, 0)
        return self.peer_from_input(sender)

    async def say(
        self, peer: Peer, text: str, parse_mode: Optional[str] = None
    ) -> None:
        ip = peer.input_peer()
        if ip is None:
            return
        try:
            await self.client.send_message(ip, text, parse_mode=parse_mode)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("send message to %s: %s", peer.id, exc)

    async def send_markup(
        self,
        peer: Peer,
        text: str,
        buttons: Any,
        edit: Optional[events.CallbackQuery.Event] = None,
        parse_mode: Optional[str] = None,
    ) -> None:
        kwargs = dict(buttons=buttons, parse_mode=parse_mode)
        try:
            if edit is not None:
                await edit.edit(text, **kwargs)
            else:
                ip = peer.input_peer()
                if ip is not None:
                    await self.client.send_message(ip, text, **kwargs)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("send markup: %s", exc)

    def _prune_maps_locked(self, now: float) -> None:
        expired_p = [
            k for k, (_, at) in self.pending.items() if now - at > _PENDING_TTL_SEC
        ]
        for k in expired_p:
            self.pending.pop(k, None)
        expired_c = [
            k for k, at in self.confirms.items() if now - at > _CONFIRM_TTL_SEC
        ]
        for k in expired_c:
            self.confirms.pop(k, None)

    def set_pending(self, peer: Peer, sender_id: int, cmd: str) -> None:
        now = time.monotonic()
        with self.mu:
            self._prune_maps_locked(now)
            self.pending[(peer.kind, peer.id, sender_id)] = (cmd, now)

    def take_pending(self, peer: Peer, sender_id: int) -> Optional[str]:
        key = (peer.kind, peer.id, sender_id)
        now = time.monotonic()
        with self.mu:
            self._prune_maps_locked(now)
            value = self.pending.pop(key, None)
        if value is None:
            return None
        cmd, at = value
        if now - at > _PENDING_TTL_SEC:
            return None
        return cmd

    def clear_pending(self, peer: Peer, sender_id: int) -> None:
        with self.mu:
            self.pending.pop((peer.kind, peer.id, sender_id), None)

    # -- message & callback handlers -------------------------------------------

    async def on_message(self, event: events.NewMessage.Event) -> None:
        sender_id = event.sender_id or 0
        text = (event.message.message or "").strip()
        if not text:
            return
        if not self.allowed(event.sender_id):
            LOG.warning(
                "blocked unauthorized message from sender=%s chat=%s",
                event.sender_id,
                event.chat_id,
            )
            # Only explain setup if allowlist is completely unconfigured.
            if not self.allow and not self.allow_all and text.startswith("/"):
                try:
                    chat = await event.get_chat()
                    peer = peer_from_entity(chat)
                    await self.say(
                        peer,
                        f"🔒 Bot is locked. Add your Telegram ID ({sender_id}) "
                        "to \"allow\" in asset/config.json (or pass --allow).",
                    )
                except Exception:  # noqa: BLE001
                    pass
            return

        LOG.info(
            "message: from=%s chat=%s text=%r",
            event.sender_id,
            event.chat_id,
            text,
        )
        try:
            chat = await event.get_chat()
        except Exception as exc:  # noqa: BLE001
            LOG.warning("get_chat failed: %s", exc)
            return
        peer = peer_from_entity(chat)
        if peer.input_peer() is None:
            return

        if not text.startswith("/"):
            cmd = self.take_pending(peer, sender_id)
            if cmd:
                self.spawn(self.handle_arg(peer, cmd, text))
            return

        self.clear_pending(peer, sender_id)
        self.spawn(self.handle(peer, sender_id, text))

    async def handle(self, peer: Peer, sender_id: int, text: str) -> None:
        cmd, arg = parse_command(text)
        if cmd in ("/start", "/help"):
            await self.say(peer, HELP_TEXT)
        elif cmd in ("/rec", "/stop", "/watch", "/addwatch", "/removewatch"):
            name = cmd[1:]
            if not arg:
                await self.ask_arg(peer, sender_id, name)
            else:
                await self.handle_arg(peer, name, arg)
        elif cmd == "/snap":
            await self.cmd_snap(peer, arg)
        elif cmd == "/watchlist":
            await self.cmd_watchlist(peer)
        elif cmd == "/status":
            await self.cmd_status(peer)
        elif cmd == "/health":
            await self.cmd_health(peer)
        else:
            await self.say(peer, "Unknown command. Send /help for the list.")

    async def ask_arg(self, peer: Peer, sender_id: int, cmd: str) -> None:
        self.set_pending(peer, sender_id, cmd)
        ip = peer.input_peer()
        if ip is None:
            return
        prompt = ARG_PROMPTS.get(cmd, "Send a username")
        for buttons in (Button.force_reply(), None):
            try:
                await self.client.send_message(
                    ip, prompt, buttons=buttons, parse_mode=None
                )
                return
            except Exception as exc:  # noqa: BLE001
                LOG.warning("ask_arg markup failed: %s", exc)

    async def handle_arg(self, peer: Peer, cmd: str, arg: str) -> None:
        if cmd == "rec":
            await self.cmd_rec(peer, arg)
        elif cmd in ("watch", "addwatch"):
            await self.cmd_watch(peer, arg)
        elif cmd == "removewatch":
            await self.cmd_removewatch(peer, arg)
        elif cmd == "stop":
            await self.cmd_stop(peer, arg)
        elif cmd == "snap":
            await self.cmd_snap(peer, arg)

    # -- commands --------------------------------------------------------------

    async def cmd_status(
        self, peer: Peer, edit: Optional[events.CallbackQuery.Event] = None
    ) -> None:
        active = self.rec.active_users()
        if not active:
            if edit is not None:
                await self.send_markup(peer, "🔴 Nobody is recording right now.", None, edit=edit)
            else:
                await self.say(peer, "🔴 Nobody is recording right now.")
            return
        now = time.time()
        lines = [f"🟢 Recording ({len(active)}):"]
        buttons: list[list[Any]] = []
        for u, started in active:
            elapsed = fmt_dur(max(0.0, now - started))
            lines.append(f"• @{u}  ({elapsed})")
            buttons.append(
                [
                    Button.inline(f"📸 Snap @{u}", data=f"snap:{u}".encode()),
                    Button.inline(f"⏹ Stop @{u}", data=f"stopc:{u}".encode()),
                ]
            )
        await self.send_markup(peer, "\n".join(lines), buttons, edit=edit)

    async def cmd_health(self, peer: Peer) -> None:
        try:
            usage = shutil.disk_usage(self.rec.dir)
            free_str = human_size(usage.free)
            total_str = human_size(usage.total)
            pct = (usage.used / usage.total * 100.0) if usage.total else 0.0
            disk_line = f"💾 Disk: {free_str} free / {total_str} ({pct:.0f}% used)"
        except OSError:
            disk_line = "💾 Disk: unavailable"

        cookie_cnt = len(self.tiktok.cookies)
        has_sess = self.tiktok.has_session_cookie()
        cookie_line = (
            f"🍪 Cookies: {cookie_cnt} loaded"
            + (" (sessionid OK)" if has_sess else " (⚠️ no sessionid)")
        )
        msg = (
            "🩺 Bot Health\n"
            f"{disk_line}\n"
            f"{cookie_line}\n"
            f"🎥 Active recordings: {len(self.rec.active_users())}\n"
            f"👀 Watchlist: {len(self.watch.list())} user(s)\n"
            f"📐 Res-change mode: {self.rec.res_change_mode}\n"
            f"📦 Max part size: {human_size(self.max_part)}"
        )
        await self.say(peer, msg)

    async def cmd_rec(self, peer: Peer, arg: str) -> None:
        first_token = arg.split()[0] if arg.strip() else ""
        user = norm_user(first_token)
        if user is None:
            await self.say(peer, "Usage: /rec @username")
            return
        if self.rec.is_busy(user):
            await self.say(peer, f"⚠️ @{user} is already recording.")
            return

        # 1. Single-request live check (also extracts streams & user_exists).
        try:
            info = await asyncio.wait_for(self.tiktok.check_live(user), timeout=35)
        except Exception as exc:  # noqa: BLE001
            if self.rec.is_recording(user):
                await self.say(
                    peer, f"⏺ @{user} is already recording (auto-watch)."
                )
                return
            await self.say(peer, f"❌ Could not check @{user}: {exc}")
            return

        if info.user_exists is False:
            await self.say(peer, f"❌ @{user} does not exist.")
            return
        if not info.live:
            await self.say(peer, f"💤 @{user} is not live right now.")
            return

        # 2. Resolve ordered candidate streams (uses API streams first + webcast fallback).
        try:
            streams, title = await asyncio.wait_for(
                self.tiktok.resolve_streams(info), timeout=30
            )
        except TikTokRestricted as exc:
            await self.say(peer, f"❌ @{user}: {exc}")
            return
        except Exception as exc:  # noqa: BLE001
            if self.rec.is_recording(user):
                await self.say(
                    peer, f"⏺ @{user} is already recording (auto-watch)."
                )
                return
            await self.say(
                peer, f"❌ @{user} is live but no stream URL was found ({exc})."
            )
            return

        if not streams:
            await self.say(
                peer, f"❌ @{user} is live but no stream URL was found."
            )
            return

        # 3. Start recorder with automatic candidate fallback (not cut short by
        #    the API-check timeout).
        error = await self.rec.start(user, streams, peer, title=title)
        if error:
            await self.say(peer, f"❌ @{user}: {error}")
            return
        await self.say(
            peer,
            f"⏺ Recording @{user} now. I will send the video here when it ends.",
        )

    async def cmd_watch(self, peer: Peer, arg: str) -> None:
        first_token = arg.split()[0] if arg.strip() else ""
        user = norm_user(first_token)
        if user is None:
            await self.say(peer, "Usage: /addwatch @username")
            return
        self.watch.add(user, peer)
        await self.say(
            peer, f"👀 Watching @{user}. I will record and send it here when live."
        )

    async def cmd_removewatch(self, peer: Peer, arg: str) -> None:
        first_token = arg.split()[0] if arg.strip() else ""
        user = norm_user(first_token)
        if user is None:
            await self.say(peer, "Usage: /removewatch @username")
            return
        if not self.watch.remove(user):
            await self.say(peer, f"ℹ️ @{user} is not in the watchlist.")
            return
        await self.say(peer, f"🗑 Removed @{user} from the watchlist.")

    async def cmd_watchlist(self, peer: Peer) -> None:
        users = self.watch.list()
        if not users:
            await self.say(peer, "📋 Watchlist is empty.")
            return
        entries = ["@" + u for u in users]
        width = max(len(x) for x in entries)
        cols = max(1, min(3, 40 // (width + 2)))
        rows = [
            "  ".join(x.ljust(width) for x in entries[i : i + cols]).rstrip()
            for i in range(0, len(entries), cols)
        ]
        body = html_escape("\n".join(rows))
        await self.say(peer, f"<pre>{body}</pre>", parse_mode="html")

    async def cmd_stop(self, peer: Peer, arg: str) -> None:
        first_token = arg.split()[0] if arg.strip() else ""
        user = norm_user(first_token)
        if user is None:
            await self.say(peer, "Usage: /stop @username")
            return
        if not self.rec.stop(user):
            await self.say(peer, f"ℹ️ @{user} is not recording.")
            return
        await self.say(
            peer, f"⏹ Stopping @{user}. The partial video will be sent."
        )

    async def cmd_snap(self, peer: Peer, arg: str) -> None:
        tokens = arg.strip().split()
        if not tokens:
            active = self.rec.active_users()
            if not active:
                await self.say(peer, "ℹ️ Nobody is recording right now.")
                return
            rows = [
                [
                    Button.inline(f"📸 Full @{u}", data=f"snap:{u}".encode()),
                    Button.inline("⚡ Last 60s", data=f"snap60:{u}".encode()),
                ]
                for u, _ in active
            ]
            await self.send_markup(
                peer, "📸 Choose a recording user to snapshot:", rows
            )
            return

        user = norm_user(tokens[0])
        if user is None:
            await self.say(peer, "Usage: /snap @username [seconds]")
            return
        tail_sec = 0
        if len(tokens) > 1:
            tail_sec = max(0, safe_int(tokens[1], 0))
        await self.send_snap(peer, user, tail_seconds=tail_sec)

    async def send_snap(
        self, peer: Peer, user: str, tail_seconds: int = 0
    ) -> None:
        ip = peer.input_peer()
        if ip is None:
            return
        await self.say(
            peer,
            f"📸 Preparing snapshot of @{user}"
            + (f" (last {tail_seconds}s)…" if tail_seconds > 0 else "…"),
        )
        snap: Optional[str] = None
        try:
            snap = await asyncio.to_thread(
                self.rec.snapshot, user, tail_seconds
            )
        except RuntimeError as exc:
            await self.say(peer, f"❌ Snapshot of @{user} failed: {exc}")
            return

        if snap is None:
            await self.say(peer, f"ℹ️ @{user} is not recording right now.")
            return

        cleanup: list[str] = [snap]
        try:
            file = snap
            if not is_video_file(snap):
                try:
                    file = await asyncio.to_thread(finalize_stream, snap)
                    if file != snap:
                        cleanup.append(file)
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("finalize_stream failed for snap of %s: %s", user, exc)
                    file = snap

            if not file_exists(file):
                await self.say(peer, f"❌ Snapshot file not found for @{user}.")
                return

            # Split snapshot if it exceeds Telegram's max part size!
            parts = [file]
            if is_video_file(file):
                try:
                    parts = await asyncio.to_thread(
                        split_video, file, self.max_part
                    )
                    for p in parts:
                        if p not in cleanup:
                            cleanup.append(p)
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("snap split failed for %s: %s", user, exc)

            total = len(parts)
            for idx, part in enumerate(parts, start=1):
                part_tag = f" (Part {idx}/{total})" if total > 1 else ""
                tail_tag = f" [last {tail_seconds}s]" if tail_seconds > 0 else ""
                cap = f"📸 Snapshot of @{user}{tail_tag}{part_tag}"
                await self.uploader.send_single_video(peer, part, cap)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("snap send failed for %s: %s", user, exc)
            await self.say(peer, f"❌ Failed to send snapshot of @{user}: {exc}")
        finally:
            drop_local(cleanup)

    async def on_callback(self, event: events.CallbackQuery.Event) -> None:
        if not self.allowed(event.sender_id):
            await event.answer("🔒 Not authorized", alert=True)
            return
        raw = event.data
        data = (
            raw.decode("utf-8", errors="replace")
            if isinstance(raw, (bytes, bytearray))
            else str(raw or "")
        )
        action, _, raw_user = data.partition(":")
        user = norm_user(raw_user)

        if action in ("snap", "snap60"):
            peer = await self.callback_peer(event)
            if peer.input_peer() is None or user is None:
                await event.answer("⚠️ Invalid user")
                return
            tail = 60 if action == "snap60" else 0
            await event.answer("📸 Preparing snapshot…")
            self.spawn(self.send_snap(peer, user, tail_seconds=tail))
            return

        if action == "stopc":
            if user is None:
                await event.answer("⚠️ Invalid user")
                return
            sender_id = event.sender_id or 0
            key = (sender_id, user)
            now = time.monotonic()
            with self.mu:
                self._prune_maps_locked(now)
                first = key not in self.confirms or now - self.confirms[key] > _CONFIRM_TTL_SEC
                if first:
                    self.confirms[key] = now
                else:
                    self.confirms.pop(key, None)
            if first:
                await event.answer(f"⚠️ Tap again to confirm stopping @{user}")
                return
            if self.rec.stop(user):
                await event.answer(f"🛑 Stopping @{user}")
                peer = await self.callback_peer(event)
                if peer.input_peer() is not None:
                    await self.cmd_status(peer, edit=event)
            else:
                await event.answer(f"ℹ️ @{user} was not recording")
            return

        await event.answer()

    async def set_commands(self) -> None:
        try:
            await self.client(
                functions.bots.SetBotCommandsRequest(
                    scope=types.BotCommandScopeDefault(),
                    lang_code="",
                    commands=[
                        types.BotCommand("rec", "📼 Record current live"),
                        types.BotCommand("stop", "🛑 Stop recording"),
                        types.BotCommand("snap", "📸 Snapshot a recording"),
                        types.BotCommand("watchlist", "📋 Show the watchlist"),
                        types.BotCommand("addwatch", "➕ Add user to watchlist"),
                        types.BotCommand("removewatch", "🗑 Remove from watchlist"),
                        types.BotCommand("status", "📡 Active recordings & controls"),
                        types.BotCommand("health", "🩺 Disk & bot diagnostics"),
                        types.BotCommand("help", "❓ All commands"),
                    ],
                )
            )
        except Exception as exc:  # noqa: BLE001
            LOG.warning("set bot commands: %s", exc)

    # -- supervised background loops -------------------------------------------

    async def _check_watchlist_once(self, poll_delay: float = 2.0) -> list[str]:
        """One pass over the watchlist; returns usernames whose recording started."""
        started: list[str] = []
        blocked = 0
        checked = 0
        for user, peer in self.watch.items():
            if (
                peer.input_peer() is None
                or self.rec.is_busy(user)
                or self.rec.cooling_down(user)
            ):
                continue
            if checked and poll_delay > 0:
                await asyncio.sleep(poll_delay)
            checked += 1
            try:
                info = await asyncio.wait_for(
                    self.tiktok.check_live(user), timeout=30
                )
                blocked = 0
                if info.live:
                    streams, title = await asyncio.wait_for(
                        self.tiktok.resolve_streams(info), timeout=30
                    )
                    if streams:
                        # Spawn start concurrently so _wait_playlist doesn't
                        # stall checking remaining streamers!
                        error = await self.rec.start(
                            user, streams, peer, title=title
                        )
                        if error is None:
                            started.append(user)
                            await self.say(
                                peer, f"⏺ @{user} is live — recording started."
                            )
                        else:
                            LOG.warning("watch start @%s: %s", user, error)
            except TikTokRestricted as exc:
                blocked = 0
                LOG.warning("watch check @%s: %s", user, exc)
            except Exception as exc:  # noqa: BLE001
                text = str(exc)
                if "403" in text or "429" in text:
                    blocked += 1
                    if blocked >= 2:
                        LOG.warning(
                            "watch check: TikTok rate-limited (403/429) — pausing this pass"
                        )
                        break
                else:
                    blocked = 0
                LOG.warning("watch check @%s: %s", user, exc)
        return started

    async def poll_watchlist(
        self, interval: int, poll_delay: float = 2.0
    ) -> None:
        while True:
            try:
                await self._check_watchlist_once(poll_delay=poll_delay)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                LOG.error("poll_watchlist unexpected error: %s", exc, exc_info=exc)
                await asyncio.sleep(10)
            await asyncio.sleep(max(1, interval))

    async def deliver_loop(self) -> None:
        while True:
            try:
                done = await self.rec.done.get()
                self.spawn(
                    self.uploader.deliver_recording(
                        done,
                        max_part_bytes=self.max_part,
                        delete_after_send=self.delete_after_send,
                        say=self.say,
                    )
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                LOG.error("deliver_loop unexpected error: %s", exc, exc_info=exc)
                await asyncio.sleep(2)


# ---------------------------------------------------------------------------
# Configuration loading & main entry point
# ---------------------------------------------------------------------------


def load_config_json(path: Path) -> dict[str, Any]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError) as exc:
        LOG.warning("config (%s): %s", path, exc)
        return {}


def env_or(key: str, fallback: str) -> str:
    return os.environ.get(key) or fallback


def parse_args(cfg: dict[str, Any], argv: Optional[list[str]] = None) -> Settings:
    p = argparse.ArgumentParser(description="TikLiveRec v6 — TikTok Live Recorder Bot")
    p.add_argument(
        "-token", "--token",
        default=env_or("TELEGRAM_BOT_TOKEN", str(cfg.get("token") or "")),
    )
    p.add_argument(
        "-apiid", "--apiid",
        default=env_or("TELEGRAM_API_ID", str(cfg.get("api_id") or "0")),
    )
    p.add_argument(
        "-apihash", "--apihash",
        default=env_or("TELEGRAM_API_HASH", str(cfg.get("api_hash") or "")),
    )
    p.add_argument("-dir", "--dir", default=str(cfg.get("recordings_dir") or RECORDINGS))
    p.add_argument("-state", "--state", default=str(cfg.get("watchlist_file") or WATCHLIST_FILE))
    p.add_argument("-statedir", "--statedir", default=str(cfg.get("state_dir") or STATE))
    p.add_argument("-logs", "--logs", default=str(cfg.get("logs_dir") or LOGS))
    p.add_argument("-sessionid", "--sessionid", default=env_or("TIKTOK_SESSIONID", ""))
    p.add_argument("-cookies", "--cookies", default=env_or("TIKTOK_COOKIES", ""))
    p.add_argument(
        "-interval", "--interval", type=int,
        default=safe_int(cfg.get("poll_interval"), 180),
    )
    p.add_argument(
        "-partmb", "--partmb", type=int,
        default=safe_int(cfg.get("part_mb"), 0),
    )
    p.add_argument(
        "-allow", "--allow",
        default=env_or("TELEGRAM_ALLOW", ""),
        help="Comma-separated allowed Telegram user IDs (overrides config.json 'allow')",
    )
    p.add_argument(
        "--allow-all",
        action="store_true",
        default=bool(cfg.get("allow_all", False)),
        help="Explicitly allow any Telegram user to control the bot (unsafe for public bots)",
    )
    p.add_argument(
        "--res-mode",
        choices=("auto", "split", "reencode", "off"),
        default=str(cfg.get("res_change_mode") or "auto"),
        help="How to fix mid-stream resolution changes (default: auto)",
    )
    p.add_argument(
        "--keep-files",
        action="store_true",
        default=not bool(cfg.get("delete_after_send", DELETE_AFTER_SEND)),
        help="Keep recorded files on disk after sending to Telegram",
    )
    ns = p.parse_args(argv)

    allow = allow_set(ns.allow) if ns.allow else allow_set(cfg.get("allow"))
    return Settings(
        token=ns.token.strip(),
        api_id=safe_int(ns.apiid, 0),
        api_hash=ns.apihash.strip(),
        allow=allow,
        allow_all=bool(ns.allow_all),
        recordings_dir=Path(ns.dir),
        watchlist_file=Path(ns.state),
        state_dir=Path(ns.statedir),
        logs_dir=Path(ns.logs),
        session_id=ns.sessionid.strip(),
        cookies=ns.cookies.strip(),
        poll_interval=max(10, ns.interval),
        max_part_bytes=part_limit(ns.partmb),
        delete_after_send=not ns.keep_files,
        res_change_mode=ns.res_mode,
    )


async def run(settings: Settings) -> None:
    if not settings.token or not settings.api_id or not settings.api_hash:
        raise SystemExit(
            f"Missing Telegram credentials: put token, api_id, api_hash in {CONFIG_FILE} "
            "(or pass --token, --apiid, --apihash)."
        )
    if not settings.allow and not settings.allow_all:
        LOG.warning(
            "No allowed user IDs configured ('allow' in config.json or --allow). "
            "Bot will reject commands until configured (pass --allow-all only if intentional)."
        )

    settings.recordings_dir.mkdir(parents=True, exist_ok=True)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(log_dir=settings.logs_dir)

    tiktok = TikTokClient(
        settings.session_id, settings.cookies or default_cookie_source()
    )
    await tiktok.start()
    recorder = Recorder(
        str(settings.recordings_dir),
        headers_fn=tiktok.stream_headers,
        res_change_mode=settings.res_change_mode,
    )
    watch = Watchlist(str(settings.watchlist_file))
    client = TelegramClient(
        str(settings.state_dir / "tiktok"), settings.api_id, settings.api_hash
    )
    uploader = TelegramUploader(client, workers=settings.upload_workers)
    app = App(
        client=client,
        tiktok=tiktok,
        recorder=recorder,
        watchlist=watch,
        uploader=uploader,
        allow=settings.allow,
        allow_all=settings.allow_all,
        max_part=settings.max_part_bytes,
        delete_after_send=settings.delete_after_send,
    )
    app.register()

    await client.start(bot_token=settings.token)
    for session_file in settings.state_dir.glob("tiktok.session*"):
        try:
            session_file.chmod(0o600)
        except OSError:
            pass

    me = await client.get_me()
    LOG.info(
        "TikLiveRec v6 (@%s) running — dir=%s, watchlist=%d, allow=%s, res_mode=%s",
        getattr(me, "username", None),
        settings.recordings_dir,
        len(watch.list()),
        "ALL" if settings.allow_all else len(settings.allow),
        settings.res_change_mode,
    )
    await app.set_commands()

    # Recover any interrupted recordings from a prior run and queue for delivery!
    recovered = await asyncio.to_thread(
        recorder.recover_stale, timedelta(minutes=2), watch
    )
    for item in recovered:
        LOG.info("re-queueing recovered recording for @%s", item.user)
        await recorder.done.put(item)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError, ValueError):
            pass

    deliver_task = asyncio.create_task(app.deliver_loop(), name="deliver_loop")
    poll_task = asyncio.create_task(
        app.poll_watchlist(settings.poll_interval, settings.poll_delay),
        name="poll_watchlist",
    )
    tg_task = asyncio.create_task(
        client.run_until_disconnected(), name="telegram_client"
    )
    stop_task = asyncio.create_task(stop.wait(), name="signal_wait")

    try:
        await asyncio.wait(
            [tg_task, stop_task], return_when=asyncio.FIRST_COMPLETED
        )
    finally:
        LOG.info("shutting down gracefully...")
        # 1. Stop polling for new lives first.
        poll_task.cancel()
        tg_task.cancel()
        stop_task.cancel()
        await asyncio.gather(poll_task, tg_task, stop_task, return_exceptions=True)

        # 2. Stop & finalize all active recordings BEFORE stopping deliver_loop.
        await recorder.cancel_all()

        # 3. Briefly give deliver_loop a chance to drain queued items cleanly.
        if client.is_connected() and not recorder.done.empty():
            LOG.info("draining %d finalized recording(s)...", recorder.done.qsize())
            await asyncio.sleep(0.5)
            pending_bg = list(app.background)
            if pending_bg:
                await asyncio.gather(
                    *(asyncio.wait_for(t, timeout=30) for t in pending_bg),
                    return_exceptions=True,
                )

        deliver_task.cancel()
        await asyncio.gather(deliver_task, return_exceptions=True)
        for task in list(app.background):
            task.cancel()
        if app.background:
            await asyncio.gather(*list(app.background), return_exceptions=True)

        await tiktok.close()
        await client.disconnect()


def main(argv: Optional[list[str]] = None) -> None:
    setup_logging()
    cfg = load_config_json(CONFIG_FILE)
    settings = parse_args(cfg, argv)
    asyncio.run(run(settings))
