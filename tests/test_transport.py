"""Client lifetime and isolation for one submission, its polls, and separate downloads."""

import asyncio
import json
import threading
from unittest.mock import patch

import httpx

from media_api_mcp import server, transport

from .support import Case


class TestProviderClients(Case):
    def setup_clients(self):
        created = []
        factory = httpx.AsyncClient.side_effect

        def track(**kwargs):
            client = factory(**kwargs)
            created.append(client)
            return client

        httpx.AsyncClient.side_effect = track
        return created

    def reply_for_poll(self, req):
        if req.method == "POST":
            body = {"job": {"id": "one"}}
        elif req.url.path == "/api/jobs/one":
            if len(self.calls) == 2:
                body = {"job": {"state": "waiting"}}
            else:
                body = {
                    "job": {"state": "done"},
                    "output": {"images": [{"src": "https://cdn.example.com/img"}]},
                }
        else:
            return httpx.Response(200, content=self.blob)
        return httpx.Response(200, json=body, headers={"Set-Cookie": "session=PRIVATE; Path=/"})

    async def test_per_task_pool_without_provider_cookies(self):
        clients = self.setup_clients()
        self.reply = self.reply_for_poll
        with patch.object(asyncio, "sleep"):
            r = await self.generate(profile="queue")
        self.assertFalse(r.isError, r.content[0].text)
        self.assertEqual([q.method for q in self.calls], ["POST", "GET", "GET", "GET"])
        self.assertTrue(all("Cookie" not in q.headers for q in self.calls))
        self.assertNotIn("x-api-key", self.calls[-1].headers)
        self.assertTrue(all(q.headers["x-api-key"] == self.token for q in self.calls[:-1]))
        self.assertTrue(all(c.is_closed for c in clients))
        self.assertEqual(len(clients), 2, "One provider client plus an isolated image client")
        self.clean(r)
        self.calls.clear()
        with patch.object(asyncio, "sleep"):
            r = await self.generate(profile="queue")
        self.assertFalse(r.isError, r.content[0].text)
        self.assertEqual(len(clients), 4)
        self.assertTrue(all(c.is_closed for c in clients))

    async def test_poll_client_closes_on_error_and_recovery_gets_new_client(self):
        clients = self.setup_clients()
        sequence = [
            {"job": {"id": "one"}},
            httpx.ReadTimeout("PRIVATE"),
            {"job": {"state": "waiting"}},
            {"job": {"state": "done"}, "output": {"images": [{"src": "data:image/png;base64," + self.b64}]}},
        ]
        self.reply = lambda req: sequence.pop(0)
        with patch.object(asyncio, "sleep"):
            r = await self.generate(profile="queue")
            self.assertTrue(r.isError)
            self.assertTrue(all(c.is_closed for c in clients))
            (code,) = r.structuredContent["receipts"]
            success = await server.media_recover(code)
        self.assertFalse(success.isError, success.content[0].text)
        self.assertEqual([q.method for q in self.calls], ["POST", "GET", "GET", "GET"])
        self.assertTrue(all(c.is_closed for c in clients))
        self.assertEqual(len(clients), 2)

    async def test_timeout_during_poll_delay_has_clear_stage(self):
        clients = self.setup_clients()
        self.reply = {"job": {"id": "one"}}
        with patch.object(asyncio, "sleep", side_effect=TimeoutError()):
            r = await self.generate(profile="queue")
        self.assertTrue(r.isError)
        self.assertEqual(len(r.structuredContent["receipts"]), 1)
        self.assertTrue(all(c.is_closed for c in clients))
        self.assertEqual(len(self.calls), 1)
        self.assertIn("Waiting for next poll", r.content[0].text)
        self.clean(r)

    async def test_boolean_job_id_is_not_a_poll_target(self):
        self.reply = {"job": {"id": True}}
        with patch.object(asyncio, "sleep"):
            result = await self.generate(profile="queue")
        self.assertTrue(result.isError)
        self.assertIn("job id", result.content[0].text)
        self.assertFalse(result.structuredContent["receipts"])
        self.assertEqual([req.method for req in self.calls], ["POST"])

    async def test_invalid_job_state_exits_promptly_with_get_only_recovery(self):
        for state in (False, 1, " ", None):
            with self.subTest(state=state), patch.object(asyncio, "sleep"):
                self.calls.clear()
                sequence = [
                    {"job": {"id": 123}},
                    {"job": {"state": state}},
                    {
                        "job": {"state": "done"},
                        "output": {"images": [{"src": "data:image/png;base64," + self.b64}]},
                    },
                ]
                self.reply = lambda req: sequence.pop(0)
                failed = await self.generate(profile="queue")
                self.assertTrue(failed.isError)
                self.assertIn("poll.state", failed.content[0].text)
                self.assertEqual(self.calls[-1].url.path, "/api/jobs/123")
                (code,) = failed.structuredContent["receipts"]
                self.assertFalse((await server.media_recover(code)).isError)
                self.assertEqual([req.method for req in self.calls], ["POST", "GET", "GET"])
                self.assertFalse(self.only_our_project())

    async def test_client_initialization_does_not_block_loop(self):
        owner = threading.get_ident()
        threads = []
        factory = httpx.AsyncClient.side_effect

        def track(**kwargs):
            threads.append(threading.get_ident())
            return factory(**kwargs)

        httpx.AsyncClient.side_effect = track
        self.reply = lambda req: (
            {"data": [{"url": "https://cdn.example.com/image"}]}
            if req.method == "POST"
            else httpx.Response(200, content=self.blob)
        )
        result = await self.generate()
        self.assertFalse(result.isError, result.content[0].text)
        self.assertEqual(len(threads), 2)
        self.assertNotIn(owner, threads)

    async def test_invalid_local_body_is_never_marked_submitted(self):
        trace = transport.Transfer()
        with self.assertRaises((TypeError, ValueError)):
            await transport.api_call(
                "POST", "https://api.example.com/generate", {}, trace, json={"value": object()}
            )
        self.assertFalse(self.calls)
        self.assertFalse(trace.submitted)

    async def test_large_json_parse_runs_off_the_event_loop(self):
        self.reply = {"data": [{"b64_json": self.b64}], "padding": "a" * 1_100_000}
        owner = threading.get_ident()
        loads = json.loads
        threads = []

        def observe(*args, **kwargs):
            if len(args[0]) > 1_000_000:
                threads.append(threading.get_ident())
            return loads(*args, **kwargs)

        with patch.object(transport.json, "loads", side_effect=observe):
            result = await self.generate()
        self.assertFalse(result.isError, result.content[0].text)
        self.assertTrue(threads)
        self.assertNotIn(owner, threads)
