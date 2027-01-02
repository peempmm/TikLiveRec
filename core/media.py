"""Media probing, remuxing, resolution-change handling, splitting, thumbnails, and collages."""

from __future__ import annotations

import glob
import json
import math
import os
import shutil
import subprocess
from typing import Iterable, Optional

from .config import (
    COLLAGE_CELL_SCALE,
    MIN_FREE_BYTES,
    PREVIEW_FRAME_SCALE,
    THUMB_MAX_BYTES,
    THUMB_MAX_DIM,
)
from .log import LOG
from .models import ResSegment, VideoInfo
from .util import file_exists, file_size, human_size

# Maximum clean resolution-change segments to lossless-split in "auto" mode
# before falling back to letterboxed/pillarboxed re-encode.
MAX_AUTO_RES_SEGMENTS = 6
MIN_RES_SEGMENT_SEC = 4.0


def is_disk_full(rc: int, detail: str = "") -> bool:
    """Detect ENOSPC from ffmpeg exit code (256 - 28 = 228) or stderr text."""
    return (
        rc == 228
        or "No space left on device" in detail
        or "disk full" in detail.lower()
    )


def is_expired_stream(text: str) -> bool:
    return "404" in text or "Not Found" in text


def ext_of(path: str) -> str:
    return os.path.splitext(path)[1].lower()


def media_output(raw: str) -> str:
    ext = ext_of(raw)
    return (raw[: -len(ext)] + ".mp4") if ext else (raw + ".mp4")


def is_video_file(path: str) -> bool:
    return ext_of(path) in (".mp4", ".mov", ".m4v")


def is_recorded_media(path: str) -> bool:
    """Playable video containers plus raw recorder streams (.ts/.flv)."""
    return ext_of(path) in (".mp4", ".mov", ".m4v", ".ts", ".flv")


def has_disk_space(directory: str, needed_bytes: int) -> bool:
    try:
        free = shutil.disk_usage(directory or ".").free
        return free >= needed_bytes + MIN_FREE_BYTES
    except OSError:
        return False


def drop_local(paths: Iterable[str]) -> None:
    for path in set(paths):
        if path and file_exists(path):
            try:
                os.remove(path)
            except OSError as exc:
                LOG.warning("remove local file %s: %s", path, exc)


def ffprobe_run(args: list[str], timeout: int = 30) -> str:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RuntimeError("ffprobe not found in PATH")
    result = subprocess.run(
        [ffprobe, *args], capture_output=True, text=True, timeout=timeout, check=True
    )
    return result.stdout.strip()


def ffmpeg_run(args: list[str], timeout: int = 120) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found in PATH")
    subprocess.run(
        [ffmpeg, *args], capture_output=True, timeout=timeout, check=True
    )


# ---------------------------------------------------------------------------
# Probing: true display dimensions (SAR + rotation aware) & codec
# ---------------------------------------------------------------------------


def _parse_ratio(raw: str) -> tuple[int, int]:
    if not raw or ":" not in raw:
        return 1, 1
    try:
        num, den = raw.split(":", 1)
        n, d = int(num), int(den)
        if n > 0 and d > 0:
            return n, d
    except ValueError:
        pass
    return 1, 1


