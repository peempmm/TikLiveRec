"""Tests for security, util, Watchlist, TelegramUploader (thumbnails & FloodWait), and App."""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from telethon import errors, types

from core.bot import App, parse_args
from core.config import MAX_UPLOAD_BYTES
from core.models import CapInfo, OutItem, Peer, RecordDone, Watchlist
from core.recorder import Recorder
from core.tiktok import TikTokClient
from core.uploader import TelegramUploader
from core.util import allow_set, caption, fmt_dur, human_size, norm_user, parse_command


class SecurityAndUtilTests(unittest.TestCase):
    def test_norm_user_blocks_traversal_and_lowercases(self) -> None:
        self.assertEqual(norm_user("@Alice_1.x"), "alice_1.x")
        self.assertEqual(norm_user("good_user-1.x"), "good_user-1.x")
        self.assertEqual(norm_user("watched_user_03"), "watched_user_03")
        self.assertEqual(norm_user("watched_user_01"), "watched_user_01")

        # Must reject path traversal, leading dots/hyphens, spaces, short/long names!
        for bad in (
            "..",
            "@..",
            "...",
            "a..b",
            "@../etc",
            ".hidden",
            "-flag",
            "a b",
            "x",
            "@" + "a" * 41,
        ):
            self.assertIsNone(norm_user(bad), f"should reject {bad!r}")

    def test_parse_command_and_allow_set(self) -> None:
        self.assertEqual(parse_command("/rec @user"), ("/rec", "@user"))
        self.assertEqual(parse_command("/Snap@MyBot @user 60"), ("/snap", "@user 60"))
        self.assertEqual(allow_set("123, 456, bad"), {123, 456})
        self.assertEqual(allow_set([111, "222"]), {111, 222})

    def test_formatting(self) -> None:
        self.assertEqual(fmt_dur(3600 + 120 + 5), "1h 02m 05s")
        self.assertEqual(human_size(1 << 30), "1.00 GB")
        cap = caption("alice", 1 << 30, 65, 2, 3)
        self.assertIn("#alice", cap)
        self.assertIn("Part 2/3", cap)
        self.assertNotIn("Part", caption("alice", 100, 10, 1, 1))

    def test_parse_args_handles_non_numeric_api_id(self) -> None:
        settings = parse_args({"api_id": "not-a-number", "allow": [42]}, argv=[])
        self.assertEqual(settings.api_id, 0)
        self.assertEqual(settings.allow, {42})


class WatchlistTests(unittest.TestCase):
    def test_case_insensitive_persist_and_legacy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "wl.json")
            alice = Peer("user", 111, 9001)
            w = Watchlist(path)
            w.add("@Alice_O", alice)
            self.assertTrue(w.has("ALICE_O"))
            self.assertTrue(w.has("@alice_o"))
            self.assertEqual(w.peer("Alice_o"), alice)
            # Traversal attempt is ignored
            self.assertIsNone(w.add("..", alice))

            w2 = Watchlist(path)
            self.assertEqual(w2.list(), ["alice_o"])
            self.assertTrue(w2.remove("@ALICE_O"))
            self.assertEqual(Watchlist(path).list(), [])

            # Legacy list & v1 dict still load safely
            Path(path).write_text('["OldUser"]', encoding="utf-8")
            w3 = Watchlist(path)
            self.assertEqual(w3.list(), ["olduser"])
            self.assertIsNone(w3.peer("olduser").input_peer())


class UploaderAndAuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_big_upload_parallel_and_floodwait_retry(self) -> None:
        class FakeClient:
            def __init__(self) -> None:
                self.parts: dict[int, int] = {}
                self.flooded_once = False

            async def __call__(self, request):
                if request.file_part == 0 and not self.flooded_once:
                    self.flooded_once = True
                    exc = errors.FloodWaitError(request=None, capture=0)
                    exc.seconds = 0
                    raise exc
                self.parts[request.file_part] = len(request.bytes)
                return True

            async def upload_file(self, *_args, **_kwargs):
                raise AssertionError("big files must use parallel upload")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "big.bin"
            size = 11 * 1024 * 1024 + 123
            path.write_bytes(b"x" * size)
            fake = FakeClient()
            uploader = TelegramUploader(fake, workers=2)
            uploaded = await uploader.upload_with_retry(str(path))
            self.assertIsInstance(uploaded, types.InputFileBig)
            self.assertEqual(uploaded.parts, math.ceil(size / (512 * 1024)))
            self.assertEqual(sorted(fake.parts), list(range(uploaded.parts)))
            self.assertEqual(sum(fake.parts.values()), size)
            self.assertTrue(fake.flooded_once)

    async def test_oversize_file_rejected_before_upload(self) -> None:
        class FakeClient:
            async def upload_file(self, *_args, **_kwargs):
                raise AssertionError("oversize file must not reach Telegram")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "too_big.bin"
            with open(path, "wb") as handle:
                handle.truncate(MAX_UPLOAD_BYTES + 1)
            uploader = TelegramUploader(FakeClient())
            with self.assertRaisesRegex(ValueError, "Telegram max"):
                await uploader.upload_with_retry(str(path))

    @unittest.skipIf(shutil.which("ffmpeg") is None, "ffmpeg required")
    async def test_low_disk_stream_delivery_sends_one_part_at_a_time(self) -> None:
        class CaptureUploader(TelegramUploader):
            def __init__(self) -> None:
                super().__init__(None)
                self.sent: list[tuple[list[OutItem], CapInfo]] = []

            async def send_items(self, _peer, items, info) -> None:
                self.sent.append((list(items), info))

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "long.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=15",
                    "-f", "lavfi", "-i", "sine=frequency=440",
                    "-t", "6", "-c:v", "libx264", "-g", "15",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k",
                    "-f", "mp4", str(src),
                ],
                check=True,
                capture_output=True,
            )
            limit = int(os.path.getsize(src) * 0.9)
            peer = Peer("user", 1, 99)
            done = RecordDone(
                user="alice",
                peer=peer,
                files=[str(src)],
                dur=6.0,
                error=None,
                stopped=True,
            )
            uploader = CaptureUploader()
            await uploader._deliver_stream_split(
                peer, done, str(src), limit, True
            )
            self.assertGreaterEqual(len(uploader.sent), 2)
            parts = [items[0].part_index for items, _ in uploader.sent]
            self.assertEqual(parts, list(range(1, len(uploader.sent) + 1)))
            for _items, info in uploader.sent:
                self.assertEqual(info.parts, len(uploader.sent))
            self.assertFalse(src.exists())
            self.assertEqual(list(Path(tmp).glob("long.stream*.mp4")), [])

    async def test_send_items_attaches_uploaded_thumbnail(self) -> None:
        sent_payloads: list[tuple[object, object]] = []

        class FakeClient:
            async def upload_file(self, path, **_kwargs):
                return types.InputFile(id=1, parts=1, name=Path(path).name, md5_checksum="")

            async def send_file(self, _ip, media, caption=None, **_kwargs):
                sent_payloads.append((media, caption))

        with tempfile.TemporaryDirectory() as tmp:
            vid = Path(tmp) / "v.mp4"
            thumb = Path(tmp) / "v.thumb.jpg"
            vid.write_bytes(b"0" * 100)
            thumb.write_bytes(b"\xff\xd8\xff\xd9")

            uploader = TelegramUploader(FakeClient())
            item = OutItem(path=str(vid), dur=42.4, w=720, h=1280, thumb=str(thumb), part_index=1)
            await uploader.send_items(
                Peer("user", 1, 99),
                [item],
                CapInfo(user="alice", size=100, dur=42.4, parts=1),
            )
            self.assertEqual(len(sent_payloads), 1)
            media, cap = sent_payloads[0]
            self.assertIsInstance(media, types.InputMediaUploadedDocument)
            # Crucially: thumb MUST be populated on InputMediaUploadedDocument!
            self.assertIsNotNone(media.thumb)
            self.assertEqual(media.thumb.name, "v.thumb.jpg")
            vid_attr = media.attributes[0]
            self.assertEqual((vid_attr.w, vid_attr.h, vid_attr.duration), (720, 1280, 42))
            self.assertIn("#alice", cap)

    def test_app_fail_closed_auth_and_per_sender_pending(self) -> None:
        app = App(
            client=None,
            tiktok=TikTokClient(),
            recorder=Recorder("/tmp"),
            watchlist=Watchlist(),
            allow=set(),
            allow_all=False,
        )
        # Fail-closed when allow is empty!
        self.assertFalse(app.allowed(12345))

        app_locked = App(
            client=None,
            tiktok=TikTokClient(),
            recorder=Recorder("/tmp"),
            watchlist=Watchlist(),
            allow={100},
        )
        self.assertTrue(app_locked.allowed(100))
        self.assertFalse(app_locked.allowed(200))

        # Pending commands are isolated per sender_id in the same group chat!
        group = Peer("chat", 555, 0)
        app_locked.set_pending(group, 100, "rec")
        self.assertIsNone(app_locked.take_pending(group, 200))
        self.assertEqual(app_locked.take_pending(group, 100), "rec")


if __name__ == "__main__":
    unittest.main(verbosity=2)
