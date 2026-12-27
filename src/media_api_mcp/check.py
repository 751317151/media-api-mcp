"""Protocol smoke test. Launch a separate server using only a loopback mock API."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from threading import Thread

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from PIL import Image

from .settings import Problem, starter


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        self.server.posts.append(self.path)
        data = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if (
            "Authorization" in self.headers
            or self.path != "/v1/images/generations"
            or json.loads(data).get("prompt") != "offline self-test"
        ):
            self.send_error(400)
            return
        reply = json.dumps({"data": [{"b64_json": base64.b64encode(self.server.sample).decode()}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *args):
        pass


async def test_session(base: Path, httpd):
    projects = [base / "project A", base / "project B"]
    for project in projects:
        project.mkdir()
    active = projects[:1]

    async def roots(_):
        return types.ListRootsResult(roots=[types.Root(uri=path.as_uri()) for path in active])

    path = base / "settings" / "config.json"
    path.parent.mkdir()
    cfg = starter(f"http://127.0.0.1:{httpd.server_port}/v1", "test", auth="none")
    path.write_text(cfg.model_dump_json(), encoding="utf-8")
    params = StdioServerParameters(
        command=os.path.abspath(sys.executable),
        args=["-I", "-B", "-m", "media_api_mcp", "serve"],
        cwd=base,
        env={"MEDIA_API_CONFIG": str(path)},
    )
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer, list_roots_callback=roots) as session:
            await session.initialize()
            tools = {t.name: t for t in (await session.list_tools()).tools}
            if set(tools) != {"media_status", "media_generate_image", "media_edit_image", "media_recover"}:
                raise Problem("Unexpected tools/list response.")
            if set(tools["media_generate_image"].inputSchema["required"]) != {"prompt"}:
                raise Problem("Unexpected input schema.")
            print("tools/list OK", ", ".join(sorted(tools)))
            for project in projects:
                active[:] = [project]
                result = await session.call_tool("media_status", {})
                expected = project / "art_source" / "images"
                if (
                    result.isError
                    or result.structuredContent.get("output") != str(expected)
                    or expected.exists()
                ):
                    raise Problem("MCP roots or read-only status check failed.")
            active[:] = projects
            for bad in ({}, {"project_dir": str(base)}):
                result = await session.call_tool(
                    "media_generate_image", {"prompt": "offline self-test", **bad}
                )
                if not result.isError:
                    raise Problem("Ambiguous or out-of-workspace project accepted.")
            result = await session.call_tool(
                "media_generate_image",
                dict(prompt="offline self-test", project_dir=str(projects[1]), preview=False),
            )
            if result.isError or len(result.structuredContent["files"]) != 1:
                raise Problem("Mock API round-trip failed.")
            image = Path(result.structuredContent["files"][0])
            if (
                image.parent != expected
                or image.read_bytes() != httpd.sample
                or httpd.posts != ["/v1/images/generations"]
            ):
                raise Problem("Unexpected file output or submission count.")
            print("tools/call OK | two MCP roots | one local mock POST | image verified")


def self_test():
    sample = BytesIO()
    Image.new("RGB", (8, 8), (55, 101, 234)).save(sample, "PNG")
    with tempfile.TemporaryDirectory() as temp, ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.posts = []
        server.sample = sample.getvalue()
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            asyncio.run(test_session(Path(temp).resolve(), server))
        except Exception:
            raise Problem(
                "Self-test failed. Confirm package installation, stdio access and loopback connectivity."
            ) from None
        finally:
            server.shutdown()
            thread.join()
    print("PASS | no provider request | temporary project removed")
