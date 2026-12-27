"""Image validation, privacy-preserving input preparation and project-local delivery."""

from __future__ import annotations

import asyncio
import base64
import io
import uuid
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


async def deliver(assets: list[Asset], out: Path, trace: Transfer, preview: bool, code: str = ""):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:12]
    tickets = []
    for asset in assets:
        ticket = ""
        if asset.kind == "url" and asset.value.startswith("https://"):
            ticket = code or receipts.remember(out, "download", asset.value)
            if ticket and ticket not in trace.codes:
                trace.codes.append(ticket)
        tickets.append(ticket)
    errors = []
    thumbs = []
    for index, (asset, ticket) in enumerate(zip(assets, tickets), 1):
        try:
            trace.mark("Read image " + str(index))
            if asset.kind == "url":
                data = await download(asset.value, trace)
            elif asset.kind == "base64":
                data = decode(asset.value)
            else:
                data = asset.value
            trace.mark("Validate image " + str(index))
            (width, height, _, extension), thumb = await asyncio.to_thread(inspect_image, data, preview)
            trace.mark("Save image " + str(index))
            path = write_file(out, f"{stamp}-{index}.{extension}", data)
            trace.saved.append(f"{width}x{height}  {path}")
            if ticket:
                receipts.forget(ticket)
                trace.codes.remove(ticket)
            if thumb:
                thumbs.append(thumb)
        except Exception as exc:
            errors.append(f"Image {index}. " + trace.detail(exc))
    return errors, thumbs
