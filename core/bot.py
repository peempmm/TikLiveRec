"""Telegram bot application, clean interactive UX, Mini App wiring, and CLI entry point."""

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

from telethon import Button, TelegramClient, errors, events, functions, types

from .config import (
    CONFIG_FILE,
    DELETE_AFTER_SEND,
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
from .ui import (
    render_health,
    render_help,
    render_menu,
    render_not_live,
    render_prompt,
    render_recording_started,
    render_snap_picker,
    render_status,
    render_stop_picker,
    render_user_card,
    render_watchlist,
    user_link,
)
from .uploader import TelegramUploader
from .util import (
    allow_set,
    extract_username,
    extract_usernames,
    file_exists,
    html_escape,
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
        webapp_url: str = "",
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
        self.webapp_url = webapp_url.strip()
        self.mu = threading.Lock()
        # Per-sender pending prompt state so group chats never collide.
        self.pending: dict[tuple[str, int, int], tuple[str, float]] = {}
        self.confirms: dict[tuple[int, str], float] = {}
        self.peers_by_uid: dict[int, Peer] = {}
        self.background: set[asyncio.Task[object]] = set()
        # Hydrate known user peers from existing watchlist so Mini App works right away.
        for _u, p in self.watch.items():
            if p.kind == "user" and p.input_peer() is not None:
                self.peers_by_uid[p.id] = p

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

    def remember_peer(self, peer: Peer) -> None:
        if peer.kind == "user" and peer.input_peer() is not None:
            with self.mu:
                self.peers_by_uid[peer.id] = peer

    async def resolve_user_peer(self, user_id: int) -> Optional[Peer]:
        """Resolve a Telegram Peer for a Mini App user_id (cached or via Telethon)."""
        with self.mu:
            cached = self.peers_by_uid.get(user_id)
        if cached is not None and cached.input_peer() is not None:
            return cached
        for _u, p in self.watch.items():
            if p.kind == "user" and p.id == user_id and p.input_peer() is not None:
                self.remember_peer(p)
                return p
        if self.client is not None:
            try:
                entity = await self.client.get_entity(user_id)
                peer = peer_from_entity(entity)
                if peer.input_peer() is not None:
                    self.remember_peer(peer)
                    return peer
            except Exception as exc:  # noqa: BLE001
                LOG.debug("resolve_user_peer(%s) failed: %s", user_id, exc)
        return None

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
            self.remember_peer(peer)
            return peer
        try:
            sender = await event.get_input_sender()
        except Exception:  # noqa: BLE001
            return Peer("", 0, 0)
        p = self.peer_from_input(sender)
        self.remember_peer(p)
        return p

    async def say(
        self,
        peer: Peer,
        text: str,
        parse_mode: Optional[str] = "html",
        buttons: Any = None,
    ) -> Optional[Any]:
        ip = peer.input_peer()
        if ip is None:
            return None
        try:
            return await self.client.send_message(
                ip,
                text,
                buttons=buttons,
                parse_mode=parse_mode,
                link_preview=False,
            )
        except Exception as exc:  # noqa: BLE001
            LOG.warning("send message to %s: %s", peer.id, exc)
            return None

    async def send_markup(
        self,
        peer: Peer,
        text: str,
        buttons: Any = None,
        edit: Optional[Any] = None,
        parse_mode: Optional[str] = "html",
    ) -> Optional[Any]:
        kwargs: dict[str, Any] = dict(
            buttons=buttons, parse_mode=parse_mode, link_preview=False
        )
        try:
            if edit is not None:
                return await edit.edit(text, **kwargs)
            ip = peer.input_peer()
            if ip is not None:
                return await self.client.send_message(ip, text, **kwargs)
        except errors.MessageNotModifiedError:
            return edit
        except Exception as exc:  # noqa: BLE001
            LOG.warning("send markup: %s", exc)
        return None

    def _disk_stats(self) -> tuple[Optional[int], Optional[int]]:
        try:
            usage = shutil.disk_usage(self.rec.dir)
            return usage.free, usage.total
        except OSError:
            return None, None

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

    # -- message & callback routing --------------------------------------------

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
            if not self.allow and not self.allow_all and text.startswith("/"):
                try:
                    chat = await event.get_chat()
                    peer = peer_from_entity(chat)
                    await self.say(
                        peer,
                        "<b>[LOCKED] Bot access is restricted</b>\n"
                        f"<blockquote>Add Telegram ID <code>{sender_id}</code> "
                        "to <code>\"allow\"</code> in <code>asset/config.json</code></blockquote>",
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
        self.remember_peer(peer)

        if not text.startswith("/"):
            cmd = self.take_pending(peer, sender_id)
            if cmd:
                self.spawn(self.handle_arg(peer, cmd, text))
                return
            # Smart direct input: paste @username or a TikTok URL directly!
            if text.startswith("@") or "tiktok.com/" in text.lower():
                users = extract_usernames(text)
                if len(users) == 1:
                    self.spawn(self.cmd_user_card(peer, users[0]))
                elif len(users) > 1:
                    self.spawn(self.cmd_watch(peer, text))
            return

        self.clear_pending(peer, sender_id)
        self.spawn(self.handle(peer, sender_id, text))

    async def handle(self, peer: Peer, sender_id: int, text: str) -> None:
        cmd, arg = parse_command(text)
        if cmd in ("/start", "/menu"):
            await self.cmd_menu(peer)
        elif cmd == "/help":
            await self.cmd_help(peer)
        elif cmd == "/rec":
            if not arg:
                await self.ask_arg(peer, sender_id, "rec")
            else:
                await self.cmd_rec(peer, arg)
        elif cmd in ("/watch", "/addwatch"):
            if not arg:
                await self.ask_arg(peer, sender_id, "addwatch")
            else:
                await self.cmd_watch(peer, arg)
        elif cmd == "/removewatch":
            if not arg:
                # No typing needed — open interactive Watchlist directly!
                await self.cmd_watchlist(peer, page=0)
            else:
                await self.cmd_removewatch(peer, arg)
        elif cmd == "/stop":
            if not arg:
                await self.cmd_stop_picker(peer)
            else:
                await self.cmd_stop(peer, arg)
        elif cmd == "/snap":
            await self.cmd_snap(peer, arg)
        elif cmd == "/watchlist":
            await self.cmd_watchlist(peer, page=0)
        elif cmd == "/status":
            await self.cmd_status(peer)
        elif cmd == "/health":
            await self.cmd_health(peer)
        else:
            await self.say(
                peer,
                "Unknown command — press /menu to open the main menu",
                buttons=[[Button.inline("Open main menu", data=b"m")]],
            )

    async def ask_arg(
        self, peer: Peer, sender_id: int, cmd: str, edit: Optional[Any] = None
    ) -> None:
        self.set_pending(peer, sender_id, cmd)
        text, buttons = render_prompt(cmd)
        await self.send_markup(peer, text, buttons=buttons, edit=edit)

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

    # -- clean interactive views -----------------------------------------------

    async def cmd_menu(self, peer: Peer, edit: Optional[Any] = None) -> None:
        free, _total = self._disk_stats()
        text, buttons = render_menu(
            active_count=len(self.rec.active_users()),
            watch_count=len(self.watch.list()),
            free_bytes=free,
            webapp_url=self.webapp_url,
        )
        await self.send_markup(peer, text, buttons=buttons, edit=edit)

    async def cmd_help(self, peer: Peer, edit: Optional[Any] = None) -> None:
        text, buttons = render_help()
        await self.send_markup(peer, text, buttons=buttons, edit=edit)

    async def cmd_status(self, peer: Peer, edit: Optional[Any] = None) -> None:
        text, buttons = render_status(self.rec.active_details(), time.time())
        await self.send_markup(peer, text, buttons=buttons, edit=edit)

    async def cmd_watchlist(
        self, peer: Peer, page: int = 0, edit: Optional[Any] = None
    ) -> None:
        active_names = {u for u, _ in self.rec.active_users()}
        text, buttons = render_watchlist(
            users=self.watch.list(),
            active_users=active_names,
            page=page,
        )
        await self.send_markup(peer, text, buttons=buttons, edit=edit)

    async def cmd_user_card(
        self,
        peer: Peer,
        user: str,
        back_page: Optional[int] = None,
        edit: Optional[Any] = None,
    ) -> None:
        u = norm_user(user)
        if u is None:
            await self.say(peer, "Invalid TikTok username")
            return
        text, buttons = render_user_card(
            user=u,
            is_watched=self.watch.has(u),
            active_info=self.rec.active_info(u),
            now=time.time(),
            back_page=back_page,
        )
        await self.send_markup(peer, text, buttons=buttons, edit=edit)

    async def cmd_health(self, peer: Peer, edit: Optional[Any] = None) -> None:
        free, total = self._disk_stats()
        text, buttons = render_health(
            free_bytes=free,
            total_bytes=total,
            cookie_cnt=len(self.tiktok.cookies),
            has_session=self.tiktok.has_session_cookie(),
            active_cnt=len(self.rec.active_users()),
            watch_cnt=len(self.watch.list()),
            res_mode=self.rec.res_change_mode,
            max_part=self.max_part,
        )
        await self.send_markup(peer, text, buttons=buttons, edit=edit)

    async def cmd_stop_picker(
        self, peer: Peer, edit: Optional[Any] = None
    ) -> None:
        text, buttons = render_stop_picker(self.rec.active_details(), time.time())
        await self.send_markup(peer, text, buttons=buttons, edit=edit)

    # -- core recording / watchlist actions (reused by both Bot & Mini App!) ---

    async def start_recording_for(
        self, peer: Peer, raw_user: str
    ) -> tuple[str, str, str]:
        """Attempt to check & start recording a streamer.

        Returns (status_code, normalized_user, detail_or_title):
          - "started"   -> detail is stream title
          - "busy"      -> already recording
          - "not_found" -> TikTok account does not exist
          - "offline"   -> not currently live
          - "error"     -> human-friendly error message
        """
        user = extract_username(raw_user)
        if user is None:
            return "error", "", "Invalid TikTok username"
        if self.rec.is_busy(user):
            return "busy", user, ""

        try:
            info = await asyncio.wait_for(self.tiktok.check_live(user), timeout=35)
        except Exception as exc:  # noqa: BLE001
            if self.rec.is_recording(user):
                return "busy", user, ""
            return "error", user, f"Cannot check live status: {exc}"

        if info.user_exists is False:
            return "not_found", user, ""
        if not info.live:
            return "offline", user, ""

        try:
            streams, title = await asyncio.wait_for(
                self.tiktok.resolve_streams(info), timeout=30
            )
        except TikTokRestricted as exc:
            return "error", user, str(exc)
        except Exception as exc:  # noqa: BLE001
            if self.rec.is_recording(user):
                return "busy", user, ""
            return "error", user, f"Live found but failed to get stream URL ({exc})"

        if not streams:
            return "error", user, "Live found but no stream URL available"

        err = await self.rec.start(user, streams, peer, title=title)
        if err:
            return "error", user, err
        return "started", user, title

    async def cmd_rec(
        self, peer: Peer, arg: str, edit: Optional[Any] = None
    ) -> None:
        first_token = arg.split()[0] if arg.strip() else ""
        user = extract_username(first_token)
        if user is None:
            await self.say(
                peer,
                "Invalid format — send <code>/rec @username</code> or paste a TikTok link",
            )
            return

        if self.rec.is_busy(user):
            await self.cmd_user_card(peer, user, edit=edit)
            return

        progress = await self.send_markup(
            peer,
            f"Checking live status for {user_link(user)}…",
            buttons=None,
            edit=edit,
        )
        target = progress if progress is not None else edit

        status, norm_u, detail = await self.start_recording_for(peer, user)
        if status == "started":
            text, buttons = render_recording_started(norm_u, title=detail, auto=False)
            await self.send_markup(peer, text, buttons=buttons, edit=target)
        elif status == "busy":
            await self.cmd_user_card(peer, norm_u, edit=target)
        elif status == "not_found":
            await self.send_markup(
                peer,
                f"<b>[ERR]</b> Account <b>@{html_escape(norm_u)}</b> not found on TikTok",
                buttons=[[Button.inline("Menu", data=b"m")]],
                edit=target,
            )
        elif status == "offline":
            text, buttons = render_not_live(norm_u, is_watched=self.watch.has(norm_u))
            await self.send_markup(peer, text, buttons=buttons, edit=target)
        else:
            await self.send_markup(
                peer,
                f"<b>[ERR]</b> Failed to record <b>@{html_escape(norm_u or user)}</b>\n"
                f"<blockquote>{html_escape(detail)}</blockquote>",
                buttons=[
                    [
                        Button.inline("↻ Try again", data=f"rec:{norm_u or user}".encode()[:64]),
                        Button.inline("Menu", data=b"m"),
                    ]
                ],
                edit=target,
            )

    async def cmd_watch(self, peer: Peer, arg: str) -> None:
        users = extract_usernames(arg)
        if not users:
            await self.say(
                peer,
                "Send <code>@username</code> or a TikTok link <i>(multiple allowed)</i>",
            )
            return
        added: list[str] = []
        for u in users:
            if self.watch.add(u, peer):
                added.append(u)
        if len(added) == 1:
            u = added[0]
            text = (
                f"Added {user_link(u)} to Watchlist\n"
                "<i>It will be recorded and sent to this chat when live.</i>"
            )
            buttons = [
                [
                    Button.inline("Check & record now", data=f"rec:{u}".encode()[:64]),
                    Button.inline("Watchlist", data=b"wl:0"),
                ]
            ]
        else:
            tags = "  ".join(f"<code>@{html_escape(u)}</code>" for u in added[:15])
            more = f"\n<i>…and {len(added) - 15} more</i>" if len(added) > 15 else ""
            text = (
                f"Added <b>{len(added)}</b> channel(s) to Watchlist\n"
                f"<blockquote>{tags}{more}</blockquote>"
            )
            buttons = [[Button.inline("Open Watchlist", data=b"wl:0"), Button.inline("Menu", data=b"m")]]
        await self.say(peer, text, buttons=buttons)

    async def cmd_removewatch(self, peer: Peer, arg: str) -> None:
        users = extract_usernames(arg)
        if not users:
            await self.cmd_watchlist(peer, page=0)
            return
        removed = [u for u in users if self.watch.remove(u)]
        if not removed:
            await self.say(
                peer,
                "No matching channels in Watchlist",
                buttons=[[Button.inline("View Watchlist", data=b"wl:0")]],
            )
            return
        if len(removed) == 1:
            text = f"Removed <b>@{html_escape(removed[0])}</b> from Watchlist"
        else:
            tags = "  ".join(f"<code>@{html_escape(u)}</code>" for u in removed[:15])
            text = (
                f"Removed <b>{len(removed)}</b> channel(s) from Watchlist\n"
                f"<blockquote>{tags}</blockquote>"
            )
        await self.say(
            peer,
            text,
            buttons=[[Button.inline("Watchlist", data=b"wl:0"), Button.inline("Menu", data=b"m")]],
        )

    async def cmd_stop(self, peer: Peer, arg: str) -> None:
        first_token = arg.split()[0] if arg.strip() else ""
        user = extract_username(first_token)
        if user is None:
            await self.cmd_stop_picker(peer)
            return
        if not self.rec.stop(user):
            await self.say(
                peer,
                f"<b>@{html_escape(user)}</b> is not recording",
                buttons=[[Button.inline("View status", data=b"st")]],
            )
            return
        await self.say(
            peer,
            f"Stopping recording for <b>@{html_escape(user)}</b> — the captured part will be sent shortly.",
        )

    async def cmd_snap(
        self, peer: Peer, arg: str, edit: Optional[Any] = None
    ) -> None:
        tokens = arg.strip().split()
        if not tokens:
            text, buttons = render_snap_picker(self.rec.active_details(), time.time())
            await self.send_markup(peer, text, buttons=buttons, edit=edit)
            return

        user = extract_username(tokens[0])
        if user is None:
            await self.say(
                peer,
                "Format: <code>/snap @username [seconds]</code>",
            )
            return
        tail_sec = max(0, safe_int(tokens[1], 0)) if len(tokens) > 1 else 0
        await self.send_snap(peer, user, tail_seconds=tail_sec)

    async def send_snap(
        self, peer: Peer, user: str, tail_seconds: int = 0
    ) -> None:
        ip = peer.input_peer()
        if ip is None:
            return
        tail_label = f" (last {tail_seconds}s)" if tail_seconds > 0 else " (full clip)"
        progress = await self.say(
            peer,
            f"Preparing Snapshot <b>@{html_escape(user)}</b>{tail_label}…",
        )

        async def _fail(msg: str) -> None:
            if progress is not None:
                await self.send_markup(peer, msg, edit=progress)
            else:
                await self.say(peer, msg)

        try:
            snap = await asyncio.to_thread(
                self.rec.snapshot, user, tail_seconds
            )
        except RuntimeError as exc:
            await _fail(f"<b>[ERR]</b> Failed to capture <b>@{html_escape(user)}</b>: {html_escape(str(exc))}")
            return

        if snap is None:
            await _fail(f"<b>@{html_escape(user)}</b> is not recording right now")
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
                await _fail(f"<b>[ERR]</b> Snapshot file not found for <b>@{html_escape(user)}</b>")
                return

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
            u_esc = html_escape(user)
            for idx, part in enumerate(parts, start=1):
                part_tag = f"  ·  Part {idx}/{total}" if total > 1 else ""
                tail_tag = f" (last {tail_seconds}s)" if tail_seconds > 0 else ""
                cap = f"<b>[SNAP] @{u_esc}</b>{tail_tag}{part_tag}\n#{u_esc}"
                await self.uploader.send_single_video(peer, part, cap, parse_mode="html")

            if progress is not None:
                try:
                    await progress.delete()
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            LOG.warning("snap send failed for %s: %s", user, exc)
            await _fail(
                f"<b>[ERR]</b> Failed to send Snapshot <b>@{html_escape(user)}</b>\n"
                f"<blockquote>{html_escape(str(exc))}</blockquote>"
            )
        finally:
            drop_local(cleanup)

    # -- callback queries (all in-place edits!) --------------------------------

    async def on_callback(self, event: events.CallbackQuery.Event) -> None:
        if not self.allowed(event.sender_id):
            await event.answer("Not authorized", alert=True)
            return
        raw = event.data
        data = (
            raw.decode("utf-8", errors="replace")
            if isinstance(raw, (bytes, bytearray))
            else str(raw or "")
        )
        parts = data.split(":")
        action = parts[0]

        if action == "noop":
            await event.answer()
            return

        peer = await self.callback_peer(event)
        sender_id = event.sender_id or 0
        if peer.input_peer() is None:
            await event.answer("Chat data not found")
            return

        if action == "m":
            await event.answer()
            await self.cmd_menu(peer, edit=event)
            return
        if action == "st":
            await event.answer()
            await self.cmd_status(peer, edit=event)
            return
        if action == "hl":
            await event.answer()
            await self.cmd_health(peer, edit=event)
            return
        if action == "hp":
            await event.answer()
            await self.cmd_help(peer, edit=event)
            return
        if action == "sp":
            await event.answer()
            await self.cmd_snap(peer, "", edit=event)
            return
        if action == "wl":
            page = max(0, safe_int(parts[1] if len(parts) > 1 else "0", 0))
            await event.answer()
            await self.cmd_watchlist(peer, page=page, edit=event)
            return
        if action == "u" and len(parts) >= 3:
            bp = safe_int(parts[1], -1)
            user = norm_user(parts[2])
            if user is None:
                await event.answer("Invalid username")
                return
            await event.answer()
            await self.cmd_user_card(
                peer, user, back_page=(bp if bp >= 0 else None), edit=event
            )
            return
        if action == "rec" and len(parts) >= 2:
            user = norm_user(parts[1])
            if user is None:
                await event.answer("Invalid username")
                return
            await event.answer(f"Checking @{user}…")
            self.spawn(self.cmd_rec(peer, user, edit=event))
            return
        if action == "aw" and len(parts) >= 3:
            bp = safe_int(parts[1], -1)
            user = norm_user(parts[2])
            if user is None:
                await event.answer("Invalid username")
                return
            self.watch.add(user, peer)
            await event.answer(f"Added @{user} to Watchlist")
            await self.cmd_user_card(
                peer, user, back_page=(bp if bp >= 0 else None), edit=event
            )
            return
        if action == "rw" and len(parts) >= 3:
            bp = safe_int(parts[1], -1)
            user = norm_user(parts[2])
            if user is None:
                await event.answer("Invalid username")
                return
            self.watch.remove(user)
            await event.answer(f"Removed @{user} from Watchlist")
            if bp >= 0:
                await self.cmd_watchlist(peer, page=bp, edit=event)
            else:
                await self.cmd_user_card(peer, user, back_page=None, edit=event)
            return
        if action in ("sn", "s60", "snap", "snap60") and len(parts) >= 2:
            user = norm_user(parts[1])
            if user is None:
                await event.answer("Invalid username")
                return
            tail = 60 if action in ("s60", "snap60") else 0
            await event.answer("Preparing Snapshot…")
            self.spawn(self.send_snap(peer, user, tail_seconds=tail))
            return
        if action in ("stp", "stopc") and len(parts) >= 2:
            user = norm_user(parts[1])
            if user is None:
                await event.answer("Invalid username")
                return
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
                await event.answer(f"Tap again to confirm stop @{user}")
                return
            if self.rec.stop(user):
                await event.answer(f"Stopping @{user} — sending file shortly")
                await self.cmd_status(peer, edit=event)
            else:
                await event.answer(f"@{user} is not recording")
                await self.cmd_status(peer, edit=event)
            return
        if action == "ask" and len(parts) >= 2:
            cmd = "addwatch" if parts[1] == "aw" else parts[1]
            await event.answer()
            await self.ask_arg(peer, sender_id, cmd, edit=event)
            return
        if action == "cxl":
            self.clear_pending(peer, sender_id)
            await event.answer("Cancelled")
            await self.cmd_menu(peer, edit=event)
            return

        await event.answer()

    async def set_commands(self) -> None:
        try:
            await self.client(
                functions.bots.SetBotCommandsRequest(
                    scope=types.BotCommandScopeDefault(),
                    lang_code="",
                    commands=[
                        types.BotCommand("menu", "Main menu"),
                        types.BotCommand("status", "Active recordings"),
                        types.BotCommand("watchlist", "Manage Watchlist"),
                        types.BotCommand("rec", "Record live now"),
                        types.BotCommand("snap", "Capture while recording"),
                        types.BotCommand("stop", "Stop recording"),
                        types.BotCommand("addwatch", "Add to Watchlist"),
                        types.BotCommand("removewatch", "Remove from Watchlist"),
                        types.BotCommand("health", "System status & disk space"),
                        types.BotCommand("help", "How to use"),
                    ],
                )
            )
        except Exception as exc:  # noqa: BLE001
            LOG.warning("set bot commands: %s", exc)

        # Configure the persistent Telegram Menu Button when Mini App HTTPS URL is set!
        if self.webapp_url.startswith("https://") and hasattr(
            functions.bots, "SetBotMenuButtonRequest"
        ):
            try:
                await self.client(
                    functions.bots.SetBotMenuButtonRequest(
                        user_id=types.InputUserEmpty(),
                        button=types.BotMenuButton(
                            text="Open App", url=self.webapp_url
                        ),
                    )
                )
                LOG.info("Telegram Mini App menu button configured: %s", self.webapp_url)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("set bot menu button failed: %s", exc)

    # -- supervised background loops -------------------------------------------

    async def _check_watchlist_once(self, poll_delay: float = 2.0) -> list[str]:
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
                        error = await self.rec.start(
                            user, streams, peer, title=title
                        )
                        if error is None:
                            started.append(user)
                            text, buttons = render_recording_started(
                                user, title=title, auto=True
                            )
                            await self.say(peer, text, buttons=buttons)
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
    p = argparse.ArgumentParser(description="TikLiveRec v6 — TikTok Live Recorder Bot + Mini App")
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
    p.add_argument(
        "--webapp-url",
        default=env_or("WEBAPP_URL", str(cfg.get("webapp_url") or "")),
        help="Public HTTPS URL of the embedded Telegram Mini App",
    )
    p.add_argument(
        "--webapp-host",
        default=env_or("WEBAPP_HOST", str(cfg.get("webapp_host") or "127.0.0.1")),
        help="Bind host for the Mini App web server (default: 127.0.0.1)",
    )
    p.add_argument(
        "--webapp-port",
        type=int,
        default=safe_int(env_or("WEBAPP_PORT", str(cfg.get("webapp_port") or "8080")), 8080),
        help="Bind port for the Mini App web server (0 to disable, default: 8080)",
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
        webapp_url=ns.webapp_url.strip().rstrip("/"),
        webapp_host=ns.webapp_host.strip() or "127.0.0.1",
        webapp_port=max(0, ns.webapp_port),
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
            "Bot will reject commands until configured."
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
        webapp_url=settings.webapp_url,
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

    # Start embedded Telegram Mini App server (if port > 0).
    webapp_server = None
    if settings.webapp_port > 0:
        from .webapp import MiniAppServer

        webapp_server = MiniAppServer(
            app=app,
            bot_token=settings.token,
            host=settings.webapp_host,
            port=settings.webapp_port,
        )
        try:
            await webapp_server.start()
        except OSError as exc:
            LOG.warning(
                "Mini App server could not bind %s:%d (%s) — continuing bot-only",
                settings.webapp_host,
                settings.webapp_port,
                exc,
            )
            webapp_server = None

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
        if webapp_server is not None:
            await webapp_server.stop()

        poll_task.cancel()
        tg_task.cancel()
        stop_task.cancel()
        await asyncio.gather(poll_task, tg_task, stop_task, return_exceptions=True)

        await recorder.cancel_all()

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
