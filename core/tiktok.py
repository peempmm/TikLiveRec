"""TikTok web API client, multi-format cookie loader, and stream extractors."""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import quote, urljoin

import aiohttp

from .config import ASSET, LIVE_HEADERS, RESTRICTED_HINT
from .log import LOG
from .models import LiveInfo, Stream
from .util import safe_int

# Compiled regexes for HTML fallback parsing.
_SIGI_STATE_RE = re.compile(
    r'<script[^>]+id="(?:SIGI_STATE|__UNIVERSAL_DATA_FOR_REHYDRATION__)"[^>]*>(.*?)</script>',
    re.DOTALL,
)
_ROOM_ID_RE = re.compile(r'"(?:roomId|room_id)"\s*:\s*"?(\d{6,})"?')
_LIVE_ROOM_STATUS_RE = re.compile(r'"liveRoomStatus"\s*:\s*(\d+)')
_PAGE_TITLE_RE = re.compile(r'"title"\s*:\s*"((?:[^"\\]|\\.)*)"')
_BANDWIDTH_RE = re.compile(r"BANDWIDTH=(\d+)")
_RESOLUTION_RE = re.compile(r"RESOLUTION=(\d+)x(\d+)")

WEBCAST_ENDPOINTS = (
    "https://webcast.tiktok.com/webcast/room/info/",
    "https://webcast.us.tiktok.com/webcast/room/info/",
)


# ---------------------------------------------------------------------------
# Cookie loading
# ---------------------------------------------------------------------------


