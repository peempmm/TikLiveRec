"""Tests for core.tiktok: cookies, API/HTML parsing, stream ordering, and retries."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from aiohttp import web

from core.tiktok import (
    TikTokClient,
    TikTokRestricted,
    load_cookies,
    master_variants,
    parse_live_api,
    parse_live_html,
    parse_stream_candidates,
    parse_stream_data,
    pick_best_hls_variant,
    pick_flv,
)


class CookieAndClientTests(unittest.IsolatedAsyncioTestCase):
    def test_load_cookies_all_formats(self) -> None:
        self.assertEqual(
            load_cookies("sessionid=abc; msToken=xyz"),
            {"sessionid": "abc", "msToken": "xyz"},
        )
        # Explicit session_id MUST override cookie file's sessionid.
        client = TikTokClient("override-val", "sessionid=abc; msToken=xyz")
        self.assertEqual(client.cookies["sessionid"], "override-val")
        self.assertEqual(client.cookies["msToken"], "xyz")
        self.assertTrue(client.has_session_cookie())

        with tempfile.TemporaryDirectory() as tmp:
            jar = Path(tmp) / "cookies.txt"
            jar.write_text(
                "# Netscape HTTP Cookie File\n"
                "#HttpOnly_.tiktok.com\tTRUE\t/\tTRUE\t0\tsessionid\thidden\n"
                ".tiktok.com\tTRUE\t/\tTRUE\t0\ttt-target-idc\tuseast2a\n",
                encoding="utf-8",
            )
            self.assertEqual(
                load_cookies(str(jar)),
                {"sessionid": "hidden", "tt-target-idc": "useast2a"},
            )
            for doc, want in (
                ({"sessionid": "s1"}, {"sessionid": "s1"}),
                ({"cookies": {"sessionid": "s2"}}, {"sessionid": "s2"}),
                ([{"name": "sessionid", "value": "s3"}], {"sessionid": "s3"}),
            ):
                p = Path(tmp) / "cookies.json"
                p.write_text(json.dumps(doc), encoding="utf-8")
                self.assertEqual(load_cookies(str(p)), want)

    async def test_retry_403_and_502_and_cookie_rotation(self) -> None:
        calls = 0

        async def handler(request: web.Request) -> web.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return web.Response(status=502)
            if calls == 2:
                resp = web.Response(status=403)
                resp.set_cookie("msToken", "rotated_token")
                return resp
            # Verify rotated cookie is sent without duplicates!
            cookie_hdr = request.headers.get("Cookie", "")
            return web.Response(text=cookie_hdr)

        app = web.Application()
        app.router.add_get("/", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        client = TikTokClient("my_sess", "msToken=old_token")
        try:
            await client.start()
            body = await client.get(f"http://127.0.0.1:{port}/")
            text = body.decode()
            self.assertIn("msToken=rotated_token", text)
            self.assertIn("sessionid=my_sess", text)
            # DummyCookieJar ensures msToken is NOT duplicated in the Cookie header.
            self.assertEqual(text.count("msToken="), 1)
        finally:
            await client.close()
            await runner.cleanup()
        self.assertEqual(calls, 3)

    async def test_check_live_skips_html_when_api_confirms_offline(self) -> None:
        called_urls: list[str] = []

        class FakeClient(TikTokClient):
            async def get(self, endpoint: str) -> bytes:
                called_urls.append(endpoint)
                return json.dumps(
                    {
                        "data": {
                            "user": {"uniqueId": "alice"},
                            "liveRoom": {"status": 4},
                        }
                    }
                ).encode()

        c = FakeClient()
        info = await c.check_live("alice")
        self.assertFalse(info.live)
        self.assertTrue(info.user_exists)
        # Must make ONLY 1 request (no redundant HTML scrape for offline user!).
        self.assertEqual(len(called_urls), 1)

    async def test_restricted_room_raises_actionable_error(self) -> None:
        class FakeClient(TikTokClient):
            async def get(self, endpoint: str) -> bytes:
                return b'{"data":{"prompts":""},"status_code":4003110}'

        c = FakeClient()
        with self.assertRaises(TikTokRestricted) as ctx:
            await c.get_streams(123456)
        self.assertIn("cookies", str(ctx.exception).lower())


class ParsingTests(unittest.TestCase):
    def test_parse_stream_candidates_priority(self) -> None:
        encoded = json.dumps(
            {
                "common": {"room_id": 999},
                "data": {
                    "origin": {
                        "main": {
                            "hls": "http://hevc.m3u8",
                            "flv": "http://hevc.flv",
                            "sdk_params": json.dumps({"VCodec": "hevc"}),
                        }
                    },
                    "hd": {
                        "main": {
                            "hls": "http://h264.m3u8",
                            "flv": "http://h264.flv",
                            "sdk_params": json.dumps({"VCodec": "h264"}),
                        }
                    },
                },
            }
        )
        cands, room_id = parse_stream_candidates(encoded)
        self.assertEqual(room_id, 999)
        self.assertEqual(
            [s.url for s in cands],
            [
                "http://h264.m3u8",
                "http://h264.flv",
                "http://hevc.m3u8",
                "http://hevc.flv",
            ],
        )
        url, ext, _ = parse_stream_data(encoded)
        self.assertEqual((url, ext), ("http://h264.m3u8", "mp4"))

    def test_parse_live_html_ssr_json_and_unquoted_regex(self) -> None:
        # 1. Structured SIGI_STATE JSON with embedded streamData
        encoded = json.dumps(
            {"data": {"origin": {"main": {"hls": "https://cdn.test/live.m3u8"}}}}
        )
        sigi = {
            "LiveRoom": {
                "liveRoomUserInfo": {
                    "user": {"uniqueId": "alice", "roomId": "734567890123"},
                    "liveRoom": {
                        "status": 2,
                        "title": "Hello Live",
                        "streamData": {"pull_data": {"stream_data": encoded}},
                    },
                }
            }
        }
        html = f'<html><script id="SIGI_STATE">{json.dumps(sigi)}</script></html>'
        info = parse_live_html(html)
        self.assertTrue(info.live)
        self.assertEqual(info.room_id, 734567890123)
        self.assertEqual(info.title, "Hello Live")
        self.assertEqual(info.stream_url, "https://cdn.test/live.m3u8")

        # 2. Unquoted integer roomId regex fallback (previously broken!)
        info2 = parse_live_html('<html>{"roomId":734567890123,"liveRoomStatus":2}</html>')
        self.assertTrue(info2.live)
        self.assertEqual(info2.room_id, 734567890123)

    def test_pick_best_hls_variant(self) -> None:
        master = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=540x960\n"
            "sd/index.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=720x1280\n"
            "hd/index.m3u8\n"
        )
        self.assertEqual(master_variants(master), ["sd/index.m3u8", "hd/index.m3u8"])
        best = pick_best_hls_variant(master, "https://pull.example.com/live/master.m3u8")
        self.assertEqual(best, "https://pull.example.com/live/hd/index.m3u8")
        self.assertIsNone(
            pick_best_hls_variant("#EXTM3U\n#EXTINF:4,\nseg1.ts\n", "https://x/a.m3u8")
        )

    def test_parse_live_api_and_pick_flv(self) -> None:
        info = parse_live_api('{"data":{"status":2,"room_id":"734","title":"hi"}}')
        self.assertTrue(info.live)
        self.assertEqual(info.room_id, 734)
        self.assertEqual(pick_flv('"http://f?params"'), "http://f?params")
        self.assertEqual(pick_flv({"HD1": "http://hd", "DEFAULT": "http://def"}), "http://hd")


if __name__ == "__main__":
    unittest.main(verbosity=2)
