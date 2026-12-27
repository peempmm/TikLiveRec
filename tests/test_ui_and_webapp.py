"""Tests for clean Telegram UI cards, URL/bulk extraction, and Mini App server + initData auth."""

from __future__ import annotations

import hashlib
import hmac
import json
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import urlencode

from aiohttp import ClientSession
from aiohttp.test_utils import TestClient, TestServer
from telethon.client.buttons import ButtonMethods

from core.bot import App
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
from core.webapp import MiniAppServer, verify_telegram_init_data


def _sign_init_data(bot_token: str, user: dict, auth_date: int | None = None) -> str:
    pairs = {
        "auth_date": str(int(time.time()) if auth_date is None else auth_date),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": json.dumps(user, separators=(",", ":")),
    }
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    sig = hmac.new(secret, dcs.encode("utf-8"), hashlib.sha256).hexdigest()
    pairs["hash"] = sig
    return urlencode(pairs)


class UiAndExtractionTests(unittest.TestCase):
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
        self.assertEqual(extract_usernames(bulk), ["alice", "bob_2", "charlie_3", "bad", "user"])

    def test_progress_bar_and_caption_html(self) -> None:
        self.assertEqual(progress_bar(50.0, width=10), "▓▓▓▓▓░░░░░")
        self.assertEqual(progress_bar(0.0, width=5), "░░░░░")
        self.assertEqual(progress_bar(120.0, width=5), "▓▓▓▓▓")
        cap = caption_html("alice", 1 << 30, 125, 1, 2, title="Live <Test>")
        self.assertIn("<b>@alice</b>", cap)
        self.assertIn("Live &lt;Test&gt;", cap)
        self.assertIn("Part 1/2", cap)
        self.assertIn("#alice", cap)

    def test_menu_and_webapp_button_compatible_with_telethon(self) -> None:
        text, buttons = render_menu(
            active_count=2,
            watch_count=12,
            free_bytes=10 << 30,
            webapp_url="https://bot.example.com",
        )
        self.assertIn("TikLiveRec", text)
        self.assertIn("Open Mini App", buttons[0][0].text)
        # Must compile cleanly into a Telethon ReplyInlineMarkup without error!
        markup = ButtonMethods.build_reply_markup(buttons)
        self.assertGreaterEqual(len(markup.rows), 4)

    def test_watchlist_pagination_pins_active_first(self) -> None:
        users = [f"user_{i:02d}" for i in range(15)]
        # Make user_14 active — it must float to page 0 row 0!
        text, buttons = render_watchlist(users, active_users={"user_14"}, page=0, per_page=8)
        self.assertIn("15", text)
        self.assertIn("1/2", text)
        self.assertTrue(buttons[0][0].text.startswith("● @user_14"))
        markup = ButtonMethods.build_reply_markup(buttons)
        self.assertTrue(markup.rows)

        text2, buttons2 = render_watchlist(users, active_users={"user_14"}, page=1, per_page=8)
        self.assertIn("2/2", text2)
        self.assertTrue(ButtonMethods.build_reply_markup(buttons2).rows)

    def test_webapp_sharp_fontawesome_system_theme_and_no_emojis(self) -> None:
        html_text = Path("webapp/index.html").read_text(encoding="utf-8")
        self.assertIn("font-awesome", html_text)
        self.assertIn("border-radius: 0 !important", html_text)
        self.assertIn("@media (prefers-color-scheme: dark)", html_text)
        self.assertIn('name="color-scheme" content="light dark"', html_text)
        # Ensure zero pictographic emojis exist in webapp/index.html
        emojis = [ch for ch in html_text if ord(ch) >= 0x1F300]
        self.assertEqual(emojis, [])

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


class MiniAppAuthAndApiTests(unittest.IsolatedAsyncioTestCase):
    def test_verify_telegram_init_data(self) -> None:
        token = "123456:TEST_BOT_TOKEN_SECRET"
        valid = _sign_init_data(token, {"id": 999, "first_name": "Boss"})
        parsed = verify_telegram_init_data(valid, token)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["id"], 999)

        # Tampered token or payload fails
        self.assertIsNone(verify_telegram_init_data(valid, "123456:WRONG_TOKEN"))
        self.assertIsNone(verify_telegram_init_data(valid.replace("Boss", "Evil"), token))

        # Expired auth_date (>24h old) fails
        old = _sign_init_data(token, {"id": 999}, auth_date=int(time.time()) - 100000)
        self.assertIsNone(verify_telegram_init_data(old, token))

    async def test_miniapp_http_endpoints_and_acl(self) -> None:
        token = "123456:TEST_MINIAPP_TOKEN"
        with tempfile.TemporaryDirectory() as tmp:
            wl = Watchlist(str(Path(tmp) / "wl.json"))
            owner_peer = Peer("user", 1001, 77777)
            wl.add("existing_user", owner_peer)
            app = App(
                client=None,
                tiktok=TikTokClient(),
                recorder=Recorder(tmp),
                watchlist=wl,
                allow={1001},
            )
            server = MiniAppServer(app=app, bot_token=token)
            wapp = server.build_web_app()

            async with TestClient(TestServer(wapp)) as cli:
                # 1. Index & healthz work publicly
                r_idx = await cli.get("/")
                self.assertEqual(r_idx.status, 200)
                self.assertIn("TikLiveRec", await r_idx.text())

                r_hz = await cli.get("/healthz")
                self.assertEqual(r_hz.status, 200)

                # 2. Missing auth -> 401
                r_unauth = await cli.get("/api/state")
                self.assertEqual(r_unauth.status, 401)

                # 3. Valid Telegram user NOT in allowlist -> 403
                stranger_hdr = {
                    "X-Telegram-Init-Data": _sign_init_data(token, {"id": 9999, "first_name": "Stranger"})
                }
                r_forbid = await cli.get("/api/state", headers=stranger_hdr)
                self.assertEqual(r_forbid.status, 403)

                # 4. Authorized user -> 200 + full state
                owner_hdr = {
                    "X-Telegram-Init-Data": _sign_init_data(token, {"id": 1001, "first_name": "Owner"})
                }
                r_ok = await cli.get("/api/state", headers=owner_hdr)
                self.assertEqual(r_ok.status, 200)
                st = await r_ok.json()
                self.assertTrue(st["ok"])
                self.assertEqual([w["user"] for w in st["watchlist"]], ["existing_user"])

                # 5. Bulk add via URL & @name
                r_add = await cli.post(
                    "/api/watchlist/add",
                    headers=owner_hdr,
                    json={"input": "@NewOne https://www.tiktok.com/@NewTwo/live"},
                )
                self.assertEqual(r_add.status, 200)
                add_data = await r_add.json()
                self.assertEqual(add_data["added"], ["newone", "newtwo"])
                self.assertTrue(wl.has("newone"))
                self.assertTrue(wl.has("newtwo"))

                # 6. Remove via API
                r_rem = await cli.post(
                    "/api/watchlist/remove",
                    headers=owner_hdr,
                    json={"user": "newone"},
                )
                self.assertEqual(r_rem.status, 200)
                self.assertFalse(wl.has("newone"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
