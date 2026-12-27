"""Data containers and persistent Watchlist shared across TikLiveRec."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from telethon import types

from .log import LOG
from .util import norm_user


@dataclass(frozen=True)
class Peer:
    kind: str
    id: int
    access_hash: int = 0

    def input_peer(self) -> Optional[Any]:
        """Return a Telegram InputPeer, or None when unusable."""
        if self.kind == "user":
            if self.id == 0 or self.access_hash == 0:
                return None
            return types.InputPeerUser(user_id=self.id, access_hash=self.access_hash)
        if self.kind == "channel":
            if self.id == 0 or self.access_hash == 0:
                return None
            return types.InputPeerChannel(
                channel_id=self.id, access_hash=self.access_hash
            )
        if self.kind == "chat":
            if self.id == 0:
                return None
            return types.InputPeerChat(chat_id=self.id)
        return None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"kind": self.kind, "id": self.id}
        if self.access_hash:
            d["access_hash"] = self.access_hash
        return d

    @staticmethod
    def from_dict(raw: Any) -> "Peer":
        if not isinstance(raw, dict):
            return Peer("", 0, 0)
        try:
            pid = int(raw.get("id") or 0)
            ah = int(raw.get("access_hash") or 0)
        except (TypeError, ValueError):
            return Peer("", 0, 0)
        return Peer(str(raw.get("kind") or ""), pid, ah)


def peer_from_entity(entity: Any) -> Peer:
    if isinstance(entity, types.User):
        return Peer("user", entity.id, int(getattr(entity, "access_hash", 0) or 0))
    if isinstance(entity, types.Chat):
        return Peer("chat", entity.id, 0)
    if isinstance(entity, types.Channel):
        return Peer("channel", entity.id, int(getattr(entity, "access_hash", 0) or 0))
    return Peer("", 0, 0)


@dataclass(frozen=True)
class Stream:
    url: str
    ext: str  # "mp4" (HLS) or "flv"
    codec: str = ""  # "h264", "hevc", etc.
    quality: str = ""  # "origin", "hd", "sd", etc.


@dataclass
class LiveInfo:
    room_id: int = 0
    title: str = ""
    live: bool = False
    user_exists: Optional[bool] = None
    avatar: str = ""
    streams: list[Stream] = field(default_factory=list)
    restricted: bool = False

    @property
    def stream_url(self) -> str:
        return self.streams[0].url if self.streams else ""

    @property
    def stream_ext(self) -> str:
        return self.streams[0].ext if self.streams else ""


@dataclass
class VideoInfo:
    duration: float = 0.0
    width: int = 0  # Effective display width (after SAR + rotation)
    height: int = 0  # Effective display height (after SAR + rotation)
    coded_width: int = 0
    coded_height: int = 0
    codec: str = ""
    rotation: int = 0


@dataclass(frozen=True)
class ResSegment:
    start: float
    end: float
    width: int
    height: int

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


@dataclass
class OutItem:
    path: str
    photo: bool = False
    doc: bool = False
    dur: float = 0.0
    w: int = 0
    h: int = 0
    thumb: str = ""
    part_index: int = 0


@dataclass
class CapInfo:
    user: str
    size: int
    dur: float
    parts: int
    title: str = ""


@dataclass
class RecordDone:
    user: str
    peer: Peer
    files: list[str]
    dur: float
    error: Optional[BaseException]
    stopped: bool
    title: str = ""


@dataclass
class Running:
    proc: asyncio.subprocess.Process
    started: float
    raw: str
    peer: Peer
    wall: float = 0.0
    stopped: bool = False
    errf: Any = None
    stream_url: str = ""
    title: str = ""


class Watchlist:
    """Thread-safe persistent mapping: normalized_username -> delivery Peer."""

    def __init__(self, path: str = ""):
        self.path = path
        self.users: dict[str, Peer] = {}
        self.mu = threading.Lock()
        if path:
            self._load()

    def _load(self) -> None:
        try:
            body = Path(self.path).read_text(encoding="utf-8")
        except OSError:
            return
        try:
            doc = json.loads(body)
        except ValueError:
            LOG.warning("watchlist %s is not valid JSON; starting empty", self.path)
            return
        if isinstance(doc, dict):
            for user, value in doc.items():
                if isinstance(value, dict):
                    peer = Peer.from_dict(value)
                else:
                    try:
                        peer = Peer("user", int(value), 0)
                    except (TypeError, ValueError):
                        continue
                u = norm_user(str(user))
                if u:
                    # Prefer deliverable peers when merging case duplicates.
                    existing = self.users.get(u)
                    if existing is None or (
                        existing.input_peer() is None and peer.input_peer() is not None
                    ):
                        self.users[u] = peer
        elif isinstance(doc, list):
            for user in doc:
                u = norm_user(str(user))
                if u:
                    self.users[u] = Peer("", 0, 0)

    def _persist_locked(self) -> None:
        if not self.path:
            return
        try:
            target = Path(self.path)
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(target.suffix + ".tmp")
            tmp.write_text(
                json.dumps(
                    {u: p.to_dict() for u, p in sorted(self.users.items())},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            os.replace(tmp, target)
        except OSError as exc:
            LOG.warning("watchlist save failed: %s", exc)

    def add(self, user: str, peer: Peer) -> Optional[str]:
        u = norm_user(user)
        if u is None:
            return None
        with self.mu:
            self.users[u] = peer
            self._persist_locked()
        return u

    def remove(self, user: str) -> bool:
        u = norm_user(user)
        if u is None:
            return False
        with self.mu:
            removed = self.users.pop(u, None) is not None
            if removed:
                self._persist_locked()
        return removed

    def has(self, user: str) -> bool:
        u = norm_user(user)
        if u is None:
            return False
        with self.mu:
            return u in self.users

    def peer(self, user: str) -> Optional[Peer]:
        u = norm_user(user)
        if u is None:
            return None
        with self.mu:
            return self.users.get(u)

    def list(self) -> list[str]:
        with self.mu:
            return sorted(self.users)

    def items(self) -> list[tuple[str, Peer]]:
        with self.mu:
            return sorted(self.users.items())
