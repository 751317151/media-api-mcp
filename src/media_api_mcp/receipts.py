"""Short-lived, local handles to already-created work. No prompts or API keys."""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from contextlib import suppress
from pathlib import Path

import keyring

from .local import is_link
from .settings import SERVICE, config_path

LIFETIME = 3600
STORE = SERVICE + "-transfers"


def directory() -> Path:
    return config_path().parent / "receipts"


def valid(code: str) -> bool:
    return bool(re.fullmatch("[0-9a-f]{32}", code))


def forget(code: str) -> None:
    if not valid(code):
        return
    if os.name != "nt":
        with suppress(Exception):
            keyring.delete_password(STORE, code)
    with suppress(OSError):
        (directory() / (code + ".dat")).unlink(missing_ok=True)


def files():
    folder = directory()
    if not folder.is_dir() or is_link(folder):
        return
    for p in folder.glob("*.dat"):
        if valid(p.stem) and not is_link(p):
            yield p


def expire() -> None:
    for p in files():
        with suppress(OSError):
            if time.time() - p.stat().st_mtime > LIFETIME:
                forget(p.stem)


def remember(out: Path, kind: str, value: str, profile: str = "", op: str = "", endpoint: str = "") -> str:
    if kind not in ("download", "poll") or not value or len(value) > 16384:
        return ""
    code = uuid.uuid4().hex
    try:
        folder = directory()
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if is_link(folder):
            return ""
        expire()
        data = json.dumps(
            dict(
                output=str(out),
                created=time.time(),
                kind=kind,
                value=value,
                profile=profile,
                operation=op,
                endpoint=endpoint,
            )
        )
        if os.name == "nt":
            import win32crypt

            blob = win32crypt.CryptProtectData(data.encode(), None, code.encode(), None, None, 1)
        else:
            # Only an opaque marker is stored on disk. Headless systems without a
            # credential backend can still complete a normal transfer.
            keyring.set_password(STORE, code, data)
            blob = b"os-keyring"
        with (folder / (code + ".dat")).open("xb") as f:
            f.write(blob)
        return code
    except Exception:
        forget(code)
        return ""


def recall(out: Path, code: str) -> dict | None:
    if not valid(code):
        return None
    try:
        p = directory() / (code + ".dat")
        if (
            is_link(p)
            or is_link(p.parent)
            or p.stat().st_size > 256 * 1024
            or time.time() - p.stat().st_mtime > LIFETIME
        ):
            return None
        if os.name == "nt":
            import win32crypt

            data = win32crypt.CryptUnprotectData(p.read_bytes(), code.encode(), None, None, 1)[1]
        else:
            data = keyring.get_password(STORE, code)
        obj = json.loads(data)
        if Path(obj["output"]) == out and 0 <= time.time() - obj["created"] <= LIFETIME:
            return obj
    except Exception:
        pass
    return None


def pending(out: Path) -> list[str]:
    return [p.stem for p in files() if recall(out, p.stem)]
