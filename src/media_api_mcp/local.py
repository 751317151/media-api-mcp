"""Credential lookup and per-project filesystem policy. Never infer config from a repository."""

from __future__ import annotations

import asyncio
import os
import re
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

import keyring
from mcp import types

from .settings import SERVICE, Problem, Profile, config_path

MARKERS = (
    ".git",
    ".hg",
    "project.godot",
    "pyproject.toml",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "AGENTS.md",
    "CMakeLists.txt",
    "pom.xml",
    "composer.json",
    "deno.json",
    "Assets/Scenes",
)


def key_account(name: str, profile: Profile) -> str:
    # Editing a profile to point at another service never reuses a stored key implicitly.
    return name + "@" + profile.base_url.rstrip("/")


def check_secret(value: str | None) -> str:
    if not value or len(value) > 4096 or not all("!" <= ch <= "~" for ch in value):
        raise Problem(
            "Missing or invalid API key. Run media-api-mcp set-key or set the configured environment variable."
        )
    return value


def set_secret(name: str, profile: Profile, value: str) -> None:
    value = check_secret(value)
    if profile.auth.type == "none" or profile.auth.key_env:
        raise Problem("This profile does not use the OS credential store. Check auth.type and auth.key_env.")
    try:
        account = key_account(name, profile)
        keyring.set_password(SERVICE, account, value)
        if keyring.get_password(SERVICE, account) != value:
            raise Problem("Credential readback failed.")
    except Exception:
        raise Problem("No usable OS credential store. Configure auth.key_env instead.") from None


def auth_headers(name: str, profile: Profile) -> dict[str, str]:
    if profile.auth.type == "none":
        return {}
    try:
        value = (
            os.environ.get(profile.auth.key_env)
            if profile.auth.key_env
            else keyring.get_password(SERVICE, key_account(name, profile))
        )
    except Exception:
        raise Problem("Cannot access OS credentials. Use auth.key_env on a headless system.") from None
    value = check_secret(value)
    if profile.auth.type == "bearer":
        return {"Authorization": "Bearer " + value}
    return {profile.auth.header: value}


def directory(value: str | Path) -> Path:
    try:
        path = Path(value)
        if not path.is_absolute() or str(value).startswith(("\\\\", "//")):
            raise Problem("project_dir must be an absolute local path.")
        path = path.resolve(strict=True)
        install = Path(__file__).resolve().parent
        if (
            not path.is_dir()
            or path == Path.home()
            or path.parent == path
            or path.is_relative_to(install)
            or path.is_relative_to(config_path().parent)
            or (os.name == "nt" and len(path.drive) != 2)
        ):
            raise Problem("Choose a dedicated project directory outside the server and config folders.")
        return path
    except (ValueError, RuntimeError, OSError):
        raise Problem("Project directory unavailable.") from None


async def roots(ctx) -> list[Path]:
    if ctx is None:
        return []
    session = ctx.request_context.session
    if not session.check_client_capability(types.ClientCapabilities(roots=types.RootsCapability())):
        return []
    try:
        items = (await asyncio.wait_for(session.list_roots(), timeout=5)).roots
    except Exception:
        raise Problem("MCP roots unavailable. Reconnect your client.") from None
    found = []
    for item in items:
        uri = urlsplit(str(item.uri))
        if uri.scheme != "file" or uri.netloc not in ("", "localhost"):
            continue
        try:
            candidate = directory(url2pathname(uri.path))
        except (Problem, ValueError, OSError):
            continue
        if candidate not in found:
            found.append(candidate)
    if items and not found:
        raise Problem("No usable local MCP roots.")
    return found


def is_link(path: Path) -> bool:
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def safe_output(root: Path, relative: str, create: bool = False) -> Path:
    try:
        out = root
        for part in relative.split("/"):
            if not re.fullmatch("[A-Za-z0-9_-]{1,64}", part):
                raise Problem("Invalid output path.")
            out = out / part
            if is_link(out) or out.resolve() != out or (out.exists() and not out.is_dir()):
                raise Problem("Output must be a local folder without symlinks.")
            if create:
                out.mkdir(exist_ok=True)
        if create:
            with tempfile.TemporaryFile(dir=out) as f:
                f.write(b"check")
        return out
    except (ValueError, RuntimeError, OSError):
        raise Problem("Output folder cannot be used. Check write permissions.") from None


async def workspace(project_dir: str, ctx, relative: str, write: bool = False) -> tuple[Path, Path]:
    advertised = await roots(ctx)
    if project_dir:
        root = directory(project_dir)
        if advertised and not any(root.is_relative_to(p) for p in advertised):
            raise Problem("Project outside client workspace.")
    elif len(advertised) == 1:
        root = advertised[0]
    elif advertised:
        raise Problem("Multiple workspace roots. Set project_dir explicitly.")
    else:
        cwd = Path.cwd().resolve()
        base = next((p for p in (cwd, *cwd.parents) if any((p / m).exists() for m in MARKERS)), None)
        if base is None:
            raise Problem("No project detected. Pass the absolute project_dir.")
        root = directory(base)
    # Running a client in a source checkout or virtual environment must never silently
    # send output to the MCP project itself. A separate explicit workspace is required.
    if (
        (root / "src" / "media_api_mcp" / "cli.py").is_file() and (root / "pyproject.toml").exists()
    ) or root == Path(sys.prefix):
        raise Problem("Select the calling project, not this MCP installation.")
    return root, safe_output(root, relative, write)


def write_file(output: Path, name: str, data: bytes) -> Path:
    if output.resolve() != output or is_link(output) or Path(name).name != name:
        raise Problem("Output folder changed. Saving stopped.")
    target = output / name
    # Never expose a partially written image. link() creates the target atomically
    # without replacing a concurrent call's file. Windows rename has the same property.
    with tempfile.NamedTemporaryFile(dir=output, suffix=".part", delete=False) as file:
        temp = Path(file.name)
    try:
        with temp.open("wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if os.name == "nt":
            temp.rename(target)
        else:
            os.link(temp, target)
    finally:
        temp.unlink(missing_ok=True)
    return target
