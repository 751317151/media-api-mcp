import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import httpx

from media_api_mcp import adapters, server, settings

from .support import Case


class TestAPI(Case):
    async def test_discover_offline(self):
        tools = {t.name for t in await server.SERVER.list_tools()}
        self.assertEqual(
            tools, {"media_status", "media_generate_image", "media_edit_image", "media_recover"}
        )
        result = await server.media_status()
        self.assertFalse(result.isError, result.content[0].text)
        self.assertEqual(result.structuredContent["output"], str(self.out))
        self.assertFalse(self.out.exists())
        self.clean(result)
        self.assertFalse(self.calls)

    async def test_no_config_still_discoverable(self):
        self.config.unlink()
        self.assertTrue((await server.media_status()).isError)
        self.assertEqual(len(await server.SERVER.list_tools()), 4)
        self.assertFalse(self.calls)

    async def test_bad_config_no_leaks(self):
        for obj in (
            {"default": "PRIVATE"},
            {"profiles": {}},
            {"base_url": "http://example.com/"},
            {"auth": {"api_key": self.token}},
        ):
            self.config.write_text(json.dumps(obj))
            result = await self.generate()
            self.assertTrue(result.isError)
            self.clean(result)
        self.assertFalse(self.calls)

    async def test_submit_json(self):
        r = await self.generate(prompt="  a sailboat  ")
        self.assertFalse(r.isError, r.content[0].text)
        self.assertEqual(r.content[1].mimeType, "image/jpeg")
        self.assertEqual(Path(r.structuredContent["files"][0]).read_bytes(), self.blob)
        (req,) = self.calls
        self.assertEqual(str(req.url), "https://api.example.com/v1/images/generations")
        self.assertEqual(req.headers["Authorization"], "Bearer " + self.token)
        self.assertEqual(
            json.loads(req.content),
            dict(
                prompt="a sailboat", n=1, model="your-image-model", size="1024x1024", response_format="url"
            ),
        )
        self.clean(r)

    async def test_local_json_profile_and_omitted_fields(self):
        self.reply = {"items": [{"image": self.b64}]}
        r = await self.generate(profile="inline", size="768x512", preview=False)
        self.assertFalse(r.isError, r.content[0].text)
        self.assertEqual(len(r.content), 1)
        (req,) = self.calls
        self.assertNotIn("Authorization", req.headers)
        self.assertEqual(json.loads(req.content), {"text": "test", "w": 768, "h": 512})

    async def test_raw_image_and_data_uri(self):
        for reply in (
            httpx.Response(200, content=self.blob, headers={"Content-Type": "image/png"}),
            {"data": [{"url": "data:image/png;base64," + self.b64}]},
        ):
            self.reply = reply
            r = await self.generate()
            self.assertFalse(r.isError, r.content[0].text)
        self.assertEqual(len(list(self.out.glob("*.png"))), 2)

    async def test_batch_partial_success_retained(self):
        self.reply = {"data": [{"b64_json": self.b64}, {"b64_json": "PRIVATE!"}]}
        r = await self.generate(n=2)
        self.assertTrue(r.isError)
        self.assertEqual(len(r.structuredContent["files"]), 1)
        self.assertEqual(len(self.calls), 1)
        self.clean(r)

    async def test_mixed_batch_preserves_order_and_avoids_redundant_download(self):
        entries = [
            {"url": "https://cdn.example.com/first", "b64_json": ""},
            {"b64_json": self.b64, "url": "https://cdn.example.com/duplicate"},
            {"url": "https://cdn.example.com/last"},
        ]
        self.reply = lambda req: (
            {"data": entries} if req.method == "POST" else httpx.Response(200, content=self.blob)
        )
        r = await self.generate(n=3)
        self.assertFalse(r.isError, r.content[0].text)
        self.assertEqual([q.url.path for q in self.calls], ["/v1/images/generations", "/first", "/last"])
        self.assertEqual(len(r.structuredContent["files"]), 3)
        self.assertEqual([Path(p).read_bytes() for p in r.structuredContent["files"]], [self.blob] * 3)
        self.assertFalse(self.only_our_project())

    def test_mixed_nested_results_keep_positions(self):
        op = settings.Operation(
            path="job", result={"url": "groups.*.items.*.src", "base64": "groups.*.items.*.data"}
        )
        obj = {"groups": [{"items": [{"data": "a"}, {"src": "b"}]}, {"items": [{"src": "c", "data": "d"}]}]}
        assets = adapters.results(obj, op)
        self.assertEqual(
            [(a.kind, a.value) for a in assets], [("base64", "a"), ("url", "b"), ("base64", "d")]
        )
        with self.assertRaises(settings.Problem):
            adapters.results(obj, op, 2)

    def test_paired_scalar_arrays_and_missing_values(self):
        op = settings.Operation(path="job", result={"url": "urls", "base64": "inline"})
        assets = adapters.results({"urls": ["a", None, "c"], "inline": [None, "b", "d"]}, op)
        self.assertEqual([a.value for a in assets], ["a", "b", "d"])
        self.assertEqual(adapters.select({"x": [[1], [None, 2]]}, "x.*"), [1, 2])

    async def test_input_limits_and_unknown_profile(self):
        for kw in ({"n": 4}, {"size": "1x100"}, {"size": "5000x5000"}, {"prompt": " "}, {"profile": "none"}):
            self.assertTrue((await self.generate(**kw)).isError)
        self.assertFalse(self.calls)

    async def test_provider_failure_no_retry(self):
        for reply in (
            httpx.Response(401, text=self.token),
            httpx.Response(429, text="PRIVATE"),
            httpx.Response(302, headers={"Location": "https://example.com/?PRIVATE"}),
            httpx.Response(200, content=b"not json"),
            httpx.ReadTimeout("PRIVATE"),
            {"error": self.token},
        ):
            self.calls.clear()
            self.reply = reply
            r = await self.generate()
            self.assertTrue(r.isError)
            self.assertTrue(r.structuredContent["submitted"])
            self.assertEqual(len(self.calls), 1)
            self.clean(r)

    async def test_header_auth_poll(self):
        sequence = [
            {"job": {"id": "work-1"}},
            {"job": {"state": "processing"}},
            {"job": {"state": "done"}, "output": {"images": [{"src": "data:image/png;base64," + self.b64}]}},
        ]
        self.reply = lambda req: sequence.pop(0)
        with patch.object(asyncio, "sleep"):
            r = await self.generate(profile="queue")
        self.assertFalse(r.isError, r.content[0].text)
        self.assertEqual([q.method for q in self.calls], ["POST", "GET", "GET"])
        self.assertEqual(self.calls[-1].url.path, "/api/jobs/work-1")
        self.assertTrue(all(q.headers["x-api-key"] == self.token for q in self.calls))
        body = json.loads(self.calls[0].content)
        self.assertEqual(body["input"], {"text": "test", "width": 1024, "height": 1024, "samples": 1})
        self.assertFalse(self.only_our_project())
        self.clean(r)

    async def test_job_failure_and_bad_id(self):
        for job in ("../escape", "https://example.com", "X?query=1"):
            self.reply = {"job": {"id": job}}
            self.assertTrue((await self.generate(profile="queue")).isError)
        self.assertEqual(len(self.calls), 3)
        self.reply = lambda q: {"job": {"id": "ok"}} if q.method == "POST" else {"job": {"state": "error"}}
        with patch.object(asyncio, "sleep"):
            self.assertTrue((await self.generate(profile="queue")).isError)
        self.assertFalse(self.only_our_project())

    async def test_resume_async_job_without_resubmitting(self):
        replies = [
            {"job": {"id": "work-2"}},
            httpx.ReadTimeout("PRIVATE"),
            {"job": {"state": "done"}, "output": {"images": [{"src": "data:image/png;base64," + self.b64}]}},
        ]
        self.reply = lambda req: replies.pop(0)
        with patch.object(asyncio, "sleep"):
            r = await self.generate(profile="queue")
            self.assertTrue(r.isError)
            (code,) = r.structuredContent["receipts"]
            self.clean(r)
            recovered = await server.media_recover(code)
        self.assertFalse(recovered.isError, recovered.content[0].text)
        self.assertEqual([q.method for q in self.calls], ["POST", "GET", "GET"])
        self.assertFalse(self.only_our_project())

    async def test_multi_part(self):
        for number in (1, 2):
            files = [f"photo-{i}.png" for i in range(number)]
            for filename in files:
                (self.root / filename).write_bytes(self.blob)
            result = await server.media_edit_image("snow", files)
            self.assertFalse(result.isError, result.content[0].text)
            req = self.calls[-1]
            self.assertEqual(req.url.path, "/v1/images/edits")
            self.assertIn("multipart/form-data", req.headers["content-type"])
            self.assertNotIn(b"photo-", req.content)
            field = b"image[]" if number == 2 else b"image"
            self.assertEqual(req.content.count(b'name="' + field + b'"'), number)
            self.assertEqual(req.content.count(self.blob), number)

    async def test_json_images(self):
        (self.root / "photo.png").write_bytes(self.blob)
        self.reply = {"items": [{"image": self.b64}]}
        r = await server.media_edit_image("turn", ["photo.png"], profile="inline")
        self.assertFalse(r.isError, r.content[0].text)
        self.assertEqual(
            json.loads(self.calls[0].content),
            {"instruction": "turn", "sources": ["data:image/png;base64," + self.b64]},
        )

    async def test_no_implicit_file_or_unavailable_operation(self):
        (self.root / "invalid.png").write_bytes(b"PRIVATE")
        for paths in ([], ["../bad.png"], ["invalid.png"], ["/missing.png"], [".env"], ["x.png"] * 5):
            self.assertTrue((await server.media_edit_image("test", paths)).isError)
        self.assertTrue((await server.media_edit_image("test", ["test.png"], profile="queue")).isError)
        self.assertFalse(self.calls)

    def test_templates_preserve_types_and_prompt(self):
        values = {"width": 1024, "prompt": "{{width}}"}
        self.assertEqual(
            adapters.render(["{{width}}", "prefix {{prompt}}"], values), [1024, "prefix {{width}}"]
        )
        self.assertEqual(adapters.select({"a": [{"b": [1, 2]}]}, "a.0.b"), [1, 2])
        with self.assertRaises(ValueError):
            settings.Operation(path="//example.org/jobs")
