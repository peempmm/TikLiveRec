#!/usr/bin/env python3
"""CLI tool: manually send a video file to a Telegram chat with thumbnail & true dims.

Usage: .venv/bin/python tools/send_snap.py <file> <chat_id> [caption]
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from telethon import TelegramClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.bot import load_config_json
from core.config import CONFIG_FILE, STATE
from core.models import peer_from_entity
from core.uploader import TelegramUploader


async def run_send(path: str, chat_id: int, text_caption: str) -> None:
    cfg = load_config_json(CONFIG_FILE)
    STATE.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(STATE / "send_snap"), int(cfg["api_id"]), str(cfg["api_hash"]))
    await client.start(bot_token=str(cfg["token"]))
    try:
        entity = await client.get_entity(chat_id)
        peer = peer_from_entity(entity)
        uploader = TelegramUploader(client)
        await uploader.send_single_video(peer, path, text_caption)
        print(f"Sent {path} to chat {chat_id}")
    finally:
        await client.disconnect()


def main() -> None:
    if len(sys.argv) < 3:
        print("Usage: python tools/send_snap.py <file> <chat_id> [caption]")
        raise SystemExit(2)
    asyncio.run(
        run_send(
            sys.argv[1],
            int(sys.argv[2]),
            sys.argv[3] if len(sys.argv) > 3 else "",
        )
    )


if __name__ == "__main__":
    main()
