"""Real ffmpeg/ffprobe tests for core.media: thumbnails, true dims, res-change handling, split, collage."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from core.config import THUMB_MAX_BYTES, THUMB_MAX_DIM
from core.media import (
    detect_resolution_segments,
    drop_local,
    extract_flv_part,
    extract_stream_part,
    finalize_recording,
    is_disk_full,
    make_collage,
    make_thumbnail,
    plan_flv_split,
    plan_stream_split,
    probe_dims,
    probe_duration,
    probe_video_info,
    scan_flv_index,
    split_video,
)


def _gen_clip(
    dst: str,
    size: str = "320x480",
    duration: int = 6,
    fmt: str = "mp4",
    extra_vf: str = "",
    ts_offset: float = 0.0,
) -> None:
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=15",
        "-f", "lavfi", "-i", "sine=frequency=440",
        "-t", str(duration),
    ]
    if extra_vf:
        cmd += ["-vf", extra_vf]
    cmd += [
        "-c:v", "libx264", "-g", "15", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "64k",
    ]
    if ts_offset > 0:
        cmd += ["-output_ts_offset", f"{ts_offset:.3f}"]
    cmd += ["-f", fmt, dst]
    subprocess.run(cmd, check=True, capture_output=True)


@unittest.skipIf(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    "ffmpeg/ffprobe required",
)
class MediaIntegrationTests(unittest.TestCase):
    def test_true_display_dims_with_rotation_and_sar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Rotated 90 degrees via displaymatrix: coded 480x320 -> display MUST be 320x480!
            raw_path = str(Path(tmp) / "raw.mp4")
            rot_path = str(Path(tmp) / "rotated.mp4")
            _gen_clip(raw_path, size="480x320", duration=2)
            subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-display_rotation", "90", "-i", raw_path, "-c", "copy", rot_path,
                ],
                check=True,
                capture_output=True,
            )
            vinfo = probe_video_info(rot_path)
            self.assertEqual((vinfo.width, vinfo.height), (320, 480))

            # 2. Non-square SAR 2:1 on coded 320x480 -> display MUST be 640x480!
            sar_path = str(Path(tmp) / "sar.mp4")
            _gen_clip(sar_path, size="320x480", duration=2, extra_vf="setsar=2/1")
            vinfo2 = probe_video_info(sar_path)
            self.assertEqual((vinfo2.width, vinfo2.height), (640, 480))

    def test_thumbnail_generation_meets_telegram_spec(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vid = str(Path(tmp) / "clip.mp4")
            _gen_clip(vid, size="720x1280", duration=5)
            thumb = make_thumbnail(vid)
            self.assertTrue(thumb and os.path.isfile(thumb))
            self.assertLessEqual(os.path.getsize(thumb), THUMB_MAX_BYTES)
            tw, th = probe_dims(thumb)
            self.assertGreater(tw, 0)
            self.assertGreater(th, 0)
            self.assertLessEqual(max(tw, th), THUMB_MAX_DIM)
            # Preserves 9:16 portrait aspect ratio (height > width).
            self.assertGreater(th, tw)

    def test_midstream_resolution_change_detection_split_and_reencode(self) -> None:
        """Simulate a TikTok live switching from solo portrait (360x640) to PK landscape (640x360)."""
        with tempfile.TemporaryDirectory() as tmp:
            # A. Continuous live stream (monotonic PTS): auto mode splits losslessly into 2 MP4s!
            seg1 = str(Path(tmp) / "solo.ts")
            seg2 = str(Path(tmp) / "pk.ts")
            combined = str(Path(tmp) / "live_switch.ts")
            _gen_clip(seg1, size="360x640", duration=6, fmt="mpegts")
            _gen_clip(seg2, size="640x360", duration=6, fmt="mpegts", ts_offset=6.0)
            with open(combined, "wb") as out_f:
                out_f.write(Path(seg1).read_bytes())
                out_f.write(Path(seg2).read_bytes())

            segs = detect_resolution_segments(combined)
            self.assertEqual(len(segs), 2)
            self.assertEqual((segs[0].width, segs[0].height), (360, 640))
            self.assertEqual((segs[1].width, segs[1].height), (640, 360))

            out_files = finalize_recording(combined, res_change_mode="auto")
            self.assertEqual(len(out_files), 2)
            dims = [probe_dims(f) for f in out_files]
            self.assertEqual(dims, [(360, 640), (640, 360)])
            for f in out_files:
                self.assertGreater(probe_duration(f), 3.0)

            # B. Explicit "reencode": single MP4 with uniform canvas & no stretching!
            combined2 = str(Path(tmp) / "live_switch_re.ts")
            shutil.copyfile(combined, combined2)
            out_re = finalize_recording(combined2, res_change_mode="reencode")
            self.assertEqual(len(out_re), 1)
            rw, rh = probe_dims(out_re[0])
            self.assertIn((rw, rh), [(360, 640), (640, 360)])
            self.assertGreater(probe_duration(out_re[0]), 9.0)

            # C. PTS-reset live switch (e.g. reconnect): detects both segments & falls back safely to reencode!
            seg2_reset = str(Path(tmp) / "pk_reset.ts")
            combined_reset = str(Path(tmp) / "live_reset.ts")
            _gen_clip(seg2_reset, size="640x360", duration=6, fmt="mpegts", ts_offset=0.0)
            with open(combined_reset, "wb") as out_f:
                out_f.write(Path(seg1).read_bytes())
                out_f.write(Path(seg2_reset).read_bytes())
            segs_reset = detect_resolution_segments(combined_reset)
            self.assertEqual(len(segs_reset), 2)
            out_reset = finalize_recording(combined_reset, res_change_mode="auto")
            self.assertEqual(len(out_reset), 1)
            self.assertGreater(probe_duration(out_reset[0]), 9.0)

    def test_split_and_collage_real(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = str(Path(tmp) / "sample.mp4")
            _gen_clip(src, size="320x240", duration=12)
            limit = os.path.getsize(src) // 3 + 1
            parts = split_video(src, limit)
            self.assertGreater(len(parts), 1)
            for part in parts:
                self.assertLessEqual(os.path.getsize(part), limit)
                self.assertGreater(probe_duration(part), 0)
            preview = make_collage(src)
            self.assertTrue(os.path.isfile(preview))
            pw, ph = probe_dims(preview)
            self.assertGreater(pw, 0)
            self.assertLessEqual(pw, 1080)
            self.assertLessEqual(ph, 1920)

    def test_sequential_stream_split_one_part_at_a_time(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = str(Path(tmp) / "sample.mp4")
            _gen_clip(src, size="320x240", duration=8)
            limit = os.path.getsize(src) // 3
            plan = plan_stream_split(src, limit)
            segments = plan["segments"]
            self.assertGreaterEqual(len(segments), 2)
            total_dur = 0.0
            for start, length, out in segments:
                extract_stream_part(
                    src, out, start, length, plan["codec"], limit
                )
                self.assertLessEqual(os.path.getsize(out), limit)
                total_dur += probe_duration(out)
                os.remove(out)
            self.assertGreater(total_dur, 5.0)

    def test_flv_split_handles_timestamp_gap_and_keyframes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            a = str(Path(tmp) / "a.flv")
            b = str(Path(tmp) / "b.flv")
            combined = str(Path(tmp) / "combined.flv")
            _gen_clip(a, size="160x120", duration=4, fmt="flv")
            _gen_clip(b, size="160x120", duration=4, fmt="flv")
            first = Path(a).read_bytes()
            second = Path(b).read_bytes()
            out = bytearray(first)
            off = 13
            while off + 11 <= len(second):
                hdr = second[off : off + 11]
                typ = hdr[0] & 0x1F
                dsz = int.from_bytes(hdr[1:4], "big")
                ts = int.from_bytes(hdr[4:7], "big") | (hdr[7] << 24)
                total = 11 + dsz + 4
                if off + total > len(second):
                    break
                if typ != 18:
                    shifted = ts + 30000
                    hh = bytearray(hdr)
                    hh[4] = (shifted >> 16) & 0xFF
                    hh[5] = (shifted >> 8) & 0xFF
                    hh[6] = shifted & 0xFF
                    hh[7] = (shifted >> 24) & 0xFF
                    out += hh + second[off + 11 : off + total]
                off += total
            Path(combined).write_bytes(out)

            idx = scan_flv_index(combined)
            self.assertEqual(len(idx["breaks"]), 1)
            self.assertAlmostEqual(idx["duration_ms"] / 1000.0, 8.0, delta=1.0)
            limit = int(os.path.getsize(combined) * 0.55)
            plan = plan_flv_split(combined, limit)
            self.assertGreaterEqual(len(plan["parts"]), 3)
            total_dur = 0.0
            for i, part in enumerate(plan["parts"]):
                out_path = str(Path(tmp) / f"part{i}.mp4")
                extract_flv_part(combined, out_path, part, plan["codec"], limit)
                self.assertLessEqual(os.path.getsize(out_path), limit)
                info = probe_video_info(out_path)
                self.assertLess(info.duration, 15)
                total_dur += info.duration
            self.assertAlmostEqual(total_dur, 8.0, delta=1.5)
            self.assertEqual(list(Path(tmp).glob("*.finishing")), [])

    def test_disk_full_and_drop_local(self) -> None:
        self.assertTrue(is_disk_full(228))
        self.assertTrue(is_disk_full(1, "No space left on device"))
        self.assertFalse(is_disk_full(8, "Server returned 404 Not Found"))
        with tempfile.TemporaryDirectory() as tmp:
            p = str(Path(tmp) / "a.mp4")
            Path(p).write_text("x", encoding="utf-8")
            drop_local([p, p])
            self.assertFalse(os.path.exists(p))


if __name__ == "__main__":
    unittest.main(verbosity=2)
