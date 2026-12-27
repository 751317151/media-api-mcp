"""A bad result must not discard a usable sibling or a same-position alternative."""

from unittest.mock import patch

import httpx

from media_api_mcp import adapters, images, server, settings

from .support import Case


class TestImageResults(Case):
    def test_keep_nested_coordinates_and_alternatives(self):
        op = settings.Operation(
            path="images", result={"url": "g.*.items.*.url", "base64": "g.*.items.*.b64"}
        )
        assets = adapters.results(
            {"g": [{"items": [None, {"url": "a", "b64": "b"}]}, {"items": [{"url": "c", "b64": False}]}]}, op
        )
        self.assertEqual([a.position for a in assets], [(0, 1), (1, 0)])
        self.assertEqual([a.value for a in assets], ["b", "c"])
        self.assertEqual([a.fallback for a in assets], ["a", ""])

    async def test_bad_alternate_cannot_erase_valid_source(self):
        self.reply = lambda req: (
            {
                "data": [
                    {"url": 3, "b64_json": self.b64},
                    {"url": "https://cdn.example.com/second", "b64_json": False},
                ]
            }
            if req.method == "POST"
            else httpx.Response(200, content=self.blob)
        )
        result = await self.generate(n=2)
        self.assertFalse(result.isError, result.content[0].text)
        self.assertEqual(len(result.structuredContent["files"]), 2)
        self.assertEqual([req.url.path for req in self.calls], ["/v1/images/generations", "/second"])

    async def test_bad_first_item_keeps_second_index_and_preview(self):
        self.reply = {"data": [{"b64_json": 3}, {"b64_json": self.b64}]}
        result = await self.generate(n=2)
        self.assertTrue(result.isError)
        self.assertIn("Image 1.", result.structuredContent["errors"][0])
        (file,) = result.structuredContent["files"]
        self.assertTrue(file.endswith("-2.png"))
        self.assertEqual(len(result.content), 2)

    async def test_more_than_requested_stops_before_download(self):
        self.reply = {"data": [{"b64_json": self.b64}, {"url": "https://cdn.example.com/extra"}]}
        result = await self.generate(n=1)
        self.assertTrue(result.isError)
        self.assertFalse(result.structuredContent["files"])
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.only_our_project())

    async def test_malformed_item_preserves_its_sibling(self):
        self.reply = {"data": [{"b64_json": self.b64}, {"b64_json": False}]}
        result = await self.generate(n=2, preview=False)
        self.assertTrue(result.isError)
        self.assertEqual(len(result.structuredContent["files"]), 1, "Valid sibling discarded")
        self.assertEqual(len(self.calls), 1)

    async def test_broken_inline_falls_back_to_url(self):
        self.reply = lambda req: (
            {"data": [{"url": "https://cdn.example.com/image.png", "b64_json": "invalid!"}]}
            if req.method == "POST"
            else httpx.Response(200, content=self.blob)
        )
        result = await self.generate(preview=False)
        self.assertFalse(result.isError, "Same image has a usable URL")
        self.assertEqual([req.method for req in self.calls], ["POST", "GET"])
        self.assertEqual(len(result.structuredContent["files"]), 1)
        self.assertFalse(self.only_our_project())

    async def test_valid_inline_skips_download(self):
        self.reply = {"data": [{"url": "https://cdn.example.com/image.png", "b64_json": self.b64}]}
        result = await self.generate(preview=False)
        self.assertFalse(result.isError)
        self.assertEqual([req.method for req in self.calls], ["POST"])
        self.assertEqual(len(result.structuredContent["files"]), 1)

    async def test_invalid_image_bytes_can_use_same_slot_url(self):
        self.reply = lambda req: (
            {"data": [{"url": "https://cdn.example.com/image.png", "b64_json": "YWJj"}]}
            if req.method == "POST"
            else httpx.Response(200, content=self.blob)
        )
        result = await self.generate()
        self.assertFalse(result.isError, result.content[0].text)
        self.assertEqual([req.method for req in self.calls], ["POST", "GET"])
        self.assertEqual(len(result.content), 2)
        self.assertFalse(self.only_our_project())
        self.clean(result)

    async def test_write_failure_does_not_trigger_url_retry(self):
        self.reply = {"data": [{"url": "https://cdn.example.com/image.png", "b64_json": self.b64}]}
        with patch.object(images, "write_file", side_effect=OSError("PRIVATE")):
            result = await self.generate()
        self.assertTrue(result.isError)
        self.assertEqual([req.method for req in self.calls], ["POST"])
        self.clean(result)

    async def test_failed_fallback_preserves_download_recovery(self):
        self.reply = {"data": [{"url": "https://cdn.example.com/file?key=PRIVATE", "b64_json": "!"}]}
        with patch.object(images, "download", side_effect=httpx.ReadTimeout("PRIVATE")):
            result = await self.generate()
        self.assertTrue(result.isError)
        self.clean(result)
        (code,) = result.structuredContent["receipts"]
        self.reply = httpx.Response(200, content=self.blob)
        recovered = await server.media_recover(code)
        self.assertFalse(recovered.isError)
        self.assertEqual([req.method for req in self.calls], ["POST", "GET"])
        self.assertFalse(self.only_our_project())
