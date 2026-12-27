"""Image validation, privacy-preserving input preparation and project-local delivery."""

from __future__ import annotations

import asyncio
import base64
import io
import uuid
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from mcp import types
from PIL import Image

from . import receipts
from .adapters import Asset, Input
from .local import is_link, write_file
from .settings import Problem
from .transport import LIMIT, Transfer, download

FORMATS = {"PNG": ("image/png", "png"), "JPEG": ("image/jpeg", "jpg"), "WEBP": ("image/webp", "webp")}
MAX_PIXELS = 16_777_216
MAX_INPUT = 4
MAX_DOWNLOADS = 2


def inspect_image(data: bytes, preview: bool = False):
    if not data or len(data) > LIMIT:
        raise Problem("Empty or oversized image.")
    try:
        with Image.open(io.BytesIO(data), formats=tuple(FORMATS)) as img:
            if img.width * img.height > MAX_PIXELS or getattr(img, "is_animated", False):
                raise Problem("Images must be static and at most 16,777,216 pixels.")
            details = (img.width, img.height, *FORMATS[img.format])
            img.verify()
        thumb = None
        with Image.open(io.BytesIO(data), formats=tuple(FORMATS)) as img:
            img.load()
            if preview:
                img.thumbnail((896, 896))
                buf = io.BytesIO()
                img.convert("RGB").save(buf, format="JPEG", quality=88)
                thumb = types.ImageContent(
                    type="image",
                    mimeType="image/jpeg",
                    data=base64.b64encode(buf.getvalue()).decode("ascii"),
                )
        return details, thumb
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise Problem("Invalid image. Expected a complete PNG, JPEG or WebP file.") from None


def inputs_for(root: Path, paths: list[str]) -> list[Input]:
    if not 1 <= len(paths) <= MAX_INPUT:
        raise Problem("Pass one to four local project images.")
    result = []
    remaining = LIMIT
    for relative in paths:
        part = Path(relative)
        if (
            part.is_absolute()
            or part.drive
            or ":" in relative
            or ".." in part.parts
            or not part.parts
            or any(x.startswith(".") for x in part.parts)
        ):
            raise Problem("Use project-relative image paths, without hidden folders or traversal.")
        path = root / part
        if (
            not path.is_file()
            or path.resolve() != path
            or is_link(path)
            or not path.resolve().is_relative_to(root)
            or path.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp")
        ):
            raise Problem("Input must be a regular PNG, JPEG or WebP file inside the project.")
        with path.open("rb") as f:
            data = f.read(remaining + 1)
        remaining -= len(data)
        if remaining < 0:
            raise Problem("Combined image inputs exceed 24 MiB.")
        (_, _, mime, extension), _ = inspect_image(data)
        result.append(Input(mime, extension, data))
    return result


def decode(encoded: str) -> bytes:
    if encoded.startswith("data:image/"):
        encoded = encoded.partition(";base64,")[2]
    if not encoded or len(encoded) > LIMIT * 4 // 3 + 4:
        raise Problem("Missing or oversized Base64 image.")
    try:
        return base64.b64decode(encoded, validate=True)
    except ValueError:
        raise Problem("Invalid Base64 image data.") from None


def validated_inline(asset: Asset, preview: bool):
    data = decode(asset.value) if asset.kind == "base64" else asset.value
    return data, inspect_image(data, preview)


async def read_image(asset: Asset, index: int, trace: Transfer, preview: bool, decoder: asyncio.Lock):
    if asset.kind == "invalid":
        raise Problem("Expected an image URL or Base64 string at this position.")
    if asset.kind != "url":
        trace.mark(f"Validate image {index}")
        try:
            async with decoder:
                return await asyncio.to_thread(validated_inline, asset, preview)
        except Problem:
            if not asset.fallback:
                raise
            trace.mark(f"Invalid inline image {index}. Trying its download URL")
    data = await download(asset.download_url, trace)
    trace.mark(f"Validate image {index}")
    async with decoder:
        return data, await asyncio.to_thread(inspect_image, data, preview)


@dataclass
class Delivery:
    """One result slot. The batch keeps these in provider order as transfers finish."""

    index: int
    asset: Asset
    ticket: str = ""
    saved: tuple[str, str] | None = None
    thumb: types.ImageContent | None = None
    error: str = ""

    def save(self, out, stamp, data, details, thumb, trace, progress):
        width, height, _, extension = details
        path = write_file(out, f"{stamp}-{self.index}.{extension}", data)
        self.saved = (f"{width}x{height}", str(path))
        self.thumb = thumb
        if self.ticket:
            receipts.retire(trace, self.ticket)
        elif progress:
            progress.record(out, self.asset.position, trace)


def prepare_deliveries(assets, out, trace, code, progress, claims) -> list[Delivery]:
    # Save download handles before the first GET so a timeout cannot lose later URLs.
    work = []
    flat = all(len(item.position) == 1 for item in assets)
    for index, asset in enumerate(assets, 1):
        if progress and asset.position in progress.covered:
            continue
        item = Delivery(asset.position[0] + 1 if flat else index, asset)
        if asset.download_url.startswith("https://"):
            item.ticket = code or receipts.track(trace, out, "download", asset.download_url, claims=claims)
            if item.ticket and not code and progress:
                progress.record(out, asset.position, trace)
        work.append(item)
    return work


async def deliver(
    assets: list[Asset],
    out: Path,
    trace: Transfer,
    preview: bool,
    code: str = "",
    *,
    progress: receipts.PollProgress | None = None,
):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:12]
    with ExitStack() as claims:
        work = await receipts.commit(prepare_deliveries, assets, out, trace, code, progress, claims)
        # Overlap independent downloads while decoding at most one full-size image per batch.
        parallel = len(work) > 1 and any(item.asset.download_url for item in work)
        slots = asyncio.Semaphore(MAX_DOWNLOADS)
        decoder = asyncio.Lock()
        writer = asyncio.Lock()

        async def process(item: Delivery):
            current = trace.for_image(item.index) if parallel else trace
            async with slots:
                try:
                    current.mark(f"Read image {item.index}")
                    data, (details, thumb) = await read_image(
                        item.asset, item.index, current, preview, decoder
                    )
                    current.mark(f"Save image {item.index}")
                    # Serialize writes and their updates to the shared batch checkpoint.
                    async with writer:
                        await receipts.commit(item.save, out, stamp, data, details, thumb, trace, progress)
                except Exception as exc:
                    item.error = f"Image {item.index}. " + current.detail(exc)

        try:
            if parallel:
                trace.mark("Deliver image batch")
                # Do not let slow URLs occupy both slots before we save inline data.
                # Only change scheduling order. The result always iterates over work.
                queue = sorted(work, key=lambda item: (item.asset.kind == "url", bool(item.asset.fallback)))
                async with asyncio.TaskGroup() as group:
                    tasks = [group.create_task(process(item)) for item in queue]
                # TaskGroup treats a child cancellation as normal completion.
                for task in tasks:
                    task.result()
            else:
                for item in work:
                    await process(item)
        finally:
            trace.saved.extend(item.saved for item in work if item.saved)
        return [item.error for item in work if item.error], [item.thumb for item in work if item.thumb]
