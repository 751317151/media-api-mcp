"""Short-lived, local handles to already-created work. No prompts or API keys."""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
import uuid
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

import keyring

from .local import is_link
from .settings import SERVICE, Problem, config_path

LIFETIME = 3600
# Host/guest clock synchronization can move the wall clock back between write and read.
CLOCK_SKEW = 60
STORE = SERVICE + "-transfers"


async def commit(operation, *args, **kwargs):
    """Keep claims until the blocking file or credential-store transaction has finished."""
    worker = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        # A second cancellation must not interrupt receipt cleanup either.
        while not worker.done():
            with suppress(asyncio.CancelledError):
                await asyncio.wait((worker,))
        if not worker.cancelled():
            worker.exception()  # Consume any worker error while preserving the caller's cancellation.
        raise


def directory() -> Path:
    return config_path().parent / "receipts"


def valid(code: str) -> bool:
    return bool(re.fullmatch("[0-9a-f]{32}", code))


@contextmanager
def claim(code: str):
    """Hold one receipt across processes. Closing the file also releases a crashed owner's lock."""
    folder = directory()
    if not valid(code) or not folder.is_dir() or is_link(folder):
        raise Problem("No matching receipt. Check project, expiry and provider history.")
    path = folder / (code + ".lock")
    if is_link(path):
        raise Problem("Receipt lock unavailable.")
    with ExitStack() as stack:
        try:
            lock = stack.enter_context(path.open("a+b"))
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Problem("Receipt is in use or unavailable. Check media_status before retrying.") from None
        try:
            yield
        finally:
            # Keep the same lock file while a receipt is pending, even between attempts.
            stack.close()
            with suppress(OSError):
                if not path.with_suffix(".dat").exists():
                    path.unlink(missing_ok=True)


def forget(code: str) -> bool:
    if not valid(code):
        return False
    if os.name != "nt":
        with suppress(Exception):
            keyring.delete_password(STORE, code)
    path = directory() / (code + ".dat")
    done = path.with_suffix(".done")
    try:
        path.unlink(missing_ok=True)
    except OSError:
        # Windows can deny deletion while media_status is reading this file.
        # Block replay now and retry cleanup on the next expiry pass.
        try:
            done.touch(exist_ok=False)
        except FileExistsError:
            pass
        except OSError:
            return False
        return True
    with suppress(OSError):
        done.unlink(missing_ok=True)
    return True


def retire(trace, code: str) -> None:
    if not forget(code):
        trace.warnings.append(f"Could not clear completed receipt {code}. Do not recover it again.")
    trace.codes.remove(code)


def files():
    folder = directory()
    if not folder.is_dir() or is_link(folder):
        return
    for p in folder.glob("*.dat"):
        if valid(p.stem) and not is_link(p):
            yield p


def expire() -> None:
    for p in files():
        with suppress(OSError, Problem):
            if time.time() - p.stat().st_mtime > LIFETIME or p.with_suffix(".done").exists():
                with claim(p.stem):
                    forget(p.stem)


def _protect(code: str, entry: dict) -> bytes:
    data = json.dumps(entry)
    if os.name == "nt":
        import win32crypt

        return win32crypt.CryptProtectData(data.encode(), None, code.encode(), None, None, 1)
    # Headless systems without a keyring can still complete an ordinary transfer.
    keyring.set_password(STORE, code, data)
    if keyring.get_password(STORE, code) != data:
        raise Problem("Recovery receipt readback failed.")
    return b"os-keyring"


def remember(
    out: Path,
    kind: str,
    value: str,
    profile: str = "",
    op: str = "",
    endpoint: str = "",
    *,
    claims: ExitStack | None = None,
    n: int | None = None,
) -> str:
    if kind not in ("download", "poll") or not value or len(value) > 16384:
        return ""
    code = uuid.uuid4().hex
    try:
        folder = directory()
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if is_link(folder):
            return ""
        expire()
        if claims is not None:
            claims.enter_context(claim(code))
        entry = dict(
            output=str(out),
            created=time.time(),
            kind=kind,
            value=value,
            profile=profile,
            operation=op,
            endpoint=endpoint,
        )
        if n is not None:
            entry["n"] = n
        blob = _protect(code, entry)
        with (folder / (code + ".dat")).open("xb") as f:
            f.write(blob)
        return code
    except Exception:
        forget(code)
        return ""


def track(trace, *args, **kwargs) -> str:
    """Record the handle before returning from a worker, even if the caller timed out."""
    code = remember(*args, **kwargs)
    if code:
        trace.codes.append(code)
    else:
        warning = "Could not store a local recovery receipt. Check provider history if interrupted."
        if warning not in trace.warnings:
            trace.warnings.append(warning)
    return code


def recall(out: Path, code: str) -> dict | None:
    if not valid(code):
        return None
    try:
        p = directory() / (code + ".dat")
        if (
            is_link(p)
            or is_link(p.parent)
            or p.with_suffix(".done").exists()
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
        if Path(obj["output"]) == out and -CLOCK_SKEW <= time.time() - obj["created"] <= LIFETIME:
            return obj
    except Exception:
        pass
    return None


def checkpoint(out: Path, code: str, covered: set[tuple[int, ...]], mapping: dict[str, str]) -> bool:
    """Replace a claimed poll receipt without extending its original lifetime."""
    try:
        entry = recall(out, code)
        if not entry or entry["kind"] != "poll":
            return False
        entry["covered"] = sorted(covered)
        entry["mapping"] = mapping
        blob = _protect(code, entry)
        if os.name == "nt":
            path = directory() / (code + ".dat")
            temp = tempfile.NamedTemporaryFile(dir=path.parent, suffix=".part", delete=False)
            try:
                with temp:
                    temp.write(blob)
                os.utime(temp.name, (entry["created"], entry["created"]))
                os.replace(temp.name, path)
            finally:
                Path(temp.name).unlink(missing_ok=True)
        return True
    except Exception:
        return False


@dataclass
class PollProgress:
    """Only positions without a file or a separate download receipt need another poll."""

    code: str
    expected: int
    covered: set[tuple[int, ...]]
    mapping: dict[str, str]
    persisted: bool = True

    def record(self, out: Path, position: tuple[int, ...], trace) -> None:
        self.covered.add(position)
        if self.complete:
            # Every slot is saved or independently recoverable, even on abrupt exit.
            retire(trace, self.code)
        else:
            self.persisted = checkpoint(out, self.code, self.covered, self.mapping)

    async def ensure_persisted(self, out: Path) -> bool:
        return self.persisted or await commit(checkpoint, out, self.code, self.covered, self.mapping)

    @property
    def complete(self) -> bool:
        return len(self.covered) == self.expected


def pending(out: Path) -> list[str]:
    return [p.stem for p in files() if recall(out, p.stem)]
