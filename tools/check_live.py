#!/usr/bin/env python3
"""CLI tool: check which watchlist users are live right now.

Usage: .venv/bin/python tools/check_live.py [cookie_source]
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import WATCHLIST_FILE
from core.models import Watchlist
from core.tiktok import TikTokClient, default_cookie_source


async def run_check(source: str) -> None:
    client = TikTokClient("", source or default_cookie_source())
    await client.start()
    try:
        watch = Watchlist(str(WATCHLIST_FILE))
        users = watch.list()
        if not users:
            print("Watchlist is empty.")
            return
        for idx, user in enumerate(users):
            if idx:
                await asyncio.sleep(1.5)
            try:
                info = await asyncio.wait_for(client.check_live(user), timeout=30)
                print(
                    f"@{user}: live={info.live} room={info.room_id} "
                    f"streams={len(info.streams)} title={info.title[:40]!r}"
                )
            except Exception as exc:  # noqa: BLE001
                print(f"@{user}: error {exc}")
    finally:
        await client.close()


def main() -> None:
    source = sys.argv[1] if len(sys.argv) > 1 else ""
    asyncio.run(run_check(source))


if __name__ == "__main__":
    main()
