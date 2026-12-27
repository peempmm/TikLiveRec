"""Resilient ffmpeg live stream recorder with candidate fallback and safe snapshots."""

from __future__ import annotations

import asyncio
import os
import shutil
import threading
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Callable, Optional, Sequence, Union

import aiohttp

from .config import LIVE_HEADERS, LIVE_UA, MIN_FREE_BYTES
from .log import LOG
from .media import (
    drop_local,
    ext_of,
    ffmpeg_run,
    finalize_recording,
    has_disk_space,
    is_disk_full,
)
from .models import Peer, RecordDone, Running, Stream, Watchlist
from .tiktok import pick_best_hls_variant
from .util import file_exists, file_size, format_ffmpeg_headers, norm_user

HeadersFn = Callable[[], dict[str, str]]


class Recorder:
    def __init__(
        self,
        directory: str,
        headers: Optional[dict[str, str]] = None,
        headers_fn: Optional[HeadersFn] = None,
        res_change_mode: str = "auto",
    ):
        self.dir = directory
        self.ffmpeg = shutil.which("ffmpeg")
        self._static_headers = dict(headers) if headers else LIVE_HEADERS.copy()
        self._headers_fn = headers_fn
        self.res_change_mode = res_change_mode
        # Unbounded queue prevents _watch() from deadlocking on shutdown.
        self.done: asyncio.Queue[RecordDone] = asyncio.Queue()
        self.mu = threading.Lock()
        self.active: dict[str, Running] = {}
        self.starting: set[str] = set()
        self.starting_tasks: dict[str, asyncio.Task[object]] = {}
        self.last_base: dict[str, float] = {}
        self.watchers: set[asyncio.Task[object]] = set()
        self._kill_tasks: set[asyncio.Task[object]] = set()

    def current_headers(self) -> dict[str, str]:
        if self._headers_fn is not None:
            try:
                return dict(self._headers_fn())
            except Exception as exc:  # noqa: BLE001
                LOG.debug("headers_fn failed, using static headers: %s", exc)
        return dict(self._static_headers)

    def is_recording(self, user: str) -> bool:
        u = norm_user(user)
        if u is None:
            return False
        with self.mu:
            return u in self.active

    def is_busy(self, user: str) -> bool:
        """True if currently recording or resolving stream to start."""
        u = norm_user(user)
        if u is None:
            return False
        with self.mu:
            return u in self.active or u in self.starting

    def active_users(self) -> list[tuple[str, float]]:
        """Return sorted (user, wall-clock start time) pairs."""
        with self.mu:
            out = [(u, r.wall or r.started) for u, r in self.active.items()]
        return sorted(out)

    def active_details(self) -> list[tuple[str, float, int, str]]:
        """Return sorted (user, wall_start, current_bytes, title) for live UI cards."""
        with self.mu:
            snapshot = [
                (u, r.wall or r.started, r.raw, r.title)
                for u, r in self.active.items()
            ]
        return sorted(
            (u, started, file_size(raw), title)
            for u, started, raw, title in snapshot
        )

    def active_info(self, user: str) -> Optional[tuple[float, int, str]]:
        """Return (wall_start, current_bytes, title) for one active recording."""
        u = norm_user(user)
        if u is None:
            return None
        with self.mu:
            r = self.active.get(u)
            if r is None:
                return None
            started, raw, title = r.wall or r.started, r.raw, r.title
        return started, file_size(raw), title

    def cooling_down(self, user: str, seconds: float = 20.0) -> bool:
        u = norm_user(user)
        if u is None:
            return False
        with self.mu:
            last = self.last_base.get(u)
        return last is not None and (time.monotonic() - last) < seconds

    def snapshot(self, user: str, tail_seconds: int = 0) -> Optional[str]:
        """Create a snapshot of an in-progress recording.

        If tail_seconds > 0, extracts only the last N seconds via ffmpeg
        (fast & tiny, avoids duplicating multi-GB files).
        Otherwise copies the in-progress raw file after checking disk space.
        """
        u = norm_user(user)
        if u is None:
            return None
        with self.mu:
            run = self.active.get(u)
            if run is None:
                return None
            raw = run.raw
        if not file_exists(raw):
            return None

        stem, ext = os.path.splitext(raw)
        uid = f"{int(time.time())}-{uuid.uuid4().hex[:6]}"
        out_dir = os.path.dirname(raw) or "."

        if tail_seconds > 0:
            if not self.ffmpeg:
                return None
            # Estimate modest needed space (min 50 MB or file size).
            needed = min(file_size(raw), 150 * 1024 * 1024)
            if not has_disk_space(out_dir, needed):
                raise RuntimeError("disk is too full to create a snapshot")
            dst = f"{stem}-snap-{uid}.mp4"
            try:
                ffmpeg_run(
                    [
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-y",
                        "-sseof",
                        f"-{int(tail_seconds)}",
                        "-i",
                        raw,
                        "-map",
                        "0:v:0",
                        "-map",
                        "0:a:0?",
                        "-c",
                        "copy",
                        "-movflags",
                        "+faststart",
                        "-avoid_negative_ts",
                        "make_zero",
                        "-f",
                        "mp4",
                        dst,
                    ],
                    timeout=90,
                )
                if file_exists(dst) and file_size(dst) > 0:
                    return dst
            except Exception as exc:  # noqa: BLE001
                LOG.warning("tail snapshot failed for %s: %s", u, exc)
                drop_local([dst])
            return None

        raw_sz = file_size(raw)
        # Need room for copy + remux.
        if not has_disk_space(out_dir, raw_sz):
            raise RuntimeError(
                "not enough free disk space for full snapshot — try /snap @user 60"
            )
        tmp = f"{stem}-snap-{uid}{ext}"
        try:
            shutil.copyfile(raw, tmp)
        except OSError as exc:
            drop_local([tmp])
            LOG.warning("snapshot copy failed for %s: %s", u, exc)
            return None
        return tmp

    async def _probe_hls(
        self, session: aiohttp.ClientSession, url: str, timeout: float = 15.0
    ) -> Optional[str]:
        """Verify HLS playlist is live and pin master playlists to best variant.

        Returns the ready URL (best media variant if master, else url) or None.
        """
        deadline = time.monotonic() + timeout
        delay = 0.5
        while True:
            try:
                async with session.get(
                    url, timeout=aiohttp.ClientTimeout(total=6)
                ) as resp:
                    if resp.status == 200:
                        text = await resp.text(errors="replace")
                        variant = pick_best_hls_variant(text, url)
                        if variant is None:
                            # Already a media playlist.
                            return url
                        try:
                            async with session.get(
                                variant, timeout=aiohttp.ClientTimeout(total=6)
                            ) as vresp:
                                if vresp.status == 200:
                                    return variant
                        except (aiohttp.ClientError, asyncio.TimeoutError):
                            pass
                    elif resp.status in (401, 403):
                        # Immediate auth/edge block — let caller try next candidate.
                        return None
            except (aiohttp.ClientError, asyncio.TimeoutError):
                pass
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(delay)
            delay = min(delay * 2, 2.5)

    async def _probe_flv(
        self, session: aiohttp.ClientSession, url: str
    ) -> bool:
        """Quickly check that an FLV stream endpoint responds with HTTP 200."""
        try:
            async with session.get(
                url, timeout=aiohttp.ClientTimeout(total=6)
            ) as resp:
                return resp.status == 200
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return False

    async def _select_working_stream(
        self, candidates: Sequence[Stream], headers: dict[str, str]
    ) -> list[tuple[Stream, str]]:
        """Order candidate streams with verified working targets first."""
        if not candidates:
            return []
        verified: list[tuple[Stream, str]] = []
        fallback: list[tuple[Stream, str]] = []

        async with aiohttp.ClientSession(
            headers=headers, cookie_jar=aiohttp.DummyCookieJar()
        ) as session:
            for idx, st in enumerate(candidates[:6]):
                if ".m3u8" in st.url:
                    # Wait longer only on the top candidate; probe backups quickly.
                    probe_timeout = 12.0 if idx == 0 else 4.0
                    resolved = await self._probe_hls(
                        session, st.url, timeout=probe_timeout
                    )
                    if resolved:
                        verified.append((st, resolved))
                        break
                    fallback.append((st, st.url))
                else:
                    ok = await self._probe_flv(session, st.url)
                    if ok:
                        verified.append((st, st.url))
                        break
                    fallback.append((st, st.url))

        return verified + fallback

    def _build_ffmpeg_args(
        self, url: str, raw: str, ext: str, headers: dict[str, str]
    ) -> list[str]:
        ua = headers.get("User-Agent") or LIVE_UA
        hdr_blob = format_ffmpeg_headers(headers)
        args = [
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            "-user_agent",
            ua,
        ]
        if hdr_blob:
            args += ["-headers", hdr_blob]
        args += [
            "-rw_timeout",
            "15000000",  # 15s socket timeout prevents infinite TCP stalls
            "-reconnect",
            "1",
            "-reconnect_streamed",
            "1",
            "-reconnect_on_network_error",
            "1",
            "-reconnect_on_http_error",
            "502,503,504",
            "-reconnect_delay_max",
            "5",
            "-i",
            url,
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-c",
            "copy",
        ]
        if ext == "flv":
            args += ["-f", "flv", raw]
        else:
            args += ["-f", "mpegts", raw]
        return args

    async def start(
        self,
        user: str,
        streams: Union[Stream, Sequence[Stream]],
        peer: Peer,
        title: str = "",
    ) -> Optional[str]:
        """Start recording a streamer, automatically falling back across candidates."""
        if not self.ffmpeg:
            return "ffmpeg not found in PATH"
        u = norm_user(user)
        if u is None:
            return f"invalid username: {user!r}"

        cand_list = [streams] if isinstance(streams, Stream) else list(streams)
        if not cand_list:
            return f"no stream URL available for @{u}"

        with self.mu:
            if u in self.active or u in self.starting:
                return f"@{u} is already recording"
            self.starting.add(u)
            task = asyncio.current_task()
            if task is not None:
                self.starting_tasks[u] = task
            self.last_base[u] = time.monotonic()

        try:
            os.makedirs(self.dir, exist_ok=True)
            free = shutil.disk_usage(self.dir).free
            if free < MIN_FREE_BYTES:
                return (
                    f"disk is full ({free >> 20} MB free) — "
                    "remove old files in asset/recordings"
                )

            headers = self.current_headers()
            targets = await self._select_working_stream(cand_list, headers)
            last_error = "could not start ffmpeg"

            for attempt_idx, (st, target_url) in enumerate(targets[:4]):
                ext = "flv" if st.ext == "flv" else "ts"
                ts_label = time.strftime("%Y%m%d-%H%M%S")
                raw = os.path.join(self.dir, u, f"{u}-{ts_label}.{ext}")
                os.makedirs(os.path.dirname(raw), exist_ok=True)
                args = self._build_ffmpeg_args(target_url, raw, ext, headers)

                try:
                    errf = open(raw + ".ffmpeg.log", "wb")
                except OSError:
                    errf = None

                try:
                    proc = await asyncio.create_subprocess_exec(
                        self.ffmpeg,
                        *args,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=errf if errf is not None else asyncio.subprocess.DEVNULL,
                    )
                except OSError as exc:
                    if errf is not None:
                        errf.close()
                    return str(exc)

                # Short startup health check: if this candidate fails immediately
                # (e.g. 403/404 or unsupported variant), try the next candidate!
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.2)
                    # Exited within 1.2s — treat as immediate failure if empty.
                    if errf is not None:
                        errf.close()
                    detail = self._read_log_tail(raw + ".ffmpeg.log")
                    drop_local([raw + ".ffmpeg.log"])
                    if file_size(raw) == 0:
                        drop_local([raw])
                        last_error = (
                            f"stream {attempt_idx + 1} ({st.ext}/{st.quality or 'auto'}) "
                            f"exited with {proc.returncode}"
                            + (f": {detail}" if detail else "")
                        )
                        LOG.warning("@%s: %s — trying fallback", u, last_error)
                        continue
                except asyncio.TimeoutError:
                    # Still running cleanly after 1.2s — capture has started!
                    pass

                run = Running(
                    proc=proc,
                    started=time.monotonic(),
                    raw=raw,
                    peer=peer,
                    wall=time.time(),
                    errf=errf,
                    stream_url=target_url,
                    title=title,
                )
                with self.mu:
                    self.active[u] = run
                watcher = asyncio.create_task(self._watch(u, run))
                self.watchers.add(watcher)
                watcher.add_done_callback(self.watchers.discard)
                LOG.info(
                    "@%s: recording started (%s, quality=%s, codec=%s)",
                    u,
                    ext,
                    st.quality or "auto",
                    st.codec or "unknown",
                )
                return None

            return last_error
        except asyncio.CancelledError:
            LOG.info("@%s: recording startup cancelled", u)
            return None
        finally:
            with self.mu:
                self.starting.discard(u)
                self.starting_tasks.pop(u, None)

    @staticmethod
    def _read_log_tail(path: str) -> str:
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            return " | ".join(lines[-3:])
        except OSError:
            return ""

    async def _watch(self, user: str, run: Running) -> None:
        rc = -1
        try:
            try:
                rc = await run.proc.wait()
            except Exception as exc:  # noqa: BLE001
                LOG.warning("@%s: ffmpeg wait failed: %s", user, exc)
        finally:
            if run.errf is not None:
                try:
                    run.errf.close()
                except OSError:
                    pass
                run.errf = None

        with self.mu:
            current = self.active.pop(user, None)
        if current is None:
            drop_local([run.raw + ".ffmpeg.log"])
            return

        error: Optional[BaseException] = None
        if rc != 0 and not run.stopped:
            detail = self._read_log_tail(run.raw + ".ffmpeg.log")
            if is_disk_full(rc, detail):
                error = RuntimeError("disk full (no space left on device)")
            else:
                error = RuntimeError(
                    f"ffmpeg exited with {rc}" + (f": {detail}" if detail else "")
                )
        drop_local([run.raw + ".ffmpeg.log"])

        if error:
            LOG.warning("@%s: ffmpeg stopped with error: %s", user, error)

        dur = time.monotonic() - run.started
        files: list[str] = [run.raw]
        if file_exists(run.raw) and file_size(run.raw) > 0:
            try:
                files = await asyncio.to_thread(
                    finalize_recording, run.raw, self.res_change_mode
                )
            except Exception as exc:  # noqa: BLE001
                LOG.warning("@%s: finalize failed: %s", user, exc)
                files = [run.raw]
            if files and run.raw not in files:
                drop_local([run.raw])

        await self.done.put(
            RecordDone(
                user=user,
                peer=run.peer,
                files=files,
                dur=dur,
                error=error,
                stopped=run.stopped,
                title=run.title,
            )
        )

    async def _escalate_kill(self, proc: asyncio.subprocess.Process, delay: float = 5.0) -> None:
        try:
            await asyncio.wait_for(proc.wait(), timeout=delay)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    def stop(self, user: str) -> bool:
        """Stop an active OR starting recording, with SIGKILL escalation."""
        u = norm_user(user)
        if u is None:
            return False
        with self.mu:
            start_task = self.starting_tasks.get(u)
            run = self.active.get(u)
            if run is not None:
                run.stopped = True

        stopped = False
        if start_task is not None and not start_task.done():
            start_task.cancel()
            stopped = True
        if run is not None:
            try:
                run.proc.terminate()
            except ProcessLookupError:
                pass
            try:
                kt = asyncio.create_task(self._escalate_kill(run.proc, delay=5.0))
                self._kill_tasks.add(kt)
                kt.add_done_callback(self._kill_tasks.discard)
            except RuntimeError:
                pass
            stopped = True
        return stopped

    async def cancel_all(self, finalize_timeout: float = 20.0) -> None:
        """Stop all starting/active recordings, kill stubborn ffmpeg, and await finalization."""
        with self.mu:
            start_tasks = list(self.starting_tasks.values())
            runs = list(self.active.values())
            watchers = list(self.watchers)

        for t in start_tasks:
            t.cancel()
        if start_tasks:
            await asyncio.gather(*start_tasks, return_exceptions=True)

        for run in runs:
            run.stopped = True
            try:
                run.proc.terminate()
            except ProcessLookupError:
                pass

        # Wait up to 5s for graceful ffmpeg exit, then force SIGKILL.
        if runs:
            await asyncio.gather(
                *(self._escalate_kill(r.proc, delay=5.0) for r in runs),
                return_exceptions=True,
            )

        if watchers:
            await asyncio.gather(
                *(asyncio.wait_for(task, timeout=finalize_timeout) for task in watchers),
                return_exceptions=True,
            )

    def recover_stale(
        self,
        min_age: timedelta,
        watchlist: Optional[Watchlist] = None,
    ) -> list[RecordDone]:
        """Finalize orphaned .ts/.flv files from a prior crash and return deliverable items."""
        recovered: list[RecordDone] = []
        try:
            entries = list(os.scandir(self.dir))
        except OSError:
            return recovered

        now = time.time()
        min_sec = min_age.total_seconds()
        for entry in entries:
            if not entry.is_dir():
                continue
            u = norm_user(entry.name)
            if u is None:
                continue
            try:
                files = list(os.scandir(entry.path))
            except OSError:
                continue
            for f in files:
                raw = f.path
                if ext_of(raw) not in (".ts", ".flv"):
                    continue
                try:
                    st = f.stat()
                except OSError:
                    continue
                if (now - st.st_mtime) <= min_sec:
                    continue
                if st.st_size == 0:
                    drop_local([raw])
                    continue
                try:
                    out_files = finalize_recording(raw, self.res_change_mode)
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("recover %s failed: %s", raw, exc)
                    continue
                if out_files and raw not in out_files:
                    drop_local([raw])
                peer = watchlist.peer(u) if watchlist is not None else None
                if peer is not None and peer.input_peer() is not None:
                    recovered.append(
                        RecordDone(
                            user=u,
                            peer=peer,
                            files=out_files,
                            dur=0.0,
                            error=None,
                            stopped=True,
                        )
                    )
        return recovered
