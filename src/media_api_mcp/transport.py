"""Provider requests and bounded, credential-free media transfers."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
import time
from contextlib import asynccontextmanager, nullcontext

import httpx

from .settings import Problem

LIMIT = 24 * 1024 * 1024
MAX_JSON = 96 * 1024 * 1024
THREADED_JSON = 1024 * 1024
REDIRECTS = {301, 302, 303, 307, 308}


class Transfer:
    def __init__(self):
        self.start = time.monotonic()
        self.stage = "Local checks"
        self.count = 0
        self.submitted = False
        self.codes = []
        self.saved: list[tuple[str, str]] = []
        self.warnings = []
        self.events = []
        self.label = ""

    def for_image(self, index: int) -> Transfer:
        """Keep concurrent byte counts separate, sharing only the event timeline."""
        child = Transfer()
        child.start, child.events = self.start, self.events
        child.label = f"Image {index} | "
        return child

    def mark(self, stage: str):
        self.stage = stage
        if len(self.events) < 256:
            self.events.append(f"{time.monotonic() - self.start:.2f}s {self.label}{stage}")

    def detail(self, exc: Exception) -> str:
        if isinstance(exc, Problem):
            message = str(exc)
        elif isinstance(exc, httpx.TimeoutException):
            message = "Network timeout (" + type(exc).__name__ + ")."
        elif isinstance(exc, TimeoutError):
            message = "Total time limit reached."
        elif isinstance(exc, httpx.HTTPError):
            message = "Transfer interrupted (" + type(exc).__name__ + ")."
        else:
            message = "Operation failed (" + type(exc).__name__ + ")."
        return f"{self.stage} after {time.monotonic() - self.start:.2f}s, {self.count} bytes. {message}"


class ImageRedirect(Exception):
    """Internal GET-only redirect, resolved against the original host, never the pinned IP."""


class PartialImage:
    def __init__(self):
        self.body = bytearray()
        self.size = None
        self.tag = None

    def headers(self):
        if not self.body or self.size is None:
            return {}
        start = max(0, len(self.body) - 128)
        fields = {"Range": f"bytes={start}-"}
        if self.tag:
            fields["If-Range"] = self.tag
        return fields

    async def consume(self, response, expected, trace):
        code = response.status_code
        enc = response.headers.get("content-encoding", "identity").lower()
        if enc != "identity":
            expected = None
        tag = response.headers.get("etag")
        if not tag or tag.startswith("W/"):
            tag = response.headers.get("last-modified")
        if code == 206:
            match = re.fullmatch(
                r"bytes ([0-9]{1,12})-([0-9]{1,12})/([0-9]{1,12})", response.headers.get("content-range", "")
            )
            if not self.body or not match or enc != "identity":
                raise Problem("Missing or invalid range metadata.")
            start, end, total = map(int, match.groups())
            if (
                total != self.size
                or start != max(0, len(self.body) - 128)
                or end >= total
                or end < len(self.body)
                or (expected is not None and expected != end - start + 1)
                or (tag and self.tag and self.tag != tag)
            ):
                raise Problem("Mismatched Content-Range or file version.")
        elif code == 200:
            # A server may ignore Range or return a new file. Start clean in either case.
            self.body.clear()
            self.size, self.tag, start = expected, tag, 0
        else:
            raise Problem(f"Unexpected download HTTP {code}.")
        cursor = start
        chunks = response.aiter_bytes().__aiter__()
        while True:
            try:
                async with asyncio.timeout(15 if cursor == start else 6):
                    chunk = await anext(chunks)
            except StopAsyncIteration:
                break
            if cursor == start:
                trace.mark(f"GET HTTP {code} receiving image")
            if cursor + len(chunk) > LIMIT or (self.size is not None and cursor + len(chunk) > self.size):
                raise Problem("Image exceeded its size limit or declared length.")
            overlap = min(len(chunk), len(self.body) - cursor)
            if self.body[cursor : cursor + overlap] != chunk[:overlap]:
                raise Problem("Image changed between requests. Overlapping bytes differ.")
            self.body.extend(chunk[overlap:])
            cursor += len(chunk)
            trace.count = len(self.body)
        if self.size is not None and len(self.body) != self.size:
            raise httpx.ReadError("incomplete transfer")
        trace.mark(f"GET HTTP {code} received {len(self.body)} bytes")
        return bytes(self.body)


def length(response: httpx.Response, maximum: int) -> int | None:
    size = response.headers.get("content-length", "")
    if not size:
        return None
    if not re.fullmatch("[0-9]{1,12}", size) or int(size) > maximum:
        raise Problem("Response length exceeds the configured limit or is invalid.")
    return int(size)


@asynccontextmanager
async def http_client(timeout: httpx.Timeout):
    # Initializing an HTTPS client can synchronously load the system certificate bundle.
    client = await asyncio.to_thread(
        httpx.AsyncClient, trust_env=False, timeout=timeout, follow_redirects=False
    )
    async with client:
        yield client


def provider_client():
    """A task owns its provider pool. Downloads never enter this pool."""
    return http_client(httpx.Timeout(600, connect=15, write=45, pool=15))


async def api_call(
    method: str,
    url: str,
    headers: dict,
    trace: Transfer,
    *,
    client: httpx.AsyncClient | None = None,
    **kwargs,
) -> dict | list | bytes:
    # Endpoints come only from an explicit local profile. Never repeat a submission or
    # follow a redirect with API credentials. GET may only target a configured poll path.
    trace.count = 0
    pool = nullcontext(client) if client is not None else provider_client()
    async with pool as client:
        # Requests in this pool are sequential. Keep connection reuse independent of cookies.
        client.cookies.clear()
        fields = {
            **headers,
            "Accept-Encoding": "identity",
            "Accept": "application/json, image/png, image/jpeg, image/webp",
        }
        if method == "POST":
            trace.mark("Prepare provider request")
            request = await asyncio.to_thread(client.build_request, method, url, headers=fields, **kwargs)
            trace.submitted = True
        else:
            request = client.build_request(method, url, headers=fields, **kwargs)
        trace.mark(method + " waiting for response headers")
        res = await client.send(request, stream=True)
        try:
            trace.mark(f"{method} HTTP {res.status_code} reading response")
            if not res.is_success:
                raise Problem(f"Provider returned HTTP {res.status_code}.")
            binary = res.headers.get("Content-Type", "").split(";")[0].lower().strip().startswith("image/")
            cap = LIMIT if binary else MAX_JSON
            length(res, cap)
            buf = bytearray()
            async for chunk in res.aiter_bytes():
                if len(buf) + len(chunk) > cap:
                    raise Problem("Provider response too large.")
                buf.extend(chunk)
                trace.count = len(buf)
            if binary:
                return bytes(buf)
            trace.mark("Decode provider JSON")
            try:
                if len(buf) >= THREADED_JSON:
                    parsed = await asyncio.to_thread(json.loads, buf)
                else:
                    parsed = json.loads(buf)
            except (UnicodeError, ValueError):
                raise Problem("Invalid JSON. Check the response mapping or image content type.") from None
            if not isinstance(parsed, (list, dict)):
                raise Problem("Expected an object, an array or a binary image response.")
            return parsed
        finally:
            await res.aclose()


async def get_part(client, url, host, address, partial, trace):
    trace.mark("GET waiting for response headers")
    headers = {
        "Host": url.netloc.decode("ascii"),
        "Accept": "image/*",
        "Accept-Encoding": "identity",
        **partial.headers(),
    }
    async with client.stream(
        "GET", url.copy_with(host=str(address)), headers=headers, extensions={"sni_hostname": host}
    ) as response:
        code = response.status_code
        if code in REDIRECTS and response.headers.get("location"):
            raise ImageRedirect(response.headers["location"])
        trace.mark(f"GET HTTP {code}")
        if not response.is_success:
            raise Problem(f"Download returned HTTP {code}.")
        return await partial.consume(response, length(response, LIMIT), trace)


async def download(raw: str, trace: Transfer, redirects: int = 0) -> bytes:
    if not isinstance(raw, str) or not raw or len(raw) > 16384:
        raise Problem("Missing or invalid image URL.")
    url = httpx.URL(raw)
    if url.scheme != "https" or not url.host or url.port not in (None, 443) or url.userinfo:
        raise Problem("Downloads require public HTTPS on port 443 without user information.")
    host = url.raw_host.decode("ascii")
    trace.mark("Validating download host")
    infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    ips = [ipaddress.ip_address(addr[4][0]) for addr in infos]
    if not ips or any(not ip.is_global or ip.is_multicast or ip.is_reserved for ip in ips):
        raise Problem("The image URL does not resolve to public addresses.")
    addresses = list(dict.fromkeys(ip for ip in ips if ip.version == 4)) or ips
    partial = PartialImage()
    stalled = 0
    trace.count = 0
    # Pin the validated address, preserving Host, certificate and SNI checks. Use a
    # separate connection on each hop so no auth, cookies or proxy state can follow.
    for attempt in range(24):
        before = len(partial.body)
        try:
            async with http_client(httpx.Timeout(25, connect=12)) as client:
                return await get_part(client, url, host, addresses[attempt % len(addresses)], partial, trace)
        except ImageRedirect as redir:
            if redirects >= 3:
                raise Problem("Too many image redirects.") from None
            return await download(str(url.join(redir.args[0])), trace, redirects + 1)
        except (httpx.TimeoutException, httpx.ReadError, httpx.RemoteProtocolError, TimeoutError) as exc:
            trace.count = len(partial.body)
            stalled = stalled + 1 if trace.count <= before else 0
            trace.mark(f"GET interruption {attempt + 1} ({type(exc).__name__}), kept {trace.count} bytes")
            if stalled >= 3 or attempt >= 23:
                raise Problem("Image download stalled. Try the recovery receipt.") from None
            if partial.size is None:
                partial.body.clear()
            await asyncio.sleep(0.2 * (1 + stalled))
    raise Problem("Image transfer incomplete.")
