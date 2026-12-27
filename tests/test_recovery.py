"""An interrupted batch must finish using only GET, without duplicating saved files."""

import asyncio
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from mcp import types

from media_api_mcp import images, receipts, server

from .support import ROOT, Case


class TestBatchRecovery(Case):
    def job(self, n):
        data = "data:image/png;base64," + self.b64
        return {"job": {"state": "done"}, "output": {"images": [{"src": data} for _ in range(n)]}}

    async def interrupt_and_resume(self, requested, returned):
        responses = [{"job": {"id": "review"}}, httpx.ReadTimeout("test"), self.job(returned)]
        self.reply = lambda req: responses.pop(0)
        with patch.object(asyncio, "sleep"):
            result = await self.generate(profile="queue", n=requested, preview=False)
            self.assertTrue(result.isError)
            (code,) = result.structuredContent["receipts"]
            resumed = await server.media_recover(code, preview=False)
        self.assertEqual([req.method for req in self.calls], ["POST", "GET", "GET"])
        self.assertFalse(resumed.structuredContent["submitted"])
        return resumed

    async def test_complete_recovery_is_success(self):
        result = await self.interrupt_and_resume(requested=2, returned=2)
        self.assertFalse(result.isError)
        self.assertEqual(len(result.structuredContent["files"]), 2)
        self.assertFalse(self.only_our_project())

    async def test_missing_image_is_reported_after_recovery(self):
        result = await self.interrupt_and_resume(requested=2, returned=1)
        self.assertEqual(len(result.structuredContent["files"]), 1)
        self.assertTrue(result.isError, "Recovery silently succeeded with only one of two images")
        self.assertTrue(result.structuredContent["errors"])

    async def test_recovery_respects_original_count(self):
        result = await self.interrupt_and_resume(requested=1, returned=2)
        self.assertTrue(result.isError, "Recovery used max_count instead of original n")
        self.assertLessEqual(len(result.structuredContent["files"]), 1)

    async def test_partial_save_can_resume_without_duplicates(self):
        self.reply = lambda req: {"job": {"id": "review"}} if req.method == "POST" else self.job(2)
        original = images.write_file
        writes = 0

        def fail_second(*args, **kwargs):
            nonlocal writes
            writes += 1
            if writes == 2:
                raise OSError("simulated write failure")
            return original(*args, **kwargs)

        with patch.object(asyncio, "sleep"):
            with patch.object(images, "write_file", side_effect=fail_second):
                first = await self.generate(profile="queue", n=2, preview=False)
            self.assertTrue(first.isError)
            self.assertEqual(len(first.structuredContent["files"]), 1)
            self.assertTrue(
                first.structuredContent["receipts"], "Poll receipt lost after partial write failure"
            )
            code = first.structuredContent["receipts"][0]
            self.assertIn(code, self.only_our_project())
            second = await server.media_recover(code, preview=False)
        self.assertFalse(second.isError)
        self.assertEqual(len(list(self.out.glob("*.png"))), 2)
        self.assertEqual(sum(req.method == "POST" for req in self.calls), 1)
        self.assertFalse(self.only_our_project())

    async def test_concurrent_recovery_writes_once(self):
        code = receipts.remember(self.out, "download", "https://cdn.example.com/image.png")
        self.assertTrue(code)
        gate = asyncio.Event()
        first_started = asyncio.Event()

        async def fake_download(*args, **kwargs):
            first_started.set()
            await gate.wait()
            return self.blob

        with patch.object(images, "download", side_effect=fake_download) as download:
            async with asyncio.timeout(5):
                async with asyncio.TaskGroup() as group:
                    a = group.create_task(server.media_recover(code, preview=False))
                    await first_started.wait()
                    b = group.create_task(server.media_recover(code, preview=False))
                    # Give the competing call a chance to claim the same receipt.
                    await asyncio.sleep(0)
                    gate.set()
        self.assertTrue(any(not r.result().isError for r in (a, b)))
        self.assertEqual(len(list(self.out.glob("*.png"))), 1, "Concurrent recovery wrote two files")
        self.assertEqual(download.await_count, 1)
        self.assertFalse(self.only_our_project())

    async def test_busy_receipt_file_cannot_be_replayed_after_success(self):
        code = receipts.remember(self.out, "download", "https://cdn.example.com/image")
        path = next(receipts.files())
        unlink = Path.unlink

        def busy(file, *args, **kwargs):
            if file == path:
                raise PermissionError("PRIVATE")
            return unlink(file, *args, **kwargs)

        self.reply = httpx.Response(200, content=self.blob)
        with patch.object(Path, "unlink", busy), path.open("rb"):
            result = await server.media_recover(code)
            self.assertFalse(result.isError, result.content[0].text)
            self.assertTrue(path.exists())
            self.assertFalse(self.only_our_project())
            self.assertIsNone(receipts.recall(self.out, code))
            self.assertTrue((await server.media_recover(code)).isError)
        receipts.expire()
        self.assertFalse(list(receipts.directory().iterdir()))
        self.assertEqual(len(list(self.out.glob("*.png"))), 1)
        self.assertEqual([r.method for r in self.calls], ["GET"])

    async def test_failed_retirement_warns_without_discarding_saved_file(self):
        code = receipts.remember(self.out, "download", "https://cdn.example.com/image")
        self.reply = httpx.Response(200, content=self.blob)
        with patch.object(receipts, "forget", return_value=False):
            result = await server.media_recover(code)
        self.assertFalse(result.isError)
        self.assertEqual(len(result.structuredContent["files"]), 1)
        self.assertFalse(result.structuredContent["receipts"])
        self.assertIn(code, " ".join(result.structuredContent["warnings"]))
        self.clean(result)

    async def test_recovery_follows_current_client_roots_across_project_switches(self):
        other = self.base / "another project"
        other.mkdir()
        code = receipts.remember(self.out, "download", "https://cdn.example.com/image")
        session = SimpleNamespace(check_client_capability=lambda capability: True, list_roots=AsyncMock())
        ctx = SimpleNamespace(request_context=SimpleNamespace(session=session))

        def switch(*projects):
            session.list_roots.return_value = types.ListRootsResult(
                roots=[types.Root(uri=path.as_uri()) for path in projects]
            )

        switch(other)
        self.assertFalse((await server.media_status(ctx=ctx)).structuredContent["receipts"])
        self.assertTrue((await server.media_recover(code, str(self.root), ctx=ctx)).isError)
        switch(other, self.root)
        ambiguous = await server.media_status(ctx=ctx)
        self.assertTrue(ambiguous.isError)
        self.assertIn("project_dir", ambiguous.structuredContent["workspace_error"])
        self.assertTrue((await server.media_recover(code, ctx=ctx)).isError)
        self.assertFalse(self.calls)
        switch(self.root)
        self.assertEqual((await server.media_status(ctx=ctx)).structuredContent["receipts"], [code])
        self.reply = httpx.Response(200, content=self.blob)
        result = await server.media_recover(code, ctx=ctx)
        self.assertFalse(result.isError, result.content[0].text)
        self.assertEqual(Path(result.structuredContent["files"][0]).parent, self.out)
        self.assertEqual([req.method for req in self.calls], ["GET"])
        self.assertFalse(self.only_our_project())

    async def test_changed_poll_endpoint_keeps_receipt_until_profile_restored(self):
        replies = [{"job": {"id": "unchanged"}}, httpx.ReadTimeout("PRIVATE"), self.job(1)]
        self.reply = lambda req: replies.pop(0)
        with patch.object(asyncio, "sleep"):
            result = await self.generate(profile="queue")
            (code,) = result.structuredContent["receipts"]
            poll = self.cfg["profiles"]["queue"]["images"]["generate"]["poll"]
            with patch.dict(poll, {"path": "other/{id}"}):
                self.save()
                blocked = await server.media_recover(code)
                self.assertTrue(blocked.isError)
                self.assertIn("configuration changed", blocked.content[0].text)
                self.assertEqual(self.only_our_project(), [code])
                self.assertEqual(len(self.calls), 2)
            self.save()
            self.assertFalse((await server.media_recover(code)).isError)
        self.assertEqual([req.method for req in self.calls], ["POST", "GET", "GET"])
        self.assertFalse(self.only_our_project())

    async def test_receipt_locked_during_initial_download_and_released_on_cancel(self):
        self.reply = {"data": [{"url": "https://cdn.example.com/file"}]}
        started = asyncio.Event()
        gate = asyncio.Event()

        async def pause(*args):
            started.set()
            await gate.wait()
            return self.blob

        with patch.object(images, "download", side_effect=pause) as download:
            task = asyncio.create_task(self.generate())
            try:
                async with asyncio.timeout(5):
                    await started.wait()
                    (code,) = self.only_our_project()
                    with patch.object(images, "download", return_value=self.blob) as duplicate:
                        busy = await server.media_recover(code)
                    self.assertTrue(busy.isError)
                    duplicate.assert_not_called()
                    self.assertEqual(download.await_count, 1)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.reply = httpx.Response(200, content=self.blob)
        self.assertFalse((await server.media_recover(code)).isError)
        self.assertFalse(self.only_our_project())
        self.assertEqual([req.method for req in self.calls], ["POST", "GET"])

    def test_claim_across_processes_and_expiry(self):
        code = receipts.remember(self.out, "download", "https://cdn.example.com/file")
        other = receipts.remember(self.out, "download", "https://cdn.example.com/other")
        program = """
import sys
from media_api_mcp import receipts, settings
try:
    with receipts.claim(sys.argv[1]):
        sys.exit(2)
except settings.Problem:
    pass
with receipts.claim(sys.argv[2]):
    pass
"""
        with receipts.claim(code):
            run = subprocess.run(
                [sys.executable, "-B", "-c", program, code, other],
                cwd=ROOT,
                env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            with patch.object(receipts, "LIFETIME", -1):
                receipts.expire()
            self.assertEqual(self.only_our_project(), [code])
        with receipts.claim(code):
            receipts.forget(code)
        self.assertFalse(list(receipts.directory().iterdir()))

    async def test_concurrent_poll_claim_keeps_original_receipt(self):
        self.reply = {"job": {"id": "in-progress"}}
        waiting = asyncio.Event()
        finish = asyncio.Event()

        async def fake_poll(*args, **kwargs):
            waiting.set()
            await finish.wait()
            return self.job(1)

        with patch("media_api_mcp.adapters.poll", side_effect=fake_poll):
            async with asyncio.timeout(5):
                task = asyncio.create_task(self.generate(profile="queue"))
                try:
                    await waiting.wait()
                    (code,) = self.only_our_project()
                    with patch("media_api_mcp.adapters.poll", return_value=self.job(1)) as poll:
                        duplicate = await server.media_recover(code)
                    self.assertTrue(duplicate.isError)
                    poll.assert_not_called()
                    self.assertIn(code, self.only_our_project())
                finally:
                    finish.set()
                    result = await task
        self.assertFalse(result.isError)
        self.assertFalse(self.only_our_project())

    async def test_missing_positions_can_arrive_later_after_config_limit_changed(self):
        self.cfg["profiles"]["queue"]["images"]["max_count"] = 3
        self.save()
        incomplete = self.job(3)
        incomplete["output"]["images"][0] = None
        replies = [{"job": {"id": "partial"}}, incomplete, incomplete, self.job(3)]
        self.reply = lambda req: replies.pop(0)
        with patch.object(asyncio, "sleep"):
            first = await self.generate(n=3, profile="queue")
            self.assertTrue(first.isError)
            self.assertEqual(len(first.structuredContent["files"]), 2)
            (code,) = first.structuredContent["receipts"]
            before = receipts.recall(self.out, code)
            self.assertEqual(before["n"], 3)
            self.cfg["profiles"]["queue"]["images"]["max_count"] = 1
            self.save()
            again = await server.media_recover(code)
            self.assertTrue(again.isError)
            self.assertFalse(again.structuredContent["files"])
            self.assertEqual(again.structuredContent["receipts"], [code])
            self.assertEqual(receipts.recall(self.out, code)["created"], before["created"])
            final = await server.media_recover(code)
        self.assertFalse(final.isError, final.content[0].text)
        self.assertEqual(len(final.structuredContent["files"]), 1)
        self.assertTrue(final.structuredContent["files"][0].endswith("-1.png"))
        self.assertEqual(len(final.content), 2)
        self.assertEqual(len(list(self.out.glob("*.png"))), 3)
        self.assertFalse(self.only_our_project())
        self.assertEqual([r.method for r in self.calls], ["POST", "GET", "GET", "GET"])

    async def test_download_and_poll_receipts_cover_separate_slots(self):
        first = self.job(2)
        first["output"]["images"] = [
            {"src": "https://cdn.example.com/image.png"},
            {"src": "data:image/png;base64,!"},
        ]
        replies = [{"job": {"id": "mixed"}}, first, self.job(2), httpx.Response(200, content=self.blob)]
        self.reply = lambda req: replies.pop(0)
        with patch.object(asyncio, "sleep"):
            with patch.object(images, "download", side_effect=httpx.ReadTimeout("PRIVATE")):
                result = await self.generate(n=2, profile="queue")
            self.assertTrue(result.isError)
            self.clean(result)
            codes = {
                receipts.recall(self.out, code)["kind"]: code
                for code in result.structuredContent["receipts"]
            }
            self.assertEqual(set(codes), {"poll", "download"})
            polled = await server.media_recover(codes["poll"])
            self.assertFalse(polled.isError, polled.content[0].text)
            self.assertEqual(len(polled.structuredContent["files"]), 1)
            self.assertTrue(polled.structuredContent["files"][0].endswith("-2.png"))
            self.assertEqual(self.only_our_project(), [codes["download"]])
            downloaded = await server.media_recover(codes["download"])
        self.assertFalse(downloaded.isError)
        self.assertEqual(len(list(self.out.glob("*.png"))), 2)
        self.assertFalse(self.only_our_project())
        self.assertEqual([r.method for r in self.calls], ["POST", "GET", "GET", "GET"])

    async def test_legacy_poll_receipt_get_only_with_count_notice(self):
        code = receipts.remember(
            self.out, "poll", "legacy", "queue", "generate", "https://queue.example.org/api/jobs/{id}"
        )
        self.reply = self.job(1)
        with patch.object(asyncio, "sleep"):
            result = await server.media_recover(code)
        self.assertFalse(result.isError, result.content[0].text)
        self.assertIn("original image count", result.content[0].text.lower())
        self.assertFalse(self.only_our_project())
        self.assertEqual([req.method for req in self.calls], ["GET"])

    async def test_partial_batch_progress_survives_cancel(self):
        self.reply = lambda req: {"job": {"id": "cancelled-call"}} if req.method == "POST" else self.job(2)
        real_read = images.read_image

        async def cancel_second(asset, index, *args):
            if index == 2:
                raise asyncio.CancelledError
            return await real_read(asset, index, *args)

        with patch.object(asyncio, "sleep"):
            with (
                patch.object(images, "read_image", side_effect=cancel_second),
                self.assertRaises(asyncio.CancelledError),
            ):
                await self.generate(profile="queue", n=2)
            self.assertEqual(len(list(self.out.glob("*.png"))), 1)
            (code,) = self.only_our_project()
            result = await server.media_recover(code)
        self.assertFalse(result.isError)
        self.assertEqual(len(result.structuredContent["files"]), 1)
        self.assertEqual(len(list(self.out.glob("*.png"))), 2)
        self.assertFalse(self.only_our_project())

    async def test_changed_result_mapping_cannot_reinterpret_saved_positions(self):
        self.reply = lambda req: {"job": {"id": "one"}} if req.method == "POST" else self.job(1)
        with patch.object(asyncio, "sleep"):
            result = await self.generate(n=2, profile="queue")
            (code,) = result.structuredContent["receipts"]
            generate = self.cfg["profiles"]["queue"]["images"]["generate"]
            generate["result"]["url"] = "other.images.*.src"
            self.save()
            retry = await server.media_recover(code)
            self.assertTrue(retry.isError)
            self.assertIn("result mapping changed", retry.content[0].text)
            self.assertEqual([req.method for req in self.calls], ["POST", "GET"])
            self.assertEqual(self.only_our_project(), [code])
            generate["result"]["url"] = "output.images.*.src"
            self.save()
            self.reply = self.job(2)
            good = await server.media_recover(code)
        self.assertFalse(good.isError, good.content[0].text)
        self.assertEqual(len(good.structuredContent["files"]), 1)
        self.assertFalse(self.only_our_project())

    async def test_shifted_positions_cannot_overfill_the_batch(self):
        shifted = self.job(2)
        shifted["output"]["images"].insert(0, None)
        sequence = [{"job": {"id": "work"}}, self.job(1), shifted, self.job(2)]
        self.reply = lambda req: sequence.pop(0)
        with patch.object(asyncio, "sleep"):
            a = await self.generate(profile="queue", n=2)
            (code,) = a.structuredContent["receipts"]
            b = await server.media_recover(code)
            self.assertTrue(b.isError)
            self.assertIn("positions changed", b.content[0].text)
            self.assertFalse(b.structuredContent["files"])
            c = await server.media_recover(code)
        self.assertFalse(c.isError)
        self.assertEqual(len(list(self.out.glob("*.png"))), 2)

    async def test_transient_checkpoint_failure_retries_only_local_storage(self):
        sequence = [{"job": {"id": "one"}}, self.job(1), self.job(2)]
        self.reply = lambda req: sequence.pop(0)
        checkpoint = receipts.checkpoint
        attempts = 0

        def intermittent(*args):
            nonlocal attempts
            attempts += 1
            return attempts > 1 and checkpoint(*args)

        with patch.object(asyncio, "sleep"), patch.object(receipts, "checkpoint", side_effect=intermittent):
            a = await self.generate(profile="queue", n=2)
            (code,) = a.structuredContent["receipts"]
            self.assertFalse(a.structuredContent["warnings"])
            b = await server.media_recover(code)
        self.assertFalse(b.isError)
        self.assertEqual(len(list(self.out.glob("*.png"))), 2)
        self.assertEqual([req.method for req in self.calls], ["POST", "GET", "GET"])

    async def test_persistent_checkpoint_failure_retains_original_receipt_and_warns(self):
        original = receipts._protect

        def fail_update(code, entry):
            if "covered" in entry:
                raise OSError("PRIVATE")
            return original(code, entry)

        self.reply = lambda req: {"job": {"id": "job"}} if req.method == "POST" else self.job(1)
        with patch.object(asyncio, "sleep"), patch.object(receipts, "_protect", side_effect=fail_update):
            result = await self.generate(profile="queue", n=2)
        self.assertTrue(result.isError)
        self.assertTrue(result.structuredContent["warnings"])
        self.assertEqual(len(result.structuredContent["files"]), 1)
        (code,) = result.structuredContent["receipts"]
        self.assertIn(code, self.only_our_project())
        self.assertEqual(receipts.recall(self.out, code)["n"], 2)
        self.clean(result)

    async def test_storage_unavailable_still_delivers_normally(self):
        self.reply = lambda req: {"job": {"id": "one"}} if req.method == "POST" else self.job(2)
        with (
            patch.object(asyncio, "sleep"),
            patch.object(receipts, "_protect", side_effect=OSError("PRIVATE")),
        ):
            result = await self.generate(profile="queue", n=2)
        self.assertFalse(result.isError, result.content[0].text)
        self.assertEqual(len(result.structuredContent["files"]), 2)
        self.assertFalse(self.only_our_project())
        self.assertFalse(list(receipts.directory().iterdir()))
        self.clean(result)

    async def test_storage_unavailable_explains_missing_receipt_on_interruption(self):
        sequence = [{"job": {"id": "one"}}, httpx.ReadTimeout("PRIVATE")]
        self.reply = lambda req: sequence.pop(0)
        with (
            patch.object(asyncio, "sleep"),
            patch.object(receipts, "_protect", side_effect=OSError("PRIVATE")),
        ):
            result = await self.generate(profile="queue")
        self.assertTrue(result.isError)
        self.assertFalse(result.structuredContent["receipts"])
        self.assertIn("recovery", " ".join(result.structuredContent["warnings"]))
        self.assertEqual([r.method for r in self.calls], ["POST", "GET"])
        self.clean(result)

    def test_silent_keyring_cannot_issue_an_unusable_receipt(self):
        with (
            patch.object(receipts, "os", SimpleNamespace(name="posix")),
            patch.object(receipts.keyring, "set_password", return_value=None),
        ):
            code = receipts.remember(self.out, "download", "https://cdn.example.com/image")
        self.assertEqual(code, "")
        self.assertFalse(list(receipts.directory().iterdir()))

    async def test_protected_storage_operations_run_off_the_event_loop(self):
        job = self.job(2)
        job["output"]["images"][0]["src"] = "https://cdn.example.com/file"
        sequence = [{"job": {"id": "one"}}, job, httpx.Response(200, content=self.blob)]
        self.reply = lambda req: sequence.pop(0)
        owner = threading.get_ident()
        threads = []

        def track(operation):
            def tracked(*args, **kwargs):
                threads.append(threading.get_ident())
                return operation(*args, **kwargs)

            return tracked

        with (
            patch.object(asyncio, "sleep"),
            patch.object(receipts, "_protect", track(receipts._protect)),
            patch.object(receipts, "forget", track(receipts.forget)),
        ):
            result = await self.generate(profile="queue", n=2)
        self.assertFalse(result.isError, result.content[0].text)
        self.assertGreaterEqual(len(threads), 5)
        self.assertNotIn(owner, threads)
        self.assertFalse(self.only_our_project())

    async def test_timeout_during_receipt_creation_keeps_code_and_releases_claim(self):
        loop = asyncio.get_running_loop()
        deadline = asyncio.timeout(10)
        protect = receipts._protect

        def slow_store(*args):
            loop.call_soon_threadsafe(deadline.reschedule, loop.time())
            return protect(*args)

        self.reply = {"job": {"id": "one"}}
        with (
            patch.object(receipts, "_protect", side_effect=slow_store),
            patch.object(asyncio, "timeout", return_value=deadline),
        ):
            result = await self.generate(profile="queue")
        self.assertTrue(result.isError)
        (code,) = result.structuredContent["receipts"]
        self.assertEqual(self.only_our_project(), [code])
        self.reply = self.job(1)
        with patch.object(asyncio, "sleep"):
            self.assertFalse((await server.media_recover(code)).isError)
        self.assertEqual([r.method for r in self.calls], ["POST", "GET"])
        self.assertFalse(list(receipts.directory().iterdir()))

    def test_clock_adjustment_does_not_hide_new_receipts_or_reset_expiry(self):
        code = receipts.remember(self.out, "poll", "job", n=2)
        created = receipts.recall(self.out, code)["created"]
        with patch.object(receipts.time, "time", return_value=created - 15):
            self.assertEqual(self.only_our_project(), [code])
            with receipts.claim(code):
                self.assertTrue(receipts.checkpoint(self.out, code, {(0,)}, {"url": "items"}))
        with patch.object(receipts.time, "time", return_value=created - 3600):
            self.assertIsNone(receipts.recall(self.out, code))
        with patch.object(receipts.time, "time", return_value=created + receipts.LIFETIME - 1):
            self.assertEqual(receipts.recall(self.out, code)["created"], created)
        with patch.object(receipts.time, "time", return_value=created + receipts.LIFETIME + 1):
            self.assertIsNone(receipts.recall(self.out, code))
