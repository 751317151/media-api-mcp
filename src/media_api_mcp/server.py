"""Local stdio service. Discovery and configuration checks are always offline."""

from __future__ import annotations

import asyncio
import logging
import time

from mcp import types
from mcp.server.fastmcp import Context, FastMCP

from . import __version__, adapters, images, receipts
from .local import auth_headers, workspace
from .settings import Problem, dimensions, load
from .transport import Transfer, api_call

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
    lines = [f"Saved {len(trace.saved)} image(s).", *trace.saved, *errors]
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
            "files": [v.split("  ", 1)[1] for v in trace.saved],
            "receipts": trace.codes,
            "errors": errors,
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
                auth_headers(name, profile)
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
            codes = receipts.pending(out)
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


async def obtain(obj, op, profile, headers, trace, output, name, action, preview, n, existing=""):
    ticket = existing
    if op.poll:
        if existing:
            job = obj
        else:
            job = adapters.job_id(obj, op)
            ticket = receipts.remember(output, "poll", job, name, action, profile.endpoint(op.poll.path))
            if ticket:
                trace.codes.append(ticket)
        try:
            obj = await adapters.poll(profile, op, job, headers, trace)
        except adapters.JobFailed:
            if ticket:
                receipts.forget(ticket)
                trace.codes.remove(ticket)
            raise
    trace.mark("Extract images")
    assets = adapters.results(obj, op, n)
    errors, thumbs = await images.deliver(assets, output, trace, preview)
    if len(assets) != n and not existing:
        errors.append(f"Provider returned {len(assets)} of {n} requested images.")
    if ticket and (not errors or trace.saved or len(trace.codes) > 1):
        receipts.forget(ticket)
        trace.codes.remove(ticket)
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
            uploads = await asyncio.to_thread(images.inputs_for, root, paths) if action == "edit" else []
            args = adapters.request(profile, op, prompt.strip(), size, n, uploads)
            headers = auth_headers(name, profile)
            obj = await api_call("POST", profile.endpoint(op.path), headers, trace, **args)
            return await obtain(obj, op, profile, headers, trace, out, name, action, preview, n)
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
        receipts.expire()
        entry = receipts.recall(out, receipt)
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
            return await obtain(
                entry["value"],
                op,
                profile,
                auth_headers(name, profile),
                trace,
                out,
                name,
                action,
                preview,
                profile.images.max_count,
                receipt,
            )
    except Exception as exc:
        return finished(trace, [trace.detail(exc)])
