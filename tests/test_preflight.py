"""Catch unusable profiles before a paid submission."""

import contextlib
import io
import json
import threading
from unittest.mock import patch

from media_api_mcp import adapters, cli, server, settings

from .support import Case


class TestPreflight(Case):
    def doctor(self):
        self.save()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return cli.main(["doctor"])

    def test_reject_unreachable_first_poll(self):
        queue = self.cfg["profiles"]["queue"]
        queue["timeout"] = 10
        queue["images"]["generate"]["poll"]["interval"] = 12
        self.assertNotEqual(self.doctor(), 0, "First poll comes after the profile deadline")
        with self.assertRaisesRegex(settings.Problem, "poll.interval.*timeout"):
            settings.load()

    def test_reject_blank_poll_mappings_and_states(self):
        generate = self.cfg["profiles"]["queue"]["images"]["generate"]
        for key, value in (("id", " "), ("state", "  "), ("ready", []), ("failed", [" "])):
            with self.subTest(key=key), patch.dict(generate["poll"], {key: value}):
                self.assertNotEqual(self.doctor(), 0)
        generate["result"] = {"url": " ", "base64": ""}
        self.assertNotEqual(self.doctor(), 0)

    def test_reject_prompt_in_key_only(self):
        self.studio["images"]["generate"]["body"] = {"{{prompt}}": "constant"}
        self.assertNotEqual(self.doctor(), 0, "Template keys are never rendered")

    def test_reject_missing_response_format(self):
        self.studio["images"]["response_format"] = "omit"
        self.studio["images"]["generate"]["body"] = {"prompt": "{{prompt}}", "fmt": "{{response_format}}"}
        self.assertNotEqual(self.doctor(), 0, "Template requires an omitted variable")

    def test_valid_sample_configuration(self):
        self.assertEqual(self.doctor(), 0)
        self.assertFalse(self.calls)

    async def test_invalid_profiles_block_submissions(self):
        generate = self.studio["images"]["generate"]
        for bad in (
            {"body": {"{{prompt}}": "constant"}},
            {"body": {"text": "{{prompt}}", "sources": "{{images}}"}},
            {"poll": {"path": "jobs/{id}", "interval": 10}},
            {"poll": {"path": "jobs/{id}", "ready": ["done"], "failed": ["done"]}},
        ):
            with self.subTest(bad=bad):
                self.studio["timeout"] = 10
                self.studio["images"]["generate"] = {**generate, **bad}
                self.assertNotEqual(self.doctor(), 0)
                result = await self.generate()
                self.assertTrue(result.isError)
                self.assertFalse(result.structuredContent["submitted"])
                self.assertFalse(self.calls)

    def test_image_variables_need_json_edit_and_rendered_values(self):
        edit = self.studio["images"]["edit"]
        for transport, body in (
            ("json", {"text": "{{prompt}}", "{{image}}": "constant"}),
            ("multipart", {"text": "{{prompt}}", "file": "{{data_uri}}"}),
            ("json", {"text": "{{prompt}}", "mime": "{{image_mime}}"}),
        ):
            with self.subTest(transport=transport, body=body):
                edit.update(transport=transport, body=body)
                self.assertNotEqual(self.doctor(), 0)

    async def test_nested_values_and_valid_mixed_template(self):
        self.studio["images"]["edit"].update(
            transport="json",
            body={
                "instructions": ["edit {{prompt}}"],
                "input": {"first": "{{image}}", "sources": "{{data_uris}}"},
            },
        )
        self.assertEqual(self.doctor(), 0)
        (self.root / "test.png").write_bytes(self.blob)
        result = await server.media_edit_image("demo", ["test.png"] * 2)
        self.assertFalse(result.isError, result.content[0].text)
        body = json.loads(self.calls[0].content)
        self.assertEqual(body["instructions"], ["edit demo"])
        self.assertEqual(body["input"]["first"], self.b64)
        self.assertEqual(body["input"]["sources"], ["data:image/png;base64," + self.b64] * 2)

    async def test_array_placeholder_in_key_cannot_drop_extra_images(self):
        self.studio["images"]["edit"].update(
            transport="json", body={"text": "{{prompt}}", "{{images}}": "{{image}}"}
        )
        self.save()
        (self.root / "test.png").write_bytes(self.blob)
        with patch("media_api_mcp.adapters.base64.b64encode") as encode:
            result = await server.media_edit_image("demo", ["test.png"] * 2)
        self.assertTrue(result.isError)
        self.assertFalse(self.calls)
        encode.assert_not_called()

    async def test_unknown_variable_does_not_expose_template_in_error(self):
        self.studio["images"]["generate"]["body"] = {"extra": "{{PRIVATE}}", "text": "{{prompt}}"}
        self.save()
        result = await self.generate()
        self.assertTrue(result.isError)
        self.assertIn("Unknown template variable", result.content[0].text)
        self.clean(result)
        self.assertFalse(self.calls)

    async def test_async_job_needs_a_result_map_but_raw_response_does_not(self):
        queue = self.cfg["profiles"]["queue"]["images"]["generate"]
        queue["result"] = {"url": "", "base64": ""}
        self.assertNotEqual(self.doctor(), 0)
        self.assertTrue((await self.generate(profile="queue")).isError)
        self.assertFalse(self.calls)
        queue.pop("result")
        self.studio["images"]["generate"]["result"] = {"url": "", "base64": ""}
        self.assertEqual(self.doctor(), 0)

    async def test_edit_body_preparation_runs_off_the_event_loop(self):
        (self.root / "test.png").write_bytes(self.blob)
        self.reply = {"items": [{"image": self.b64}]}
        owner = threading.get_ident()
        prepare = adapters.request

        def observe(*args, **kwargs):
            self.assertNotEqual(threading.get_ident(), owner)
            return prepare(*args, **kwargs)

        with patch.object(adapters, "request", side_effect=observe):
            result = await server.media_edit_image("test", ["test.png"], profile="inline")
        self.assertFalse(result.isError, result.content[0].text)
        self.assertEqual(len(self.calls), 1)
        self.assertIn("application/json", self.calls[0].headers["Content-Type"])

    async def test_missing_credentials_block_edit_before_image_reads(self):
        with (
            patch("media_api_mcp.server.auth_headers", side_effect=settings.Problem("No credentials.")),
            patch("media_api_mcp.images.inputs_for", return_value=[]) as inputs,
        ):
            result = await server.media_edit_image("demo", ["test.png"])
        self.assertTrue(result.isError)
        self.assertFalse(result.structuredContent["submitted"])
        inputs.assert_not_called()
        self.assertFalse(self.calls)
