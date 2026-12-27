"""Local stdio service. Discovery and configuration checks are always offline."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from mcp import types
from mcp.server.fastmcp import Context, FastMCP

from . import __version__, adapters, images, receipts
from .local import auth_headers, workspace
from .settings import Operation, Problem, Profile, dimensions, load
from .transport import Transfer, api_call, provider_client

for logger in ("httpx", "httpcore"):
    logging.getLogger(logger).disabled = True

SERVER = FastMCP(
    "media_api",
    log_level="WARNING",
    instructions=(
        "Local configurable media API bridge. This release supports still images only. "
        "Check media_status with the current project_dir. Only submit authorized prompts and local images. "
        "Generation and editing may incur charges. Never retry a submission automatically. "
        "Use media_recover for existing receipts. Never ask for API keys in tool arguments."
    ),
)
READ = types.ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=False)
WRITE = types.ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
)


def result(message, extra=None, thumbs=(), error=False):
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=message), *thumbs],
        structuredContent=extra,
        isError=error,
    )


def finished(trace: Transfer, errors: list[str], thumbs=()):
    files = [f"{size}  {path}" for size, path in trace.saved]
    lines = [f"Saved {len(files)} image(s).", *files, *errors, *trace.warnings]
    if trace.codes:
        lines.append("Use media_recover with receipt " + ", ".join(trace.codes) + ".")
    if errors and trace.submitted:
        lines.append(
            "Submission attempted. Check provider history before any new paid request. Do not resubmit automatically."
        )
    lines.append(f"Elapsed {time.monotonic() - trace.start:.2f}s.")
    return result(
        "\n".join(lines),
        {
            "files": [path for _, path in trace.saved],
            "receipts": trace.codes,
            "errors": errors,
            "warnings": trace.warnings,
            "submitted": trace.submitted,
            "events": trace.events,
        },
        thumbs,
        error=bool(errors),
    )


@SERVER.tool(annotations=READ)
async def media_status(project_dir: str = "", ctx: Context = None) -> types.CallToolResult:
    """Check local configuration, supported operations, project output and recovery receipts. No network or fees.
    Pass the caller's absolute project_dir when known. Never reveals keys, provider URLs or prompts.
    """
    try:
        cfg = load()
        info = {}
        lines = [
            "Media API MCP " + __version__ + " | local only, no provider request.",
            "Default profile " + cfg.default,
        ]
        for name, profile in cfg.profiles.items():
            try:
                await asyncio.to_thread(auth_headers, name, profile)
                ready = True
            except Problem:
                ready = False
            actions = [action for action in ("generate", "edit") if getattr(profile.images, action)]
            info[name] = {
                "configured": ready,
                "operations": actions,
                "size": profile.images.size,
                "max_count": profile.images.max_count,
            }
            lines.append(
                name
                + " | "
                + ("configured" if ready else "missing credentials")
                + " | "
                + ", ".join(actions)
            )
        data = {"version": __version__, "default": cfg.default, "profiles": info}
        try:
            _, out = await workspace(project_dir, ctx, cfg.output)
            codes = await asyncio.to_thread(receipts.pending, out)
            data.update(output=str(out), receipts=codes)
            lines.append("Output " + str(out))
            if codes:
                lines.append("Pending media_recover receipt(s) " + ", ".join(codes))
        except Problem as exc:
            lines.append(str(exc))
            data["workspace_error"] = str(exc)
        return result(
            "\n".join(lines), data, error=not info[cfg.default]["configured"] or "workspace_error" in data
        )
    except Problem as exc:
        return result(str(exc), error=True)
    except Exception:
        return result("Unable to check local settings. Run media-api-mcp doctor.", error=True)


@dataclass
class ImageTask:
    name: str
    profile: Profile
    action: str
    op: Operation
    output: Path
    preview: bool
    trace: Transfer

    async def submit(self, root: Path, paths: list[str], prompt: str, size: str, n: int):
        headers = await asyncio.to_thread(auth_headers, self.name, self.profile)

        def prepare():
            uploads = images.inputs_for(root, paths) if self.action == "edit" else []
            return adapters.request(self.profile, self.op, prompt, size, n, uploads)

        args = await asyncio.to_thread(prepare) if self.action == "edit" else prepare()
        ticket = ""
        with ExitStack() as claims:
            async with provider_client() as client:
                url = self.profile.endpoint(self.op.path)
                obj = await api_call("POST", url, headers, self.trace, client=client, **args)
                # Release upload buffers before a potentially long polling or download phase.
                del args
                if self.op.poll:
                    job = adapters.job_id(obj, self.op)
                    self.trace.mark("Store job receipt")
                    ticket = await receipts.commit(
                        receipts.track,
                        self.trace,
                        self.output,
                        "poll",
                        job,
                        self.name,
                        self.action,
                        self.profile.endpoint(self.op.poll.path),
                        claims=claims,
                        n=n,
                    )
                    obj = await self.poll(client, headers, job, ticket)
            return await self.deliver(obj, n, ticket)

    async def resume(self, entry: dict, ticket: str):
        if entry.get("covered") and entry.get("mapping") != self.op.result.model_dump():
            raise Problem("Original result mapping changed. Restore it before resuming a partial batch.")
        headers = await asyncio.to_thread(auth_headers, self.name, self.profile)
        async with provider_client() as client:
            obj = await self.poll(client, headers, entry["value"], ticket)
        return await self.deliver(obj, entry.get("n"), ticket, entry.get("covered", ()))

    async def poll(self, client, headers, job: str, ticket: str):
        try:
            return await adapters.poll(self.profile, self.op, job, headers, self.trace, client)
        except adapters.JobFailed:
            if ticket:
                await receipts.commit(receipts.retire, self.trace, ticket)
            raise

    async def deliver(self, obj, n: int | None, ticket: str, covered=()):
        trace = self.trace
        trace.mark("Extract images")
        limit = n if n is not None else self.profile.images.max_count
        assets = adapters.results(obj, self.op, limit)
        previous = {tuple(position) for position in covered}
        total = len(previous | {asset.position for asset in assets})
        if total > limit:
            raise Problem("Image positions changed. Check the result mapping and provider history.")
        if n is None:
            # Older receipts did not store the requested count.
            trace.warnings.append("Legacy receipt. The original image count cannot be verified.")
            n = total
        progress = (
            receipts.PollProgress(ticket, n, previous, self.op.result.model_dump()) if ticket else None
        )
        try:
            errors, thumbs = await images.deliver(
                assets, self.output, trace, self.preview, progress=progress
            )
        finally:
            if progress and not progress.complete and not await progress.ensure_persisted(self.output):
                trace.warnings.append(
                    "Could not update recovery progress. Check saved files before recovery."
                )
        if total < n:
            errors.append(f"Provider returned {total} of {n} requested images.")
        return finished(trace, errors, thumbs)


async def submit(action, prompt, paths, profile_name, project_dir, size, n, preview, ctx):
    trace = Transfer()
    try:
        cfg = load()
        name, profile = cfg.select(profile_name)
        op = getattr(profile.images, action)
        if not op:
            raise Problem("This operation is not enabled in this profile.")
        size = size or profile.images.size
        try:
            dimensions(size)
        except ValueError:
            raise Problem("Use WIDTHxHEIGHT, 64 to 4096 pixels per side.") from None
        if not 1 <= n <= profile.images.max_count or not 1 <= len(prompt.strip()) <= 12000:
            raise Problem("Check prompt length (1 to 12000 characters) and profile max_count.")
        async with asyncio.timeout(profile.timeout):
            root, out = await workspace(project_dir, ctx, cfg.output, True)
            task = ImageTask(name, profile, action, op, out, preview, trace)
            return await task.submit(root, paths, prompt.strip(), size, n)
    except Exception as exc:
        return finished(trace, [trace.detail(exc)])


@SERVER.tool(annotations=WRITE)
async def media_generate_image(
    prompt: str,
    project_dir: str = "",
    profile: str = "",
    size: str = "",
    n: int = 1,
    preview: bool = True,
    ctx: Context = None,
) -> types.CallToolResult:
    """Generate original still images. Sends prompt to the selected API and may cost money. Never auto-repeat.
    Use an authorized prompt. Pass the caller's absolute project_dir. profile and WIDTHxHEIGHT size default to
    local settings. n defaults to one. preview includes JPEG thumbnails in the MCP response. No secrets.
    """
    return await submit("generate", prompt, [], profile, project_dir, size, n, preview, ctx)


@SERVER.tool(annotations=WRITE)
async def media_edit_image(
    prompt: str,
    images: list[str],
    project_dir: str = "",
    profile: str = "",
    size: str = "",
    n: int = 1,
    preview: bool = True,
    ctx: Context = None,
) -> types.CallToolResult:
    """Edit images. Uploads the named project files and prompt to the selected API. May incur charges.
    Only with authorization to share these exact images, including metadata. images is a list of one to four
    project-relative PNG/JPEG/WebP paths. Pass absolute project_dir. Never retry the submission automatically.
    """
    return await submit("edit", prompt, images, profile, project_dir, size, n, preview, ctx)


@SERVER.tool(annotations=WRITE)
async def media_recover(
    receipt: str, project_dir: str = "", preview: bool = True, ctx: Context = None
) -> types.CallToolResult:
    """Recover an existing download or poll a previous job. GET only, no new generation or edit POST.
    Use a receipt shown by media_status in the same project. Local receipts expire in one hour.
    """
    trace = Transfer()
    try:
        cfg = load()
        _, out = await workspace(project_dir, ctx, cfg.output, True)
        await asyncio.to_thread(receipts.expire)
        with receipts.claim(receipt):
            entry = await asyncio.to_thread(receipts.recall, out, receipt)
            if not entry:
                raise Problem("No matching receipt. Check project, expiry and provider history.")
            trace.codes.append(receipt)
            if entry["kind"] == "download":
                async with asyncio.timeout(480):
                    errors, thumbs = await images.deliver(
                        [adapters.Asset("url", entry["value"])], out, trace, preview, receipt
                    )
                    return finished(trace, errors, thumbs)
            name, profile = cfg.select(entry["profile"])
            action = entry["operation"]
            op = getattr(profile.images, action)
            if not op or not op.poll or profile.endpoint(op.poll.path) != entry["endpoint"]:
                raise Problem("Original poll configuration changed. Check the local profile.")
            async with asyncio.timeout(profile.timeout):
                task = ImageTask(name, profile, action, op, out, preview, trace)
                return await task.resume(entry, receipt)
    except Exception as exc:
        return finished(trace, [trace.detail(exc)])
