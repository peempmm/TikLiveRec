#!/usr/bin/env python3
"""CLI tool: diagnose live status, test all candidate streams, and try a 10s capture.

Usage: .venv/bin/python tools/debug_rec.py <username> [cookie_source]
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import LIVE_UA
from core.tiktok import TikTokClient, default_cookie_source
from core.util import format_ffmpeg_headers, norm_user


async def run_debug(raw_user: str, source: str) -> None:
    user = norm_user(raw_user)
    if user is None:
        print(f"Invalid username: {raw_user!r}")
        return
    client = TikTokClient("", source or default_cookie_source())
    await client.start()
    try:
        info = await client.check_live(user)
        print(
            f"@{user}: live={info.live} | room_id={info.room_id} | "
            f"api_streams={len(info.streams)} | restricted={info.restricted}"
        )
        if not info.live:
            return
        streams, title = await client.resolve_streams(info)
        print(f"title: {title!r} | total candidate streams: {len(streams)}")
        for i, st in enumerate(streams, start=1):
            print(f"  [{i}] ext={st.ext} quality={st.quality} codec={st.codec} url={st.url[:90]}...")
        if not streams:
            return

        headers = client.stream_headers()
        hdr_blob = format_ffmpeg_headers(headers)
        with tempfile.TemporaryDirectory(prefix="tikliverec-debug-") as tmp:
            for i, st in enumerate(streams[:3], start=1):
                ext = "flv" if st.ext == "flv" else "ts"
                out = str(Path(tmp) / f"debug-{user}-{i}.{ext}")
                args = [
                    "ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin", "-y",
                    "-user_agent", LIVE_UA,
                ]
                if hdr_blob:
                    args += ["-headers", hdr_blob]
                args += [
                    "-rw_timeout", "15000000",
                    "-i", st.url,
                    "-map", "0:v:0", "-map", "0:a:0?",
                    "-c", "copy", "-t", "10",
                    "-f", "mpegts" if ext == "ts" else "flv",
                    out,
                ]
                print(f"\nTrying candidate [{i}] ({st.ext}/{st.quality})...")
                proc = subprocess.run(args, capture_output=True, text=True, timeout=45)
                size = Path(out).stat().st_size if Path(out).is_file() else 0
                print(f"  rc={proc.returncode} size={size} bytes")
                if proc.stderr.strip():
                    print("  stderr:", proc.stderr.strip()[-1000:])
                if proc.returncode == 0 and size > 0:
                    print("  SUCCESS!")
                    break
    finally:
        await client.close()


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python tools/debug_rec.py <username> [cookie_source]")
        raise SystemExit(2)
    asyncio.run(run_debug(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else ""))


if __name__ == "__main__":
    main()