def probe_video_info(path: str) -> VideoInfo:
    """Probe duration, codec, rotation, SAR, and true display (width, height)."""
    info = VideoInfo()
    try:
        out = ffprobe_run(
            [
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "format=duration:stream=width,height,codec_name,sample_aspect_ratio,duration:stream_tags=rotate:stream_side_data=rotation",
                "-of",
                "json",
                path,
            ]
        )
        doc = json.loads(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        return info

    fmt = doc.get("format") or {}
    streams = doc.get("streams") or []
    stream = streams[0] if streams and isinstance(streams[0], dict) else {}

    # Duration: prefer format duration, fallback to stream duration.
    for raw_dur in (fmt.get("duration"), stream.get("duration")):
        try:
            d = float(raw_dur)
            if d > 0 and math.isfinite(d):
                info.duration = d
                break
        except (TypeError, ValueError):
            continue

    info.codec = str(stream.get("codec_name") or "").lower()
    coded_w = int(stream.get("width") or 0)
    coded_h = int(stream.get("height") or 0)
    info.coded_width = coded_w
    info.coded_height = coded_h

    # Apply non-square Sample Aspect Ratio (SAR) so Telegram never stretches.
    sar_n, sar_d = _parse_ratio(str(stream.get("sample_aspect_ratio") or "1:1"))
    disp_w = int(round(coded_w * sar_n / sar_d)) if coded_w > 0 else 0
    disp_h = coded_h

    # Check rotation in side_data_list or tags.rotate.
    rotation = 0
    for sd in stream.get("side_data_list") or []:
        if isinstance(sd, dict) and sd.get("rotation") is not None:
            try:
                rotation = int(round(float(sd["rotation"])))
                break
            except (TypeError, ValueError):
                pass
    if rotation == 0:
        tags = stream.get("tags") or {}
        if isinstance(tags, dict) and tags.get("rotate") is not None:
            try:
                rotation = int(round(float(tags["rotate"])))
            except (TypeError, ValueError):
                pass

    info.rotation = rotation
    if abs(rotation) % 180 == 90:
        disp_w, disp_h = disp_h, disp_w

    info.width = disp_w
    info.height = disp_h
    return info


def probe_duration(path: str) -> float:
    info = probe_video_info(path)
    if info.duration > 0:
        return info.duration
    out = ffprobe_run(
        [
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "csv=p=0",
            path,
        ]
    )
    return float(out)


def probe_video_codec(path: str) -> str:
    return probe_video_info(path).codec


def probe_dims(path: str) -> tuple[int, int]:
    info = probe_video_info(path)
    return info.width, info.height


# ---------------------------------------------------------------------------
# Mid-stream resolution / aspect-ratio change detection & handling
# ---------------------------------------------------------------------------


def _scan_resolution_segments(
    path: str, timeout: int = 120
) -> tuple[list[ResSegment], bool]:
    """Internal scan returning (segments, has_pts_reset)."""
    try:
        out = ffprobe_run(
            [
                "-v",
                "error",
                "-skip_frame",
                "nokey",
                "-select_streams",
                "v:0",
                "-show_entries",
                "frame=best_effort_timestamp_time,width,height",
                "-of",
                "compact=p=0",
                path,
            ],
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        LOG.debug("resolution scan skipped for %s: %s", path, exc)
        return [], False

    raw_frames: list[tuple[Optional[float], int, int]] = []
    for line in out.splitlines():
        fields: dict[str, str] = {}
        for token in line.split("|"):
            if "=" in token:
                k, _, v = token.partition("=")
                fields[k.strip()] = v.strip()
        try:
            w = int(fields.get("width") or 0)
            h = int(fields.get("height") or 0)
        except ValueError:
            continue
        if w <= 0 or h <= 0:
            continue
        ts_raw = fields.get("best_effort_timestamp_time", "")
        ts: Optional[float]
        try:
            ts = float(ts_raw) if ts_raw and ts_raw != "N/A" else None
        except ValueError:
            ts = None
        raw_frames.append((ts, w, h))

    if not raw_frames:
        return [], False

    # Build monotonic elapsed timeline while detecting PTS resets/discontinuities.
    norm_kf: list[tuple[float, int, int]] = []
    has_pts_reset = False
    prev_raw_ts: Optional[float] = None
    elapsed = 0.0
    typical_step = 2.0

    for raw_ts, w, h in raw_frames:
        if not norm_kf:
            elapsed = 0.0
            prev_raw_ts = raw_ts
        else:
            if raw_ts is not None and prev_raw_ts is not None:
                delta = raw_ts - prev_raw_ts
                if delta < -0.5:
                    # PTS jumped backwards (encoder restart / reconnect / concat).
                    has_pts_reset = True
                    elapsed += typical_step
                elif delta > 60.0:
                    # Huge forward PTS jump.
                    has_pts_reset = True
                    elapsed += typical_step
                else:
                    step = max(0.0, delta)
                    if 0.1 <= step <= 10.0:
                        typical_step = step
                    elapsed += step
                prev_raw_ts = raw_ts
            else:
                elapsed += typical_step
                if raw_ts is not None:
                    prev_raw_ts = raw_ts
        norm_kf.append((elapsed, w, h))

    vinfo = probe_video_info(path)
    end_ts = max(vinfo.duration, norm_kf[-1][0] + typical_step)

    # Group contiguous keyframes by (w, h).
    raw_segs: list[ResSegment] = []
    cur_start, cur_w, cur_h = norm_kf[0]
    for ts, w, h in norm_kf[1:]:
        if (w, h) != (cur_w, cur_h):
            raw_segs.append(ResSegment(cur_start, ts, cur_w, cur_h))
            cur_start, cur_w, cur_h = ts, w, h
    raw_segs.append(ResSegment(cur_start, max(end_ts, cur_start), cur_w, cur_h))

    if len(raw_segs) <= 1:
        return raw_segs, has_pts_reset

    # Filter out micro-glitches (< MIN_RES_SEGMENT_SEC) by absorbing into neighbor.
    cleaned: list[ResSegment] = []
    for seg in raw_segs:
        if seg.duration < MIN_RES_SEGMENT_SEC and cleaned and len(raw_segs) > 2:
            prev = cleaned[-1]
            cleaned[-1] = ResSegment(prev.start, seg.end, prev.width, prev.height)
        elif cleaned and (cleaned[-1].width, cleaned[-1].height) == (
            seg.width,
            seg.height,
        ):
            prev = cleaned[-1]
            cleaned[-1] = ResSegment(prev.start, seg.end, prev.width, prev.height)
        else:
            cleaned.append(seg)

    if len(cleaned) > 1 and cleaned[0].duration < MIN_RES_SEGMENT_SEC:
        second = cleaned[1]
        cleaned[1] = ResSegment(0.0, second.end, second.width, second.height)
        cleaned.pop(0)

    return cleaned, has_pts_reset


def detect_resolution_segments(
    path: str, timeout: int = 120
) -> list[ResSegment]:
    """Scan keyframes to detect mid-stream resolution changes (e.g. PK battles).

    Returns a list of contiguous ResSegment(start, end, width, height) covering
    the stream. If the video has uniform resolution throughout, returns a list
    of length 1 (or empty if probing failed).
    """
    segments, _ = _scan_resolution_segments(path, timeout=timeout)
    return segments


def _has_multiple_resolutions(segments: list[ResSegment]) -> bool:
    dims = {(s.width, s.height) for s in segments}
    return len(dims) > 1


def _even(n: int) -> int:
    return max(2, n - (n % 2))


def _remux_single(src: str, out: str, codec: str = "") -> bool:
    """Lossless copy remux with faststart and HEVC hvc1 tag."""
    if not codec:
        codec = probe_video_codec(src)
    base_args = [
        "-y",
        "-loglevel",
        "error",
        "-i",
        src,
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
    ]
    if codec == "hevc":
        base_args += ["-tag:v", "hvc1"]
    tmp = out + ".finishing"
    ok = False
    for extra in ([], ["-fflags", "+genpts", "-err_detect", "ignore_err"]):
        try:
            ffmpeg_run([*extra, *base_args, "-f", "mp4", tmp], timeout=300)
            if file_exists(tmp) and file_size(tmp) > 0:
                ok = True
                break
        except (OSError, subprocess.SubprocessError):
            drop_local([tmp])
    if not ok:
        drop_local([tmp])
        return False
    try:
        os.replace(tmp, out)
        return True
    except OSError as exc:
        LOG.warning("finalize os.replace failed (%s -> %s): %s", tmp, out, exc)
        drop_local([tmp])
        return False


def _reencode_uniform_canvas(
    src: str, out: str, target_w: int, target_h: int
) -> bool:
    """Re-encode a variable-resolution stream onto a uniform letterboxed canvas.

    Preserves true aspect ratio for every frame (no stretching/squishing)
    by scaling with force_original_aspect_ratio=decrease and padding.
    """
    tw, th = _even(target_w), _even(target_h)
    vf = (
        f"scale={tw}:{th}:force_original_aspect_ratio=decrease,"
        f"pad={tw}:{th}:(ow-iw)/2:(oh-ih)/2:black,"
        "setsar=1"
    )
    tmp = out + ".reencoding"
    try:
        ffmpeg_run(
            [
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-fflags",
                "+genpts",
                "-i",
                src,
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-vf",
                vf,
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "23",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-movflags",
                "+faststart",
                "-threads",
                "2",
                "-f",
                "mp4",
                tmp,
            ],
            timeout=1800,
        )
        if file_exists(tmp) and file_size(tmp) > 0:
            os.replace(tmp, out)
            return True
    except (OSError, subprocess.SubprocessError) as exc:
        LOG.warning("uniform canvas re-encode failed for %s: %s", src, exc)
    drop_local([tmp])
    return False


def _split_by_resolution_segments(
    src: str, segments: list[ResSegment], codec: str
) -> list[str]:
    """Cut src at resolution-change timestamps so every .mp4 has exact native dims.

    Uses lossless stream copy when the cut lands cleanly on the new resolution's
    keyframe; falls back to per-segment uniform canvas re-encode only if a cut
    still inherits the previous resolution's header.
    """
    directory = os.path.dirname(src) or "."
    base = os.path.splitext(os.path.basename(src))[0]
    produced: list[str] = []

    try:
        for idx, seg in enumerate(segments, start=1):
            out = os.path.join(directory, f"{base}.seg{idx:02d}.mp4")
            tmp = out + ".finishing"
            # Add tiny epsilon (+0.05s) on subsequent cuts so input -ss lands
            # on the new resolution's first keyframe rather than the previous one.
            ss = max(0.0, seg.start + (0.05 if idx > 1 else 0.0))
            cmd = [
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                f"{ss:.3f}",
            ]
            if idx < len(segments):
                cmd += ["-to", f"{seg.end:.3f}"]
            cmd += [
                "-i",
                src,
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
            ]
            if codec == "hevc":
                cmd += ["-tag:v", "hvc1"]
            cmd += ["-f", "mp4", tmp]
            ffmpeg_run(cmd, timeout=300)
            if not file_exists(tmp) or file_size(tmp) == 0:
                drop_local([tmp])
                continue
            os.replace(tmp, out)

            # Verify the output MP4 header matches the segment's real resolution.
            vinfo = probe_video_info(out)
            if (
                vinfo.coded_width > 0
                and (vinfo.coded_width, vinfo.coded_height)
                != (seg.width, seg.height)
            ):
                LOG.info(
                    "segment %d header %dx%d != expected %dx%d; normalizing canvas",
                    idx,
                    vinfo.coded_width,
                    vinfo.coded_height,
                    seg.width,
                    seg.height,
                )
                norm_out = os.path.join(directory, f"{base}.seg{idx:02d}.norm.mp4")
                if _reencode_uniform_canvas(out, norm_out, seg.width, seg.height):
                    os.replace(norm_out, out)
                else:
                    drop_local([norm_out])
            produced.append(out)
    except (OSError, subprocess.SubprocessError) as exc:
        LOG.warning("resolution split failed for %s: %s", src, exc)
        drop_local(produced)
        return []

    return produced


def finalize_stream(src: str) -> str:
    """Remux a single stream file into a faststart .mp4.

    Returns the finalized .mp4 path, or src if remuxing is skipped/fails.
    """
    out = media_output(src)
    if file_exists(out):
        try:
            if os.path.getmtime(out) >= os.path.getmtime(src):
                return out
        except OSError:
            pass
    if not shutil.which("ffmpeg"):
        return src
    if not has_disk_space(os.path.dirname(out) or ".", file_size(src)):
        LOG.warning("finalize skipped (low disk space): %s", src)
        return src
    if _remux_single(src, out):
        return out
    return src


def finalize_recording(src: str, res_change_mode: str = "auto") -> list[str]:
    """Finalize a recorded stream into one or more playable .mp4 files.

    Detects mid-stream resolution / aspect-ratio changes (common during TikTok
    PK battles, multi-guest co-hosts, or phone orientation changes) and fixes
    them according to res_change_mode:
      - "auto": lossless split at resolution boundaries (<=6 segments, monotonic PTS),
                or uniform-canvas re-encode if resolution flickers or PTS reset.
      - "split": lossless split at resolution boundaries (fallback reencode on PTS reset).
      - "reencode": re-encode onto the dominant resolution canvas (letterbox/pillarbox).
      - "off": single fast remux.
    """
    if not shutil.which("ffmpeg"):
        return [src]
    out_dir = os.path.dirname(src) or "."
    if not has_disk_space(out_dir, file_size(src)):
        LOG.warning("finalize_recording skipped (low disk space): %s", src)
        return [src]

    mode = (res_change_mode or "auto").lower()
    if mode != "off":
        segments, has_pts_reset = _scan_resolution_segments(src)
        if _has_multiple_resolutions(segments):
            LOG.info(
                "%s: detected %d resolution segment(s) (pts_reset=%s): %s",
                os.path.basename(src),
                len(segments),
                has_pts_reset,
                ", ".join(
                    f"{s.width}x{s.height}({s.duration:.0f}s)" for s in segments
                ),
            )
            codec = probe_video_codec(src)
            can_split = not has_pts_reset and (
                mode == "split"
                or (mode == "auto" and len(segments) <= MAX_AUTO_RES_SEGMENTS)
            )
            if can_split:
                parts = _split_by_resolution_segments(src, segments, codec)
                if parts:
                    return parts
            # Fallback or explicit "reencode": pick dominant resolution by duration.
            dur_by_dim: dict[tuple[int, int], float] = {}
            for s in segments:
                key = (s.width, s.height)
                dur_by_dim[key] = dur_by_dim.get(key, 0.0) + s.duration
            dom_w, dom_h = max(dur_by_dim.items(), key=lambda kv: kv[1])[0]
            out = media_output(src)
            if _reencode_uniform_canvas(src, out, dom_w, dom_h):
                return [out]

    return [finalize_stream(src)]


# ---------------------------------------------------------------------------
# Video splitting (disk-safe, faststart + hvc1 preserved)
# ---------------------------------------------------------------------------


def plan_stream_split(
    src: str, max_bytes: int
) -> dict:
    """Plan an oversize video split into sequential MP4 parts that fit free disk.

    Unlike split_video(), parts are extracted one at a time so a recording can be
    delivered even when there is not enough space to duplicate the whole file.
    """
    st = os.stat(src)
    if st.st_size <= 0:
        raise ValueError(f"empty file: {src}")
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg not found in PATH")
    dur = probe_duration(src)
    if dur <= 0:
        raise ValueError("need ffprobe duration to split")
    directory = os.path.dirname(src) or "."
    free = shutil.disk_usage(directory).free
    usable = free - MIN_FREE_BYTES
    target = min(max_bytes * 0.8, usable * 0.75)
    min_target = max(1024, min(64 * 1024, max_bytes * 0.1))
    if target < min_target:
        raise RuntimeError(
            f"insufficient disk space to split video ({free >> 20} MB free)"
        )
    total = max(2, math.ceil(st.st_size / target))
    seg = dur / total
    base = os.path.splitext(os.path.basename(src))[0]
    stale_glob = os.path.join(
        glob.escape(directory), glob.escape(base) + ".stream[0-9][0-9][0-9].mp4"
    )
    drop_local(glob.glob(stale_glob))
    segments = []
    for idx in range(total):
        start = idx * seg
        length = dur - start if idx == total - 1 else seg
        out = os.path.join(directory, f"{base}.stream{idx + 1:03d}.mp4")
        segments.append((start, length, out))
    return {
        "duration": dur,
        "size": st.st_size,
        "codec": probe_video_codec(src),
        "segments": segments,
    }


def extract_stream_part(
    src: str,
    out: str,
    start: float,
    length: float,
    codec: str = "",
    max_bytes: int = 0,
    timeout: int = 1200,
) -> str:
    """Extract one lossless stream-copy part from src into out."""
    tmp = out + ".finishing"
    args = [
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        f"{start:.3f}",
        "-i",
        src,
        "-t",
        f"{length:.3f}",
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-c",
        "copy",
        "-avoid_negative_ts",
        "make_zero",
        "-movflags",
        "+faststart",
    ]
    if codec == "hevc":
        args += ["-tag:v", "hvc1"]
    args += ["-f", "mp4", tmp]
    try:
        ffmpeg_run(args, timeout=timeout)
        if not file_exists(tmp) or file_size(tmp) == 0:
            raise RuntimeError(f"ffmpeg produced empty part for {os.path.basename(src)}")
        if max_bytes and file_size(tmp) > max_bytes:
            raise ValueError(
                f"extracted part is {human_size(file_size(tmp))}, "
                f"over {human_size(max_bytes)} limit"
            )
        os.replace(tmp, out)
        return out
    except Exception:
        drop_local([tmp])
        raise


def split_video(src: str, max_bytes: int, depth: int = 0) -> list[str]:
    """Split an oversize MP4 into Telegram-sized parts with faststart + hvc1."""
    st = os.stat(src)
    if st.st_size <= max_bytes:
        return [src]
    if depth >= 3:
        raise ValueError(
            f"{os.path.basename(src)} is still larger than "
            f"{human_size(max_bytes)} after {depth} splits"
        )
    directory = os.path.dirname(src) or "."
    if not has_disk_space(directory, st.st_size):
        raise RuntimeError("insufficient disk space to split video")

    try:
        dur = probe_duration(src)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ValueError(f"need ffprobe duration to split: {exc}") from None
    if dur <= 0:
        raise ValueError("need ffprobe duration to split")
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg not found in PATH")

    parts = max(2, math.ceil(st.st_size / (max_bytes * 0.9)))
    seg = dur / parts
    base = os.path.splitext(os.path.basename(src))[0]
    codec = probe_video_codec(src)

    # Remove any leftover stale part files from an earlier aborted split.
    stale_glob = os.path.join(
        glob.escape(directory), glob.escape(base) + ".part*.mp4"
    )
    drop_local(glob.glob(stale_glob))

    pattern = os.path.join(directory, base + ".part%03d.mp4")
    cmd = [
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        src,
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-c",
        "copy",
    ]
    if codec == "hevc":
        cmd += ["-tag:v", "hvc1"]
    cmd += [
        "-f",
        "segment",
        "-segment_format",
        "mp4",
        "-segment_format_options",
        "movflags=+faststart",
        "-threads",
        "1",
        "-segment_time",
        f"{seg:.3f}",
        "-reset_timestamps",
        "1",
        pattern,
    ]
    try:
        ffmpeg_run(cmd, timeout=600)
    except (OSError, subprocess.SubprocessError) as exc:
        drop_local(glob.glob(stale_glob))
        raise RuntimeError(f"ffmpeg split failed: {exc}") from exc

    produced = sorted(glob.glob(stale_glob))
    if not produced:
        raise RuntimeError(f"ffmpeg produced no parts for {os.path.basename(src)}")

    out: list[str] = []
    for p in produced:
        if file_size(p) > max_bytes:
            try:
                subs = split_video(p, max_bytes, depth + 1)
            except Exception:  # noqa: BLE001 - keep oversize part rather than losing it
                subs = []
            if subs:
                drop_local([p])
                out.extend(subs)
                continue
        out.append(p)
    return out


# ---------------------------------------------------------------------------
# Guaranteed Telegram video thumbnails (<=320px, <=200KB JPEG)
# ---------------------------------------------------------------------------


def make_thumbnail(video: str) -> str:
    """Create a Telegram-compliant JPEG thumbnail (<=320px, <=195KB) for a video.

    Always attaching an explicit thumbnail prevents blank gray/black video boxes
    in Telegram (especially for big uploads, HEVC streams, or split parts).
    Returns path to the JPEG thumbnail, or "" if generation failed.
    """
    if not shutil.which("ffmpeg") or not file_exists(video):
        return ""
    out = os.path.splitext(video)[0] + ".thumb.jpg"
    if file_exists(out) and 0 < file_size(out) <= THUMB_MAX_BYTES:
        return out

    vinfo = probe_video_info(video)
    dur = vinfo.duration
    # Scale preserving true aspect ratio so max(w, h) <= 320px (Telegram spec).
    scale_vf = (
        f"scale='if(gte(iw,ih),min({THUMB_MAX_DIM},iw),-2)':"
        f"'if(lt(iw,ih),min({THUMB_MAX_DIM},ih),-2)'"
    )

    # Try smart representative frame first, then fixed seeks, then frame 0.
    candidates: list[list[str]] = []
    if dur > 4:
        ts = min(dur * 0.15, 30.0)
        candidates.append(
            ["-ss", f"{ts:.3f}", "-i", video, "-vf", f"thumbnail=24,{scale_vf}"]
        )
        candidates.append(["-ss", f"{ts:.3f}", "-i", video, "-vf", scale_vf])
    if dur > 1:
        candidates.append(["-ss", "1.0", "-i", video, "-vf", scale_vf])
    candidates.append(["-i", video, "-vf", scale_vf])

    for attempt_args in candidates:
        for q in ("4", "8", "14"):
            try:
                ffmpeg_run(
                    [
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-y",
                        *attempt_args,
                        "-frames:v",
                        "1",
                        "-q:v",
                        q,
                        "-threads",
                        "1",
                        out,
                    ],
                    timeout=45,
                )
                sz = file_size(out)
                if 0 < sz <= THUMB_MAX_BYTES:
                    return out
            except (OSError, subprocess.SubprocessError):
                drop_local([out])
                break
        drop_local([out])

    return ""


# ---------------------------------------------------------------------------
# Chronological 3x4 preview collage (fixed zero-padded frame ordering!)
# ---------------------------------------------------------------------------


def _extract_collage_frames(video: str, out: str, dur: float) -> bool:
    directory = out + ".frames"
    os.makedirs(directory, exist_ok=True)
    try:
        cells = 12
        extracted: list[str] = []
        for i in range(cells):
            ts = dur * (i + 0.5) / cells
            # Zero-padded %02d guarantees chronological order under glob!
            dst = os.path.join(directory, f"{i:02d}.jpg")
            try:
                ffmpeg_run(
                    [
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-y",
                        "-ss",
                        f"{ts:.3f}",
                        "-i",
                        video,
                        "-frames:v",
                        "1",
                        "-vf",
                        COLLAGE_CELL_SCALE,
                        "-q:v",
                        "3",
                        "-threads",
                        "1",
                        dst,
                    ],
                    timeout=45,
                )
                if file_exists(dst) and file_size(dst) > 0:
                    extracted.append(dst)
            except (OSError, subprocess.SubprocessError):
                drop_local([dst])

        if len(extracted) < 4:
            return False

        # Choose tile grid that matches the extracted count cleanly.
        if len(extracted) >= 12:
            grid = "3x4"
        elif len(extracted) >= 9:
            grid = "3x3"
        elif len(extracted) >= 6:
            grid = "3x2"
        else:
            grid = "2x2"

        ffmpeg_run(
            [
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-pattern_type",
                "glob",
                "-i",
                os.path.join(directory, "*.jpg"),
                "-vf",
                f"tile={grid}:margin=4:padding=4,scale=1080:1920:force_original_aspect_ratio=decrease",
                "-frames:v",
                "1",
                "-q:v",
                "3",
                "-threads",
                "1",
                out,
            ],
            timeout=60,
        )
        return file_exists(out) and file_size(out) > 0
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def make_collage(video: str) -> str:
    """Build a chronological 3x4 preview collage (fallback: single frame)."""
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg not found in PATH")
    out = os.path.splitext(video)[0] + ".preview.jpg"
    if file_exists(out) and file_size(out) > 0:
        return out
    try:
        dur = probe_duration(video)
        if dur > 0 and _extract_collage_frames(video, out, dur):
            return out
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    drop_local([out])

    for ss in ("1", "0"):
        try:
            ffmpeg_run(
                [
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-ss",
                    ss,
                    "-i",
                    video,
                    "-frames:v",
                    "1",
                    "-vf",
                    PREVIEW_FRAME_SCALE,
                    "-q:v",
                    "3",
                    "-threads",
                    "1",
                    out,
                ],
                timeout=45,
            )
            if file_exists(out) and file_size(out) > 0:
                return out
        except (OSError, subprocess.SubprocessError):
            drop_local([out])

    raise RuntimeError(f"could not make a preview for {os.path.basename(video)}")
