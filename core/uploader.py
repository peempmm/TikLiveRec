"""Telegram MTProto uploader and media delivery pipeline with guaranteed thumbnails."""

from __future__ import annotations

import asyncio
import itertools
import os
from typing import Any, Callable, Optional

from telethon import errors, functions, helpers, types

from .config import (
    ALBUM_MAX,
    MAX_FILE_PARTS,
    MAX_UPLOAD_BYTES,
    UPLOAD_PART_SIZE,
)
from .log import LOG
from .media import (
    drop_local,
    extract_flv_part,
    extract_stream_part,
    finalize_stream,
    has_disk_space,
    is_disk_full,
    is_recorded_media,
    is_video_file,
    make_collage,
    make_thumbnail,
    plan_flv_split,
    plan_stream_split,
    probe_video_info,
    split_video,
)
from .models import CapInfo, OutItem, Peer, RecordDone
from .util import caption_html, file_exists, file_size, html_escape, human_size


class TelegramUploader:
    """Reliable MTProto file uploader with FloodWait handling and thumbnails."""

    def __init__(self, client: Any, workers: int = 2) -> None:
        self.client = client
        self.workers = max(1, workers)

    async def upload_big_parallel(
        self,
        path: str,
        part_size: int = UPLOAD_PART_SIZE,
        workers: Optional[int] = None,
    ) -> types.InputFileBig:
        """Stream a >10 MB file with parallel 512 KB workers and per-part retries."""
        size = file_size(path)
        if size <= 0:
            raise ValueError(f"cannot upload empty file: {path}")
        part_count = (size + part_size - 1) // part_size
        if part_count > MAX_FILE_PARTS:
            raise ValueError(
                f"{os.path.basename(path)} is {human_size(size)} "
                f"({part_count} parts; Telegram max {MAX_FILE_PARTS}) — split it first"
            )
        file_id = helpers.generate_random_long()
        name = os.path.basename(path)
        indexes = itertools.count()
        n_workers = max(1, workers if workers is not None else self.workers)

        def read_part(handle: Any, index: int) -> bytes:
            handle.seek(index * part_size)
            return handle.read(part_size)

        async def worker(handle: Any) -> None:
            while True:
                index = next(indexes)
                if index >= part_count:
                    return
                chunk = await asyncio.to_thread(read_part, handle, index)
                request = functions.upload.SaveBigFilePartRequest(
                    file_id, index, part_count, chunk
                )
                for attempt in range(5):
                    try:
                        await self.client(request)
                        break
                    except errors.FloodWaitError as fw:
                        wait_s = max(1, int(getattr(fw, "seconds", 5))) + 1
                        LOG.warning("upload part %d FloodWait %ds", index, wait_s)
                        await asyncio.sleep(wait_s)
                    except Exception:  # noqa: BLE001
                        if attempt == 4:
                            raise
                        await asyncio.sleep(min(1.0 * (2**attempt), 10.0))

        handles: list[Any] = []
        try:
            for _ in range(n_workers):
                handles.append(open(path, "rb"))
            await asyncio.gather(*(worker(handle) for handle in handles))
        finally:
            for handle in handles:
                try:
                    handle.close()
                except OSError:
                    pass

        return types.InputFileBig(file_id, part_count, name)

    async def upload_with_retry(self, path: str) -> Any:
        last: Optional[BaseException] = None
        size = file_size(path)
        if size > MAX_UPLOAD_BYTES:
            raise ValueError(
                f"{os.path.basename(path)} is {human_size(size)} — "
                f"Telegram max is {human_size(MAX_UPLOAD_BYTES)} per file"
            )
        big = size > 10 * 1024 * 1024
        for attempt in range(3):
            try:
                if big:
                    return await self.upload_big_parallel(path)
                return await self.client.upload_file(path, part_size_kb=512)
            except errors.FloodWaitError as fw:
                wait_s = max(1, int(getattr(fw, "seconds", 5))) + 1
                LOG.warning("upload %s FloodWait %ds", os.path.basename(path), wait_s)
                last = fw
                await asyncio.sleep(wait_s)
            except Exception as exc:  # noqa: BLE001
                last = exc
                if attempt < 2:
                    await asyncio.sleep(3 * (attempt + 1))
        raise RuntimeError(str(last))

    async def upload_thumbnail(self, thumb_path: str) -> Optional[Any]:
        if not thumb_path or not file_exists(thumb_path):
            return None
        try:
            return await self.client.upload_file(thumb_path)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("thumbnail upload failed (%s): %s", thumb_path, exc)
            return None

    @staticmethod
    def media_for(
        item: OutItem, uploaded: Any, uploaded_thumb: Optional[Any] = None
    ) -> Any:
        if item.photo:
            return types.InputMediaUploadedPhoto(uploaded)
        filename = os.path.basename(item.path)
        if item.doc:
            return types.InputMediaUploadedDocument(
                file=uploaded,
                mime_type="application/octet-stream",
                attributes=[types.DocumentAttributeFilename(filename)],
                force_file=True,
            )
        # Always provide positive integer duration & true display dimensions,
        # plus explicit thumb so Telegram never shows a blank video box.
        return types.InputMediaUploadedDocument(
            file=uploaded,
            thumb=uploaded_thumb,
            mime_type="video/mp4",
            attributes=[
                types.DocumentAttributeVideo(
                    duration=max(1, int(round(item.dur))) if item.dur > 0 else 0,
                    w=max(1, int(item.w)) if item.w > 0 else 720,
                    h=max(1, int(item.h)) if item.h > 0 else 1280,
                    supports_streaming=True,
                ),
                types.DocumentAttributeFilename(filename),
            ],
        )

    async def _send_file_with_retry(
        self, ip: Any, media: Any, captions: Any, parse_mode: Optional[str] = "html"
    ) -> None:
        last: Optional[BaseException] = None
        for attempt in range(3):
            try:
                await self.client.send_file(
                    ip, media, caption=captions, parse_mode=parse_mode
                )
                return
            except errors.FloodWaitError as fw:
                wait_s = max(1, int(getattr(fw, "seconds", 5))) + 1
                LOG.warning("send_file FloodWait %ds", wait_s)
                last = fw
                await asyncio.sleep(wait_s)
            except Exception as exc:  # noqa: BLE001
                last = exc
                if attempt < 2:
                    await asyncio.sleep(3 * (attempt + 1))
        raise RuntimeError(str(last))

    async def send_items(
        self, peer: Peer, items: list[OutItem], info: CapInfo
    ) -> None:
        ip = peer.input_peer()
        if ip is None:
            raise RuntimeError("no valid delivery chat")

        for start in range(0, len(items), ALBUM_MAX):
            chunk = items[start : start + ALBUM_MAX]
            # Put caption on the first video of each album chunk (never on a
            # standalone preview photo that spilled into a second album).
            first_vid_in_chunk = next(
                (idx for idx, it in enumerate(chunk) if not it.photo), -1
            )
            media: list[Any] = []
            captions: list[str] = []
            for idx, item in enumerate(chunk):
                uploaded = await self.upload_with_retry(item.path)
                uploaded_thumb = (
                    await self.upload_thumbnail(item.thumb)
                    if (not item.photo and not item.doc and item.thumb)
                    else None
                )
                if idx == first_vid_in_chunk:
                    p_no = item.part_index or 1
                    cap = caption_html(
                        info.user,
                        info.size,
                        info.dur,
                        p_no,
                        info.parts,
                        title=info.title,
                    )
                else:
                    cap = ""
                media.append(self.media_for(item, uploaded, uploaded_thumb))
                captions.append(cap)

            if len(media) == 1:
                await self._send_file_with_retry(
                    ip, media[0], captions[0], parse_mode="html"
                )
            else:
                await self._send_file_with_retry(
                    ip, media, captions, parse_mode="html"
                )

    async def send_single_video(
        self,
        peer: Peer,
        path: str,
        text_caption: str,
        parse_mode: Optional[str] = "html",
    ) -> None:
        """Upload and send a single video with guaranteed thumbnail and true dims."""
        ip = peer.input_peer()
        if ip is None:
            raise RuntimeError("no valid delivery chat")
        vinfo = await asyncio.to_thread(probe_video_info, path)
        thumb_path = await asyncio.to_thread(make_thumbnail, path)
        try:
            uploaded = await self.upload_with_retry(path)
            uploaded_thumb = await self.upload_thumbnail(thumb_path)
            item = OutItem(
                path=path,
                dur=vinfo.duration,
                w=vinfo.width,
                h=vinfo.height,
                thumb=thumb_path,
            )
            media = self.media_for(item, uploaded, uploaded_thumb)
            await self._send_file_with_retry(
                ip, media, text_caption, parse_mode=parse_mode
            )
        finally:
            if thumb_path:
                drop_local([thumb_path])

    async def _deliver_stream_split(
        self,
        peer: Peer,
        done: RecordDone,
        src: str,
        max_part_bytes: int,
        delete_after_send: bool,
    ) -> None:
        """Deliver an oversize file one part at a time when disk space is low."""
        if peer.input_peer() is None:
            raise RuntimeError("no valid delivery chat")
        is_flv = src.lower().endswith(".flv")
        if is_flv:
            plan = await asyncio.to_thread(plan_flv_split, src, max_part_bytes)
            file_parts = plan["parts"]
        else:
            plan = await asyncio.to_thread(plan_stream_split, src, max_part_bytes)
            file_parts = plan["segments"]
        total_parts = len(file_parts)
        total_size = plan["size"]
        total_dur = plan["duration"]
        codec = plan["codec"]
        base = os.path.splitext(os.path.basename(src))[0]
        directory = os.path.dirname(src) or "."
        LOG.info(
            "@%s: low disk — splitting %s into %d sequential part(s)",
            done.user,
            os.path.basename(src),
            total_parts,
        )
        for idx in range(1, total_parts + 1):
            out = os.path.join(directory, f"{base}.stream{idx:03d}.mp4")
            thumb = ""
            preview = ""
            try:
                if is_flv:
                    await asyncio.to_thread(
                        extract_flv_part,
                        src,
                        out,
                        file_parts[idx - 1],
                        codec,
                        max_part_bytes,
                    )
                else:
                    start, length, _planned = file_parts[idx - 1]
                    await asyncio.to_thread(
                        extract_stream_part,
                        src,
                        out,
                        start,
                        length,
                        codec,
                        max_part_bytes,
                    )
                vinfo = await asyncio.to_thread(probe_video_info, out)
                thumb = await asyncio.to_thread(make_thumbnail, out)
                items = [
                    OutItem(
                        path=out,
                        dur=vinfo.duration,
                        w=vinfo.width,
                        h=vinfo.height,
                        doc=False,
                        thumb=thumb,
                        part_index=idx,
                    )
                ]
                if idx == 1:
                    try:
                        preview = await asyncio.to_thread(make_collage, out)
                        if preview:
                            items.append(OutItem(path=preview, photo=True))
                    except Exception as exc:  # noqa: BLE001
                        LOG.warning("@%s: preview collage failed: %s", done.user, exc)
                        preview = ""
                info = CapInfo(
                    user=done.user,
                    size=total_size,
                    dur=total_dur,
                    parts=total_parts,
                    title=done.title,
                )
                await self.send_items(peer, items, info)
                LOG.info(
                    "@%s: sent low-disk part %d/%d",
                    done.user,
                    idx,
                    total_parts,
                )
            finally:
                drop_local([out, thumb, preview])
        if delete_after_send:
            drop_local([src])
        LOG.info(
            "@%s: low-disk delivery complete (%d part(s))", done.user, total_parts
        )

    async def deliver_recording(
        self,
        done: RecordDone,
        max_part_bytes: int,
        delete_after_send: bool,
        say: Callable[..., Any],
    ) -> None:
        """Full post-recording pipeline: split, thumbnail, collage, upload, cleanup."""
        peer = done.peer
        if peer.input_peer() is None:
            LOG.warning("@%s: no delivery chat stored; run /addwatch again", done.user)
            return

        u_esc = html_escape(done.user)
        existing_files = [
            f for f in done.files if file_exists(f) and file_size(f) > 0
        ]
        if not existing_files:
            LOG.info(
                "@%s: nothing recorded%s",
                done.user,
                f" ({done.error})" if done.error else "",
            )
            if done.error is not None and is_disk_full(-1, str(done.error)):
                await say(
                    peer,
                    f"<b>[WARN] @{u_esc}</b> Recording stopped because the disk is full",
                )
            drop_local(done.files)
            return

        if (
            done.error is not None
            and not done.stopped
            and is_disk_full(-1, str(done.error))
        ):
            await say(
                peer,
                f"<b>[WARN] @{u_esc}</b> Recording stopped because the disk is full — sending the captured partial video",
            )

        # Oversize files that cannot be duplicated (low disk) are delivered
        # part-by-part because Telegram rejects files over 4000 MRTP parts.
        handled: set[str] = set()
        for src in list(existing_files):
            if (
                is_recorded_media(src)
                and file_size(src) > max_part_bytes
                and not has_disk_space(os.path.dirname(src) or ".", file_size(src))
            ):
                try:
                    await self._deliver_stream_split(
                        peer, done, src, max_part_bytes, delete_after_send
                    )
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("@%s: delivery failed: %s", done.user, exc)
                    await say(
                        peer,
                        f"<b>[ERR]</b> Failed to upload video <b>@{u_esc}</b>\n"
                        f"<blockquote>{html_escape(str(exc))}</blockquote>",
                    )
                    return
                handled.add(src)
        existing_files = [f for f in existing_files if f not in handled]
        if not existing_files:
            return

        # Split any oversize files into Telegram-sized parts.
        all_parts: list[str] = []
        created_parts: list[str] = []
        for src in existing_files:
            target_src = src
            if (
                is_recorded_media(src)
                and not is_video_file(src)
                and file_size(src) <= max_part_bytes
            ):
                try:
                    remuxed = await asyncio.to_thread(finalize_stream, src)
                except Exception as exc:  # noqa: BLE001
                    LOG.warning(
                        "@%s: finalize_stream failed for %s: %s",
                        done.user,
                        os.path.basename(src),
                        exc,
                    )
                    remuxed = src
                if remuxed != src and file_exists(remuxed):
                    created_parts.append(remuxed)
                    target_src = remuxed
            if is_recorded_media(target_src) and file_size(target_src) > max_part_bytes:
                try:
                    parts = await asyncio.to_thread(
                        split_video, target_src, max_part_bytes
                    )
                except Exception as exc:  # noqa: BLE001
                    LOG.warning(
                        "@%s: split failed for %s; trying sequential delivery: %s",
                        done.user,
                        os.path.basename(target_src),
                        exc,
                    )
                    drop_local([p for p in created_parts if p != target_src])
                    try:
                        await self._deliver_stream_split(
                            peer, done, target_src, max_part_bytes, delete_after_send
                        )
                        if target_src != src and delete_after_send:
                            drop_local([src])
                        elif target_src != src:
                            drop_local([target_src])
                    except Exception as exc2:  # noqa: BLE001
                        LOG.warning("@%s: delivery failed: %s", done.user, exc2)
                        await say(
                            peer,
                            f"<b>[ERR]</b> Failed to upload video <b>@{u_esc}</b>\n"
                            f"<blockquote>{html_escape(str(exc2))}</blockquote>",
                        )
                    return
            else:
                parts = [target_src]
            for p in parts:
                all_parts.append(p)
                if p not in existing_files and p not in created_parts:
                    created_parts.append(p)

        total_size = sum(file_size(p) for p in all_parts)
        items: list[OutItem] = []
        thumbs: list[str] = []
        total_dur = 0.0

        for idx, part in enumerate(all_parts, start=1):
            video = is_video_file(part)
            if video:
                vinfo = await asyncio.to_thread(probe_video_info, part)
                thumb = await asyncio.to_thread(make_thumbnail, part)
                if thumb:
                    thumbs.append(thumb)
                total_dur += vinfo.duration
                items.append(
                    OutItem(
                        path=part,
                        dur=vinfo.duration,
                        w=vinfo.width,
                        h=vinfo.height,
                        doc=False,
                        thumb=thumb,
                        part_index=idx,
                    )
                )
            else:
                items.append(
                    OutItem(path=part, doc=True, part_index=idx)
                )

        if total_dur <= 0:
            total_dur = done.dur

        preview = ""
        first_video_path = next((p for p in all_parts if is_video_file(p)), "")
        if first_video_path:
            try:
                preview = await asyncio.to_thread(make_collage, first_video_path)
                items.append(OutItem(path=preview, photo=True))
            except Exception as exc:  # noqa: BLE001
                LOG.warning("@%s: preview collage failed: %s", done.user, exc)
                preview = ""

        cap_info = CapInfo(
            user=done.user,
            size=total_size,
            dur=total_dur,
            parts=len(all_parts),
            title=done.title,
        )
        try:
            await self.send_items(peer, items, cap_info)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("@%s: delivery failed: %s", done.user, exc)
            await say(
                peer,
                f"<b>[ERR]</b> Failed to upload video <b>@{u_esc}</b>\n"
                f"<blockquote>{html_escape(str(exc))}</blockquote>",
            )
            drop_local([*thumbs, preview, *created_parts])
            return

        # Always remove thumbnails, preview, and intermediates; remove originals
        # if delete_after_send.
        drop_local([*thumbs, preview, *created_parts])
        if delete_after_send:
            drop_local([*done.files, *all_parts])
