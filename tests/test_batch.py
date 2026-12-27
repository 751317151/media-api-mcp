"""Bounded transfers should keep the order and progress of each image."""

import asyncio
import base64
import io
import threading
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image

from media_api_mcp import images, server

from .support import Case


class TestBatch(Case):
    def urls(self, count):
        self.studio["images"]["max_count"] = 4
        self.save()
        self.reply = {"data": [{"url": f"https://cdn.example.com/{i}"} for i in range(count)]}

    async def test_two_in_flight_and_ordered_outputs(self):
        self.urls(4)
        blobs = []
        for size in range(1, 5):
            buf = io.BytesIO()
            Image.new("RGB", (size, 4)).save(buf, format="PNG")
            blobs.append(buf.getvalue())
        in_flight = peak = 0
        later_started = asyncio.Event()
        completed = []

        async def get(url, trace):
            nonlocal in_flight, peak
            index = int(url.rsplit("/", 1)[1])
            in_flight += 1
            peak = max(peak, in_flight)
            try:
                if index == 0:
                    await asyncio.wait_for(later_started.wait(), 1)
                if index == 1:
                    await asyncio.sleep(0)
                    later_started.set()
                completed.append(index)
                return blobs[index]
            finally:
                in_flight -= 1

        with patch.object(images, "download", side_effect=get):
            result = await self.generate(n=4)
        self.assertFalse(result.isError, result.content[0].text)
        self.assertEqual(peak, 2)
        self.assertEqual(completed[0], 1)
        self.assertEqual([Path(f).read_bytes() for f in result.structuredContent["files"]], blobs)
        widths = []
        for item in result.content[1:]:
            with Image.open(io.BytesIO(base64.b64decode(item.data))) as img:
                widths.append(img.width)
        self.assertEqual(widths, [1, 2, 3, 4])
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.only_our_project())

    async def test_concurrent_failures_have_independent_diagnostics(self):
        self.urls(3)

        async def get(url, trace):
            i = int(url[-1])
            trace.mark(f"Transfer {i}")
            trace.count = i + 10
            await asyncio.sleep(0)
            if i != 1:
                raise httpx.ReadTimeout("PRIVATE")
            return self.blob

        with patch.object(images, "download", side_effect=get):
            result = await self.generate(n=3)
        self.assertTrue(result.isError)
        self.clean(result)
        self.assertEqual(len(result.structuredContent["files"]), 1)
        first, third = result.structuredContent["errors"]
        self.assertIn("Image 1. Transfer 0", first)
        self.assertIn("10 bytes", first)
        self.assertIn("Image 3. Transfer 2", third)
        self.assertIn("12 bytes", third)
        self.assertEqual(len(self.only_our_project()), 2)
        self.assertCountEqual(self.only_our_project(), result.structuredContent["receipts"])

    async def test_cancelling_stalled_first_item_keeps_finished_sibling(self):
        self.urls(2)
        stalled = asyncio.Event()
        release = asyncio.Event()

        async def get(url, trace):
            if url.endswith("/0"):
                stalled.set()
                await release.wait()
            return self.blob

        with patch.object(images, "download", side_effect=get):
            task = asyncio.create_task(self.generate(n=2))
            try:
                await asyncio.wait_for(stalled.wait(), 2)
                async with asyncio.timeout(2):
                    while len(self.only_our_project()) != 1:
                        await asyncio.sleep(0.01)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        (code,) = self.only_our_project()
        self.assertEqual(len(list(self.out.glob("*.png"))), 1)
        self.reply = httpx.Response(200, content=self.blob)
        self.assertFalse((await server.media_recover(code)).isError)
        self.assertEqual(len(list(self.out.glob("*.png"))), 2)
        self.assertEqual([req.method for req in self.calls], ["POST", "GET"])

    async def test_repeated_cancellation_during_write_finishes_receipt_first(self):
        self.urls(1)
        loop = asyncio.get_running_loop()
        owner = threading.get_ident()
        started = asyncio.Event()
        finish = threading.Event()
        original = images.write_file

        def write(*args):
            self.assertNotEqual(threading.get_ident(), owner)
            loop.call_soon_threadsafe(started.set)
            if not finish.wait(5):
                raise TimeoutError
            return original(*args)

        with (
            patch.object(images, "download", return_value=self.blob),
            patch.object(images, "write_file", side_effect=write),
        ):
            task = asyncio.create_task(self.generate())
            try:
                await asyncio.wait_for(started.wait(), 2)
                task.cancel()
                await asyncio.sleep(0)
                # A caller cancellation can race the task's own timeout.
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
            finally:
                finish.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(self.only_our_project())
        self.assertEqual(len(list(self.out.glob("*.png"))), 1)
        self.assertFalse(list(self.out.glob("*.part")))

    async def test_cancelled_download_cannot_report_full_success(self):
        self.urls(2)

        async def get(url, trace):
            if url.endswith("/0"):
                raise asyncio.CancelledError
            return self.blob

        with patch.object(images, "download", side_effect=get), self.assertRaises(asyncio.CancelledError):
            await self.generate(n=2)
        self.assertEqual(len(self.only_our_project()), 1)
        self.assertEqual(len(list(self.out.glob("*.png"))), 1)

    async def test_deadline_preserves_completed_outputs_in_result(self):
        self.urls(2)
        loop = asyncio.get_running_loop()
        deadline = asyncio.timeout(5)
        release = asyncio.Event()
        original = images.receipts.forget

        def completed(code):
            removed = original(code)
            loop.call_soon_threadsafe(deadline.reschedule, loop.time())
            return removed

        async def get(url, trace):
            if url.endswith("/0"):
                await release.wait()
            return self.blob

        with (
            patch.object(images, "download", side_effect=get),
            patch.object(images.receipts, "forget", side_effect=completed),
            patch("media_api_mcp.server.asyncio.timeout", return_value=deadline),
        ):
            result = await self.generate(n=2)
        self.assertTrue(result.isError)
        self.assertIn("Total time limit", result.content[0].text)
        self.assertEqual(len(result.structuredContent["files"]), 1)
        self.assertTrue(result.structuredContent["files"][0].endswith("-2.png"))
        self.assertEqual(len(result.structuredContent["receipts"]), 1)
        self.assertEqual(len(self.calls), 1)

    async def test_stalled_urls_cannot_cost_an_already_received_inline_image(self):
        for urls in (1, 2):
            with self.subTest(urls=urls):
                self.urls(urls)
                self.reply["data"].append({"b64_json": self.b64})
                loop = asyncio.get_running_loop()
                deadline = asyncio.timeout(3)
                stalled = asyncio.Event()
                original = images.write_file

                def save(*args):
                    path = original(*args)
                    loop.call_soon_threadsafe(deadline.reschedule, loop.time())
                    return path

                async def hang(*args):
                    await stalled.wait()

                with (
                    patch.object(images, "download", side_effect=hang),
                    patch.object(images, "write_file", side_effect=save),
                    patch.object(asyncio, "timeout", return_value=deadline),
                ):
                    result = await self.generate(n=urls + 1)
                self.assertTrue(result.isError)
                self.assertIn("Total time limit", result.content[0].text)
                self.assertEqual(len(result.structuredContent["receipts"]), urls)
                self.assertEqual(len(result.structuredContent["files"]), 1)
                file = Path(result.structuredContent["files"][0])
                self.assertTrue(file.name.endswith(f"-{urls + 1}.png"))
                self.assertEqual(file.read_bytes(), self.blob)
