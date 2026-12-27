"""Offline fixtures. No working credentials, no external network and no real project output."""

import asyncio
import base64
import io
import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image

from media_api_mcp import receipts, server, settings

ROOT = Path(__file__).resolve().parents[1]


def png():
    buf = io.BytesIO()
    data = bytes((i * i // 7 + i * 11) % 256 for i in range(3072))
    Image.frombytes("RGB", (32, 32), data).save(buf, format="PNG")
    return buf.getvalue()


class Case(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.config = self.base / "settings" / "config.json"
        self.config.parent.mkdir()
        self.root = self.base / "example project"
        self.root.mkdir()
        (self.root / "project.godot").touch()
        self.out = self.root / "art_source" / "images"
        self.token = uuid.uuid4().hex
        self.enterContext(
            patch.dict(os.environ, {"MEDIA_API_CONFIG": str(self.config), "QUEUE_API_KEY": self.token})
        )
        self.enterContext(patch.object(Path, "cwd", return_value=self.root))
        self.cfg = json.loads((ROOT / "examples" / "profiles.json").read_text("utf-8"))
        self.studio = self.cfg["profiles"]["studio"]
        self.studio["images"]["max_count"] = 3
        self.save()
        self.blob = png()
        self.b64 = base64.b64encode(self.blob).decode()
        self.calls = []
        self.reply = {"data": [{"b64_json": self.b64}]}
        self.secrets = {}
        self.enterContext(
            patch(
                "keyring.get_password",
                side_effect=lambda service, key: (
                    self.token if service == settings.SERVICE else self.secrets.get(key)
                ),
            )
        )
        self.enterContext(
            patch(
                "keyring.set_password",
                side_effect=lambda service, key, data: self.secrets.update({key: data}),
            )
        )
        self.enterContext(
            patch("keyring.delete_password", side_effect=lambda service, key: self.secrets.pop(key, None))
        )
        self.enterContext(
            patch.object(
                asyncio.get_running_loop(),
                "getaddrinfo",
                return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
            )
        )
        self.client = httpx.AsyncClient

        async def mock(req):
            self.calls.append(req)
            response = self.reply(req) if callable(self.reply) else self.reply
            if isinstance(response, Exception):
                raise response
            return response if isinstance(response, httpx.Response) else httpx.Response(200, json=response)

        self.enterContext(
            patch.object(
                httpx,
                "AsyncClient",
                side_effect=lambda **kw: self.client(transport=httpx.MockTransport(mock), **kw),
            )
        )

    def save(self):
        self.config.write_text(json.dumps(self.cfg), encoding="utf-8")

    async def generate(self, **kw):
        return await server.media_generate_image(kw.pop("prompt", "test"), **kw)

    def clean(self, result):
        self.assertNotIn(self.token, str(result))
        self.assertNotIn("PRIVATE", str(result))
        self.assertNotIn("example.com", str(result))

    def only_our_project(self):
        return receipts.pending(self.out)