def _cookies_from_netscape(text: str) -> dict[str, str]:
    """Parse a Netscape / curl cookie jar, preserving #HttpOnly_ entries."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.rstrip("\r")
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_") :]
        elif line.startswith("#") or not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) >= 7 and parts[5]:
            out[parts[5]] = parts[6]
    return out


def _cookies_from_json(text: str) -> dict[str, str]:
    """Parse cookies.json: dict, {'cookies': {...}}, or browser extension list."""
    try:
        doc = json.loads(text)
    except ValueError:
        return {}
    out: dict[str, str] = {}
    if isinstance(doc, dict):
        source = doc.get("cookies") if isinstance(doc.get("cookies"), dict) else doc
        for name, value in source.items():
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                out[str(name)] = str(value)
    elif isinstance(doc, list):
        for item in doc:
            if not isinstance(item, dict):
                continue
            name, value = item.get("name"), item.get("value")
            if name and value is not None:
                out[str(name)] = str(value)
    return out


def _cookies_from_header(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in text.split(";"):
        if "=" in part:
            name, _, value = part.strip().partition("=")
            if name:
                out[name] = value.strip()
    return out


def load_cookies(raw: str) -> dict[str, str]:
    """Load cookies from a file path, JSON string, Netscape jar, or Cookie header."""
    raw = (raw or "").strip()
    if not raw:
        return {}
    text = raw
    if os.path.isfile(raw):
        try:
            text = Path(raw).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            LOG.warning("cookie file read failed (%s): %s", raw, exc)
            return {}
    if text.lstrip().startswith(("{", "[")):
        return _cookies_from_json(text)
    if "\t" in text:
        return _cookies_from_netscape(text)
    return _cookies_from_header(text)


def default_cookie_source() -> str:
    """First cookie source found: $TIKTOK_COOKIES, asset/cookies.json, asset/cookies.txt."""
    env = os.environ.get("TIKTOK_COOKIES", "").strip()
    if env:
        return env
    for name in ("cookies.json", "cookies.txt"):
        path = ASSET / name
        if path.is_file():
            return str(path)
    return ""


# ---------------------------------------------------------------------------
# Restricted error helpers
# ---------------------------------------------------------------------------


class TikTokRestricted(RuntimeError):
    """TikTok returned status_code 4003110: room requires login / fresh cookies."""

    RESTRICTED_HINT = RESTRICTED_HINT


def is_restricted(doc: Any) -> bool:
    if not isinstance(doc, dict):
        return False
    return safe_int(doc.get("status_code"), 0) == 4003110


# ---------------------------------------------------------------------------
# Stream extraction & HLS variant selection
# ---------------------------------------------------------------------------


def first_digits(values: Iterable[Any]) -> str:
    for raw in values:
        if raw is None:
            continue
        text = raw if isinstance(raw, str) else json.dumps(raw)
        m = re.search(r"\d+", text)
        if m:
            return m.group(0)
    return ""


def sdk_vcodec(s: str) -> str:
    if not s:
        return ""
    try:
        doc = json.loads(s)
    except ValueError:
        return ""
    return str(doc.get("VCodec") or "").lower() if isinstance(doc, dict) else ""


def _dedupe_streams(streams: Iterable[Stream]) -> list[Stream]:
    seen: set[str] = set()
    out: list[Stream] = []
    for st in streams:
        url = (st.url or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        out.append(Stream(url=url, ext=st.ext, codec=st.codec, quality=st.quality))
    return out


def parse_stream_candidates(encoded: str) -> tuple[list[Stream], int]:
    """Extract ordered candidate Streams from TikTok pull_data.stream_data JSON.

    Priority order:
      1. H.264 HLS (origin -> hd -> sd -> other)
      2. H.264 FLV (origin -> hd -> sd -> other)
      3. Any codec HLS (origin -> hd -> sd -> other)
      4. Any codec FLV (origin -> hd -> sd -> other)

    Returning all candidates lets the recorder seamlessly fall back from a
    failing HLS URL to FLV (or a different quality tier) instead of aborting.
    """
    if not encoded:
        return [], 0
    try:
        doc = json.loads(encoded)
    except ValueError:
        return [], 0
    if not isinstance(doc, dict):
        return [], 0

    common = doc.get("common") or {}
    room_id = safe_int(common.get("room_id"), 0) if isinstance(common, dict) else 0
    data = doc.get("data") or {}
    if not isinstance(data, dict):
        return [], room_id

    entries: list[tuple[str, dict[str, Any]]] = []
    ordered_qualities = ("origin", "uhd_60", "uhd", "hd_60", "hd", "sd", "ld")
    visited_keys: set[str] = set()

    for q in ordered_qualities:
        variants = data.get(q)
        if not isinstance(variants, dict):
            continue
        visited_keys.add(q)
        for vname in ("main", "dtsc"):
            p = variants.get(vname)
            if isinstance(p, dict) and (p.get("hls") or p.get("flv")):
                entries.append((q, p))
        for vname, p in variants.items():
            if vname not in ("main", "dtsc") and isinstance(p, dict) and (
                p.get("hls") or p.get("flv")
            ):
                entries.append((q, p))

    for q, variants in data.items():
        if q in visited_keys or not isinstance(variants, dict):
            continue
        for p in variants.values():
            if isinstance(p, dict) and (p.get("hls") or p.get("flv")):
                entries.append((str(q), p))

    h264_hls: list[Stream] = []
    h264_flv: list[Stream] = []
    other_hls: list[Stream] = []
    other_flv: list[Stream] = []

    for quality, p in entries:
        codec = sdk_vcodec(str(p.get("sdk_params") or ""))
        is_h264 = not codec or codec in ("h264", "avc", "avc1")
        hls = str(p.get("hls") or "").strip()
        flv = str(p.get("flv") or "").strip()
        if hls:
            st = Stream(url=hls, ext="mp4", codec=codec, quality=quality)
            (h264_hls if is_h264 else other_hls).append(st)
        if flv:
            st = Stream(url=flv, ext="flv", codec=codec, quality=quality)
            (h264_flv if is_h264 else other_flv).append(st)

    candidates = _dedupe_streams([*h264_hls, *h264_flv, *other_hls, *other_flv])
    return candidates, room_id


def parse_stream_data(encoded: str) -> tuple[str, str, int]:
    """Backwards-compatible single-best-stream helper: (url, ext, room_id)."""
    candidates, room_id = parse_stream_candidates(encoded)
    if not candidates:
        return "", "", room_id
    return candidates[0].url, candidates[0].ext, room_id


def pick_flv(raw: Any) -> str:
    if isinstance(raw, str):
        if raw.startswith('"'):
            try:
                decoded = json.loads(raw)
                if isinstance(decoded, str):
                    return decoded
            except ValueError:
                pass
        return raw.strip()
    if isinstance(raw, dict):
        for key in ("FULL_HD1", "HD1", "DEFAULT", "SD2", "SD1"):
            if raw.get(key):
                return str(raw[key]).strip()
        for value in raw.values():
            if value:
                return str(value).strip()
    return ""


def _extract_streams_from_room_dict(data: dict[str, Any]) -> tuple[list[Stream], int]:
    """Extract all candidate streams from a webcast room/info or liveRoom dict."""
    streams: list[Stream] = []
    room_id = 0

    # 1. live_core_sdk_data / streamData
    sdk_str = ""
    sdk_container = data.get("live_core_sdk_data") or data.get("streamData") or {}
    if isinstance(sdk_container, dict):
        pull_data = sdk_container.get("pull_data")
        if isinstance(pull_data, dict):
            sdk_str = str(pull_data.get("stream_data") or "")
    if sdk_str:
        cands, s_room = parse_stream_candidates(sdk_str)
        streams.extend(cands)
        if s_room:
            room_id = s_room

    # 2. Legacy stream_url fields
    stream_url = data.get("stream_url") or {}
    if isinstance(stream_url, dict):
        hls = str(stream_url.get("hls_pull_url") or "").strip()
        if hls:
            streams.append(Stream(url=hls, ext="mp4", quality="hls_pull"))
        flv_raw = stream_url.get("flv_pull_url")
        if isinstance(flv_raw, dict):
            for key in ("FULL_HD1", "HD1", "DEFAULT", "SD2", "SD1"):
                if flv_raw.get(key):
                    streams.append(
                        Stream(url=str(flv_raw[key]).strip(), ext="flv", quality=key)
                    )
            for k, v in flv_raw.items():
                if v:
                    streams.append(
                        Stream(url=str(v).strip(), ext="flv", quality=str(k))
                    )
        else:
            flv = pick_flv(flv_raw)
            if flv:
                streams.append(Stream(url=flv, ext="flv", quality="flv_pull"))
        rtmp = str(stream_url.get("rtmp_pull_url") or "").strip()
        if rtmp:
            streams.append(Stream(url=rtmp, ext="flv", quality="rtmp_pull"))

    return _dedupe_streams(streams), room_id


def master_variants(text: str) -> list[str]:
    """Return variant playlist URLs listed in an HLS master playlist."""
    lines = text.splitlines()
    out: list[str] = []
    for i, line in enumerate(lines):
        if not line.strip().startswith("#EXT-X-STREAM-INF"):
            continue
        for nxt in lines[i + 1 :]:
            nxt = nxt.strip()
            if not nxt or nxt.startswith("#"):
                continue
            out.append(nxt)
            break
    return out


def pick_best_hls_variant(master_text: str, base_url: str) -> Optional[str]:
    """Select the highest-resolution / highest-bandwidth media playlist URL.

    Pinning ffmpeg to a single fixed media variant prevents unwanted mid-stream
    ABR quality drops (which otherwise cause resolution jumps inside the MP4).
    Returns None if master_text is already a media playlist.
    """
    lines = master_text.splitlines()
    ranked: list[tuple[int, int, str]] = []
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith("#EXT-X-STREAM-INF"):
            continue
        bw_m = _BANDWIDTH_RE.search(stripped)
        res_m = _RESOLUTION_RE.search(stripped)
        pixels = (int(res_m.group(1)) * int(res_m.group(2))) if res_m else 0
        bw = int(bw_m.group(1)) if bw_m else 0
        for nxt in lines[i + 1 :]:
            nxt = nxt.strip()
            if not nxt or nxt.startswith("#"):
                continue
            ranked.append((pixels, bw, urljoin(base_url, nxt)))
            break
    if not ranked:
        return None
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return ranked[0][2]


# ---------------------------------------------------------------------------
# Live info parsing (API + HTML)
# ---------------------------------------------------------------------------


def parse_live_api(body: bytes | str) -> LiveInfo:
    try:
        doc = json.loads(body)
    except (ValueError, TypeError):
        raise ValueError("response is not JSON (possible bot check)") from None
    if not isinstance(doc, dict):
        raise ValueError("unexpected API payload")

    info = LiveInfo()
    if is_restricted(doc):
        info.restricted = True

    data = doc.get("data")
    if not isinstance(data, dict):
        data = {}
    live_room = data.get("liveRoom")
    user = data.get("user")
    if not isinstance(live_room, dict):
        live_room = {}
    if not isinstance(user, dict):
        user = {}

    if user.get("uniqueId") or user.get("id"):
        info.user_exists = True
    elif safe_int(doc.get("statusCode"), 0) in (10202, 10221):
        # TikTok "user doesn't exist" / "banned" status codes.
        info.user_exists = False

    info.live = (
        safe_int(data.get("status"), 0) == 2
        or safe_int(live_room.get("status"), 0) == 2
    )
    digits = first_digits(
        [data.get("room_id"), live_room.get("roomId"), user.get("roomId")]
    )
    if digits:
        info.room_id = int(digits)
    info.title = str(live_room.get("title") or data.get("title") or "")
    info.avatar = str(user.get("avatarMedium") or user.get("avatarLarger") or "")

    streams, stream_room = _extract_streams_from_room_dict(live_room)
    if not streams and data:
        streams, s2 = _extract_streams_from_room_dict(data)
        if not stream_room:
            stream_room = s2
    info.streams = streams
    if info.room_id == 0:
        info.room_id = stream_room

    if info.live and info.room_id == 0 and not info.streams:
        raise ValueError("live reported but no room id or stream url")
    return info


def _find_live_room_in_json(obj: Any) -> Optional[dict[str, Any]]:
    """Locate the LiveRoom / liveRoomUserInfo node inside TikTok SSR JSON."""
    if not isinstance(obj, dict):
        return None
    # SIGI_STATE layout: LiveRoom.liveRoomUserInfo
    lr = obj.get("LiveRoom")
    if isinstance(lr, dict):
        uinfo = lr.get("liveRoomUserInfo")
        if isinstance(uinfo, dict):
            return uinfo
    # __UNIVERSAL_DATA_FOR_REHYDRATION__ layout
    default_scope = obj.get("__DEFAULT_SCOPE__")
    if isinstance(default_scope, dict):
        for key in ("webapp.live-detail", "webapp.user-detail"):
            node = default_scope.get(key)
            if isinstance(node, dict):
                if isinstance(node.get("liveRoomUserInfo"), dict):
                    return node["liveRoomUserInfo"]
                if isinstance(node.get("liveRoom"), dict):
                    return node
    return None


def parse_live_html(page: str) -> LiveInfo:
    """Parse TikTok /@user/live HTML, preferring structured SSR JSON over regex."""
    info = LiveInfo()

    # 1. Try structured SSR JSON first (avoids sidebar/recommended room false matches).
    for match in _SIGI_STATE_RE.finditer(page):
        raw_json = match.group(1).strip()
        if not raw_json:
            continue
        try:
            doc = json.loads(raw_json)
        except ValueError:
            continue
        node = _find_live_room_in_json(doc)
        if node is None:
            continue
        user = node.get("user") if isinstance(node.get("user"), dict) else {}
        live_room = (
            node.get("liveRoom") if isinstance(node.get("liveRoom"), dict) else {}
        )
        if user.get("uniqueId") or user.get("id"):
            info.user_exists = True
        digits = first_digits([live_room.get("roomId"), user.get("roomId")])
        if digits:
            info.room_id = int(digits)
        status = safe_int(live_room.get("status"), 0)
        if status == 0:
            status = safe_int(user.get("liveRoomStatus"), 0)
        info.live = status == 2
        info.title = str(live_room.get("title") or "")
        info.avatar = str(
            user.get("avatarMedium") or user.get("avatarLarger") or ""
        )
        streams, s_room = _extract_streams_from_room_dict(live_room)
        info.streams = streams
        if info.room_id == 0:
            info.room_id = s_room
        if info.room_id or info.streams or info.user_exists is not None:
            return info

    # 2. Fallback regex extraction (with fixed optional trailing quote).
    m = _ROOM_ID_RE.search(page)
    if m is None:
        return info
    info.room_id = safe_int(m.group(1), 0)
    t = _LIVE_ROOM_STATUS_RE.search(page)
    if t:
        info.live = safe_int(t.group(1), 0) == 2
    title_m = _PAGE_TITLE_RE.search(page)
    if title_m:
        raw_title = title_m.group(1)
        try:
            info.title = json.loads('"' + raw_title + '"')
        except ValueError:
            info.title = raw_title
    return info


# ---------------------------------------------------------------------------
# TikTok HTTP Client
# ---------------------------------------------------------------------------


class TikTokClient:
    def __init__(self, session_id: str = "", cookies: str = ""):
        self.session_id = session_id.strip()
        self.cookies: dict[str, str] = load_cookies(cookies or default_cookie_source())
        if self.session_id:
            # Explicit -sessionid always overrides cookie file's sessionid.
            self.cookies["sessionid"] = self.session_id
        if self.cookies:
            LOG.info("loaded %d TikTok cookie(s)", len(self.cookies))
        else:
            LOG.warning("no TikTok cookies found — restricted lives may fail")
        self.session: Optional[aiohttp.ClientSession] = None

    def has_session_cookie(self) -> bool:
        return bool(self.cookies.get("sessionid") or self.cookies.get("sessionid_ss"))

    def cookie_header(self) -> str:
        return "; ".join(f"{name}={value}" for name, value in self.cookies.items())

    def stream_headers(self) -> dict[str, str]:
        """Fresh HTTP headers (including latest rotated cookies) for HLS/FLV."""
        headers = LIVE_HEADERS.copy()
        if self.cookies:
            headers["Cookie"] = self.cookie_header()
        return headers

    def _sync_cookie_header(self) -> None:
        headers = getattr(self.session, "headers", None)
        if headers is not None and self.cookies:
            headers["Cookie"] = self.cookie_header()

    async def start(self) -> None:
        # Use DummyCookieJar so aiohttp's internal jar never duplicates/conflicts
        # with our manually managed & rotated Cookie header.
        self.session = aiohttp.ClientSession(
            headers=self.stream_headers(),
            cookie_jar=aiohttp.DummyCookieJar(),
            timeout=aiohttp.ClientTimeout(total=25),
        )

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()
            self.session = None

    async def _request(self, endpoint: str) -> tuple[int, bytes]:
        """HTTP GET with transient network/5xx retry and Set-Cookie rotation."""
        assert self.session is not None, "TikTokClient not started"
        delay = 0.5
        last_status = 0
        for attempt in range(4):
            try:
                async with self.session.get(endpoint) as resp:
                    last_status = resp.status
                    fresh = getattr(resp, "cookies", {}) or {}
                    changed = False
                    for name, morsel in fresh.items():
                        value = getattr(morsel, "value", morsel)
                        if value and name not in ("sessionid", "sessionid_ss"):
                            new_val = str(value)
                            if self.cookies.get(str(name)) != new_val:
                                self.cookies[str(name)] = new_val
                                changed = True
                    if changed:
                        self._sync_cookie_header()
                    body = await resp.read()
                    if resp.status in (500, 502, 503, 504) and attempt < 3:
                        LOG.debug(
                            "transient http %d from %s (attempt %d)",
                            resp.status,
                            endpoint,
                            attempt + 1,
                        )
                    else:
                        return resp.status, body
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_status = 0
                LOG.debug(
                    "request %s attempt %d failed: %s", endpoint, attempt + 1, exc
                )
            if attempt < 3:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 4.0)
        return last_status, b""

    async def get(self, endpoint: str) -> bytes:
        status, body = await self._request(endpoint)
        if status == 200:
            return body
        if status in (403, 429):
            await asyncio.sleep(2.0)
            status, body = await self._request(endpoint)
            if status == 200:
                return body
        raise RuntimeError(f"http {status}")

    @staticmethod
    def _room_endpoint(username: str) -> str:
        return (
            "https://www.tiktok.com/api-live/user/room/"
            "?aid=1988&sourceType=54&uniqueId=" + quote(username, safe="")
        )

    async def check_live(self, username: str) -> LiveInfo:
        """Check live status efficiently.

        1. Queries /api-live/user/room/ (returns user existence, live status,
           room_id, and often ready-to-use streamData in a single call).
        2. If API cleanly confirms user is offline, returns immediately without
           hammering /@user/live (halves request volume & avoids 403 bans).
        3. Falls back to /@user/live HTML only when API failed, was restricted,
           or was inconclusive.
        """
        api_info: Optional[LiveInfo] = None
        api_err: Optional[BaseException] = None
        try:
            body = await self.get(self._room_endpoint(username))
            api_info = parse_live_api(body)
        except (
            ValueError,
            RuntimeError,
            aiohttp.ClientError,
            asyncio.TimeoutError,
        ) as exc:
            api_err = exc

        if api_info is not None:
            if api_info.live:
                return api_info
            # Trust clean offline answer when user is confirmed and not restricted.
            if not api_info.restricted and api_info.user_exists is not None:
                return api_info

        # Do not hammer HTML page when already rate-limited.
        if isinstance(api_err, RuntimeError) and any(
            code in str(api_err) for code in ("403", "429")
        ):
            raise RuntimeError(f"api: {api_err}; live page: skipped (rate limited)")

        html_info: Optional[LiveInfo] = None
        html_err: Optional[BaseException] = None
        try:
            url = f"https://www.tiktok.com/@{quote(username, safe='')}/live"
            page = await self.get(url)
            html_info = parse_live_html(page.decode("utf-8", errors="replace"))
        except (RuntimeError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
            html_err = exc

        if html_info is not None and (html_info.live or html_info.room_id):
            return html_info
        if api_info is not None:
            return api_info
        raise RuntimeError(f"api: {api_err}; live page: {html_err}")

    async def get_streams(self, room_id: int) -> tuple[list[Stream], str]:
        """Fetch ordered candidate streams from webcast room/info endpoints."""
        if not room_id:
            raise ValueError("missing room id")

        last_err: Optional[BaseException] = None
        restricted = False
        for base in WEBCAST_ENDPOINTS:
            endpoint = f"{base}?aid=1988&room_id={room_id}&enter_from=web_livestream"
            try:
                body = await self.get(endpoint)
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                continue
            try:
                doc = json.loads(body)
            except ValueError:
                last_err = ValueError("room info is not JSON (possible bot check)")
                continue
            if not isinstance(doc, dict):
                last_err = ValueError("unexpected room info payload")
                continue
            if is_restricted(doc):
                restricted = True
                continue
            data = doc.get("data")
            if not isinstance(data, dict):
                data = {}
            title = str(data.get("title") or "")
            streams, _ = _extract_streams_from_room_dict(data)
            if streams:
                return streams, title
            last_err = ValueError(f"no stream url for room {room_id}")

        if restricted:
            raise TikTokRestricted(RESTRICTED_HINT)
        if last_err is not None:
            raise last_err
        raise ValueError(f"no stream url for room {room_id}")

    async def resolve_streams(self, info: LiveInfo) -> tuple[list[Stream], str]:
        """Return all usable candidate streams for a live LiveInfo.

        Uses streams already extracted during check_live first; supplements with
        webcast/room/info when needed (or when only 1 stream was found so we have
        a fallback if that URL fails).
        """
        streams: list[Stream] = list(info.streams)
        title = info.title

        if not streams and info.room_id:
            fetched, fetched_title = await self.get_streams(info.room_id)
            streams.extend(fetched)
            title = title or fetched_title
        elif len(streams) == 1 and info.room_id:
            # Best-effort fetch additional fallback streams (e.g. FLV if we only got HLS).
            try:
                fetched, fetched_title = await asyncio.wait_for(
                    self.get_streams(info.room_id), timeout=12
                )
                streams.extend(fetched)
                title = title or fetched_title
            except Exception as exc:  # noqa: BLE001
                LOG.debug("secondary stream lookup for room %s: %s", info.room_id, exc)

        return _dedupe_streams(streams), title
