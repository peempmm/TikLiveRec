"""Tests for /menu-only bot commands, clean emoji-free UI cards, and URL/bulk extraction."""

from __future__ import annotations

import time
import unittest
from pathlib import Path

from telethon import functions, types
from telethon.client.buttons import ButtonMethods

from core.bot import App
from core.config import HELP_TEXT
from core.models import Peer, Watchlist
from core.recorder import Recorder
from core.tiktok import TikTokClient
from core.ui import (
    render_health,
    render_menu,
    render_status,
    render_user_card,
    render_watchlist,
)
from core.util import caption_html, extract_username, extract_usernames, progress_bar


class UiAndCommandTests(unittest.IsolatedAsyncioTestCase):
    def test_extract_username_and_bulk_urls(self) -> None:
        self.assertEqual(extract_username("@Alice_1"), "alice_1")
        self.assertEqual(
            extract_username("https://www.tiktok.com/@watched_user_36/live?is_from_webapp=1"),
            "watched_user_36",
        )
        self.assertEqual(
            extract_username("tiktok.com/@watched_user_01/video/123456"),
            "watched_user_01",
        )
        self.assertIsNone(extract_username("https://www.tiktok.com/@../etc"))
        self.assertIsNone(extract_username(".."))

        bulk = (
            "@Alice\n"
            "https://www.tiktok.com/@Bob_2/live\n"
            "@alice, charlie_3, .., bad user"
        )
        self.assertEqual(
            extract_usernames(bulk), ["alice", "bob_2", "charlie_3", "bad", "user"]
        )

    def test_progress_bar_and_caption_html(self) -> None:
        self.assertEqual(progress_bar(50.0, width=10), "▓▓▓▓▓░░░░░")
        self.assertEqual(progress_bar(0.0, width=5), "░░░░░")
        self.assertEqual(progress_bar(120.0, width=5), "▓▓▓▓▓")
        cap = caption_html("alice", 1 << 30, 125, 1, 2, title="Live <Test>")
        self.assertIn("<b>@alice</b>", cap)
        self.assertIn("Live &lt;Test&gt;", cap)
        self.assertIn("Part 1/2", cap)
        self.assertIn("#alice", cap)

    def test_menu_has_no_miniapp_and_compiles_for_telethon(self) -> None:
        text, buttons = render_menu(active_count=2, watch_count=12, free_bytes=10 << 30)
        self.assertIn("TikLiveRec", text)
        flat_texts = [btn.text for row in buttons for btn in row]
        self.assertFalse(any("Mini App" in t for t in flat_texts))
        markup = ButtonMethods.build_reply_markup(buttons)
        self.assertEqual(len(markup.rows), 3)

    def test_watchlist_pagination_pins_active_first(self) -> None:
        users = [f"user_{i:02d}" for i in range(15)]
        text, buttons = render_watchlist(users, active_users={"user_14"}, page=0, per_page=8)
        self.assertIn("15", text)
        self.assertIn("1/2", text)
        self.assertTrue(buttons[0][0].text.startswith("● @user_14"))
        self.assertTrue(ButtonMethods.build_reply_markup(buttons).rows)

        text2, buttons2 = render_watchlist(users, active_users={"user_14"}, page=1, per_page=8)
        self.assertIn("2/2", text2)
        self.assertTrue(ButtonMethods.build_reply_markup(buttons2).rows)

    def test_user_card_status_and_health_markup(self) -> None:
        now = time.time()
        t1, b1 = render_user_card("alice", True, (now - 120, 5_000_000, "Talk"), now, back_page=0)
        self.assertIn("Recording", t1)
        self.assertTrue(ButtonMethods.build_reply_markup(b1).rows)

        t2, b2 = render_status([("alice", now - 60, 1_500_000, "Live")], now)
        self.assertIn("alice", t2)
        self.assertTrue(ButtonMethods.build_reply_markup(b2).rows)

        t3, b3 = render_health(50 << 30, 100 << 30, 10, True, 1, 5, "auto", 1900 << 20)
        self.assertIn("50%", t3)
        self.assertTrue(ButtonMethods.build_reply_markup(b3).rows)

    def test_no_emojis_and_help_only_mentions_menu(self) -> None:
        self.assertIn("/menu", HELP_TEXT)
        for old_cmd in ("/rec", "/stop", "/snap", "/watchlist", "/addwatch", "/removewatch", "/status", "/health"):
            self.assertNotIn(old_cmd, HELP_TEXT)
        for path in Path("core").glob("*.py"):
            txt = path.read_text(encoding="utf-8")
            emojis = [ch for ch in txt if ord(ch) >= 0x1F300]
            self.assertEqual(emojis, [], f"emoji found in {path}")

    async def test_set_commands_registers_only_menu_and_handle_routes_only_menu(self) -> None:
        sent_messages: list[tuple[str, object]] = []
        api_calls: list[object] = []

        class FakeClient:
            async def __call__(self, req):
                api_calls.append(req)
                return True

            async def send_message(self, _ip, text, buttons=None, **_kwargs):
                sent_messages.append((text, buttons))
                return None

        app = App(
            client=FakeClient(),
            tiktok=TikTokClient(),
            recorder=Recorder("/tmp"),
            watchlist=Watchlist(),
            allow={100},
        )
        await app.set_commands()

        cmd_reqs = [r for r in api_calls if isinstance(r, functions.bots.SetBotCommandsRequest)]
        self.assertEqual(len(cmd_reqs), 1)
        self.assertEqual([c.command for c in cmd_reqs[0].commands], ["menu"])

        # /menu opens the main dashboard
        peer = Peer("user", 100, 999)
        await app.handle(peer, 100, "/menu")
        self.assertEqual(len(sent_messages), 1)
        self.assertIn("TikLiveRec", sent_messages[0][0])

        # Any other slash command nudges user to /menu
        sent_messages.clear()
        await app.handle(peer, 100, "/rec @alice")
        self.assertEqual(len(sent_messages), 1)
        self.assertIn("/menu", sent_messages[0][0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
