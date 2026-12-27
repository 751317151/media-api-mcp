import asyncio
import json
import os
import sys
import tomllib
from pathlib import Path
from unittest.mock import patch

import httpx

from media_api_mcp import cli, local, receipts, server, settings, transport

from .support import ROOT, Case


class TestDelivery(Case):
    async def test_redirect_revalidates_without_credentials(self):
        def respond(req):
            if req.method == "POST":
                return {"data": [{"url": "https://cdn.example.com/output?token=PRIVATE"}]}
            if len(self.calls) == 2:
                return httpx.Response(
                    302,
                    headers={"Location": "https://assets.example.com/image.png", "Set-Cookie": "a=PRIVATE"},
                )
            return httpx.Response(200, content=self.blob)

        self.reply = respond
        r = await self.generate()
        self.assertFalse(r.isError, r.content[0].text)
        self.clean(r)
        self.assertFalse(self.only_our_project())
        self.assertEqual([req.method for req in self.calls], ["POST", "GET", "GET"])
        for req, host in zip(self.calls[1:], ["cdn.example.com", "assets.example.com"]):
            self.assertNotIn("Authorization", req.headers)
            self.assertNotIn("Cookie", req.headers)
            self.assertEqual(req.headers["host"], host)
            self.assertEqual(req.extensions["sni_hostname"], host)
            self.assertEqual(req.url.host, "93.184.216.34")

    async def test_nonpublic_redirect(self):
        self.reply = lambda q: (
            {"data": [{"url": "https://cdn.example.com/download"}]}
            if q.method == "POST"
            else httpx.Response(302, headers={"Location": "https://internal.example.com/PRIVATE"})
        )
        answers = [[(2, 1, 6, "", ("93.184.216.34", 443))], [(2, 1, 6, "", ("127.0.0.1", 443))]]
        with patch.object(asyncio.get_running_loop(), "getaddrinfo", side_effect=answers):
            r = await self.generate()
        self.assertTrue(r.isError)
        self.assertEqual(len(self.calls), 2)
        self.clean(r)

    async def _range(self, mode):
        blob = self.blob
        self.assertGreater(len(blob), 360)

        class Partial(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield blob[:351]
                raise httpx.ReadTimeout("PRIVATE")

        def respond(req):
            if req.method == "POST":
                return {"data": [{"url": "https://cdn.example.com/a?key=PRIVATE"}]}
            if "Range" not in req.headers:
                return httpx.Response(
                    200, stream=Partial(), headers={"Content-Length": str(len(blob)), "ETag": '"v1"'}
                )
            if mode == "full":
                return httpx.Response(200, content=blob)
            start = 224 if mode == "wrong" else 223
            rest = bytearray(blob[start:])
            if mode == "changed":
                rest[0] ^= 1
            return httpx.Response(
                206,
                content=bytes(rest),
                headers={"Content-Range": f"bytes {start}-{len(blob) - 1}/{len(blob)}", "ETag": '"v1"'},
            )

        self.reply = respond
        with patch.object(asyncio, "sleep"):
            result = await self.generate()
        self.assertEqual([req.method for req in self.calls], ["POST", "GET", "GET"])
        self.assertEqual(self.calls[-1].headers["Range"], "bytes=223-")
        self.assertEqual(self.calls[-1].headers["If-Range"], '"v1"')
        self.clean(result)
        if mode in ("resume", "full"):
            self.assertFalse(result.isError, result.content[0].text)
            self.assertEqual(next(self.out.glob("*.png")).read_bytes(), blob)
        else:
            self.assertTrue(result.isError)
            self.assertFalse(list(self.out.iterdir()))

    async def test_resume(self):
        await self._range("resume")

    async def test_wrong_range(self):
        await self._range("wrong")

    async def test_full_fallback(self):
        await self._range("full")

    async def test_inconsistent_overlap(self):
        await self._range("changed")

    async def test_existing_file_never_overwritten(self):
        self.out.mkdir(parents=True)
        target = local.write_file(self.out, "original.png", self.blob)
        with self.assertRaises(OSError):
            local.write_file(self.out, "original.png", b"other")
        self.assertEqual(target.read_bytes(), self.blob)
        self.assertFalse(list(self.out.glob("*.part")))

    async def test_recover_get_only_same_project(self):
        def respond(req):
            if req.method == "POST":
                return {"data": [{"url": "https://cdn.example.com/download?id=PRIVATE"}]}
            return httpx.Response(200, content=self.blob)

        self.reply = respond
        with patch("media_api_mcp.images.download", side_effect=httpx.ReadTimeout("PRIVATE")):
            r = await self.generate()
        self.assertTrue(r.isError)
        self.clean(r)
        (code,) = r.structuredContent["receipts"]
        self.assertIn(code, str(await server.media_status()))
        self.assertNotIn(b"PRIVATE", next(receipts.directory().glob("*.dat")).read_bytes())
        another = self.base / "other"
        another.mkdir()
        self.assertNotIn(code, str(await server.media_status(str(another))))
        self.assertTrue((await server.media_recover(code, str(another))).isError)
        with patch("media_api_mcp.server.auth_headers", side_effect=AssertionError()):
            r = await server.media_recover(code)
        self.assertFalse(r.isError, r.content[0].text)
        self.assertFalse(r.structuredContent["submitted"])
        self.assertTrue((await server.media_recover(code)).isError)
        self.assertFalse(self.only_our_project())
        self.assertEqual([q.method for q in self.calls], ["POST", "GET"])
        self.clean(r)

    async def test_expired_receipt(self):
        code = receipts.remember(self.out, "download", "https://example.com/img")
        self.assertTrue(code)
        with patch.object(receipts, "LIFETIME", -1):
            self.assertTrue((await server.media_recover(code)).isError)
            self.assertFalse(list(receipts.files()))
        self.assertFalse(self.calls)

    async def test_stalled_body_reports_count(self):
        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'{"data":'
                raise httpx.ReadTimeout("PRIVATE")

        self.reply = httpx.Response(200, stream=Stream())
        r = await self.generate()
        self.assertIn("POST HTTP 200", r.content[0].text)
        self.assertIn("8 bytes", r.content[0].text)
        self.clean(r)
        self.assertEqual(len(self.calls), 1)

    async def test_size_limit_rejected_before_read(self):
        self.reply = httpx.Response(
            200, headers={"Content-Length": str(transport.MAX_JSON + 1)}, content=b"PRIVATE"
        )
        r = await self.generate()
        self.assertIn("length", r.content[0].text)
        self.clean(r)
        self.assertFalse(list(self.out.iterdir()))

    async def test_parallel_projects(self):
        first = self.base / "项目 甲"
        first.mkdir()
        res = await asyncio.gather(
            *(self.generate(project_dir=str(root)) for root in (self.root, first, self.root))
        )
        self.assertTrue(all(not r.isError for r in res))
        self.assertEqual(len(list(self.out.glob("*.png"))), 2)
        self.assertEqual(len(list((first / "art_source" / "images").glob("*.png"))), 1)
        self.assertTrue(all(b"project_dir" not in q.content for q in self.calls))

    async def test_directory_preflight(self):
        for item in ("relative", str(Path.home()), str(self.base / "missing"), str(ROOT)):
            self.assertTrue((await self.generate(project_dir=item)).isError)
        (self.root / "art_source").touch()
        self.assertTrue((await self.generate()).isError)
        self.assertFalse(self.calls)

    def test_setup_is_non_destructive(self):
        prior = self.config.read_bytes()
        with self.assertRaises(settings.Problem):
            cli.initialize("https://example.com", "demo", "demo", "none")
        self.assertEqual(self.config.read_bytes(), prior)
        self.config.unlink()
        cli.initialize("https://api.example.org/v1", "hello", "demo", "none")
        self.assertEqual(settings.load().default, "demo")
        self.assertNotIn(self.token, self.config.read_text())

    def test_client_config_parses_and_excludes_secrets(self):
        json_config = json.loads(cli.registration("json"))["mcpServers"]["media_api"]
        toml_config = tomllib.loads(cli.registration("codex"))["mcp_servers"]["media_api"]
        self.assertEqual(json_config["command"], os.path.abspath(sys.executable))
        self.assertEqual(json_config["args"], toml_config["args"])
        self.assertNotIn(self.token, cli.registration("codex"))

    def test_missing_env_key(self):
        with patch.dict(os.environ, {"QUEUE_API_KEY": ""}):
            with self.assertRaises(settings.Problem):
                local.auth_headers(*settings.load().select("queue"))

    def test_old_key_not_used_after_base_url_change(self):
        profile = settings.load().profiles["studio"]
        first = local.key_account("studio", profile)
        profile.base_url = "https://other.example.org"
        self.assertNotEqual(first, local.key_account("studio", profile))
