"""Data-only mappings. No eval, arbitrary Python or network-provided polling URLs."""

from __future__ import annotations

import asyncio
import base64
import json
import re
from dataclasses import dataclass
from urllib.parse import quote

from .settings import Operation, Problem, Profile, dimensions
from .transport import Transfer, api_call


@dataclass(frozen=True)
class Input:
    mime: str
    extension: str
    data: bytes


@dataclass(frozen=True)
class Asset:
    kind: str
    value: bytes | str
    position: tuple[int, ...] = ()
    fallback: str = ""

    @property
    def download_url(self) -> str:
        return self.value if self.kind == "url" else self.fallback


def indexed(obj, path: str):
    """Keep array coordinates so missing fields don't shift the next image into their slot."""
    if not path:
        return
    values = [((), obj)]
    for field in path.split("."):
        next_values = []
        for position, value in values:
            if isinstance(value, dict) and field in value:
                next_values.append((position, value[field]))
            elif isinstance(value, list):
                if field == "*":
                    next_values.extend(((*position, i), item) for i, item in enumerate(value))
                elif field.isdecimal() and int(field) < len(value):
                    next_values.append((position, value[int(field)]))
        values = next_values
    for position, value in values:
        if isinstance(value, list):
            for i, item in enumerate(value):
                if item is not None:
                    yield (*position, i), item
        elif value is not None:
            yield position, value


def select(obj, path: str) -> list:
    return [value for _, value in indexed(obj, path)]


def results(obj, op: Operation, maximum: int = 4) -> list[Asset]:
    if isinstance(obj, bytes):
        return [Asset("bytes", obj)]
    # Count slots, not representations. A malformed slot cannot displace a valid sibling.
    assets: dict[tuple[int, ...], Asset] = {}
    for kind, path in (("url", op.result.url), ("base64", op.result.base64)):
        for position, value in indexed(obj, path):
            if value == "":
                continue
            previous = assets.get(position)
            if previous is None and len(assets) >= maximum:
                raise Problem(
                    "Unexpected image count or shape. Check the configured result paths and provider history."
                )
            if not isinstance(value, str):
                if previous is None:
                    assets[position] = Asset("invalid", "", position)
                continue
            source = "base64" if value.startswith("data:image/") else kind
            fallback = previous.value if previous and previous.kind == "url" else ""
            assets[position] = Asset(source, value, position, fallback)
    if not assets:
        raise Problem(
            "Unexpected image count or shape. Check the configured result paths and provider history."
        )
    return [assets[position] for position in sorted(assets)]


def render(value, variables):
    if isinstance(value, list):
        return [render(item, variables) for item in value]
    if isinstance(value, dict):
        return {k: render(v, variables) for k, v in value.items()}
    if not isinstance(value, str):
        return value

    def lookup(key):
        if key not in variables:
            raise Problem("An input required by the local template is missing.")
        return variables[key]

    single = re.fullmatch(r"\{\{([a-z_]+)\}\}", value)
    if single:
        return lookup(single[1])
    return re.sub(r"\{\{([a-z_]+)\}\}", lambda m: str(lookup(m[1])), value)


def image_variables(names: frozenset[str], inputs: list[Input]) -> dict:
    if len(inputs) > 1 and not names & {"images", "data_uris"}:
        raise Problem("This JSON editing template accepts a single image only.")
    encoded, uris = [], []
    for i, item in enumerate(inputs):
        data = base64.b64encode(item.data).decode("ascii")
        if "images" in names or (i == 0 and "image" in names):
            encoded.append(data)
        if "data_uris" in names or (i == 0 and "data_uri" in names):
            uris.append(f"data:{item.mime};base64,{data}")
    values = {"image_mime": inputs[0].mime}
    if encoded:
        values.update(image=encoded[0], images=encoded)
    if uris:
        values.update(data_uri=uris[0], data_uris=uris)
    return values


def request(profile: Profile, op: Operation, prompt: str, size: str, n: int, inputs: list[Input]) -> dict:
    width, height = dimensions(size)
    fmt = profile.images.response_format
    variables = {
        "model": profile.model,
        "prompt": prompt,
        "size": size,
        "n": n,
        "width": width,
        "height": height,
    }
    if fmt != "omit":
        variables["response_format"] = fmt
    if inputs and op.transport == "json":
        variables.update(image_variables(op.variables, inputs))
    if op.body is not None:
        body = render(op.body, variables)
    else:
        body = {
            k: v
            for k, v in variables.items()
            if k in ("model", "prompt", "size", "n", "response_format") and v != ""
        }
    if op.transport == "json":
        return {"json": body}
    parts = [
        (k, (None, v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))) for k, v in body.items()
    ]
    field = op.image_field if op.image_field != "auto" else ("image[]" if len(inputs) > 1 else "image")
    for i, item in enumerate(inputs, 1):
        parts.append((field, (f"input-{i}.{item.extension}", item.data, item.mime)))
    return {"files": parts}


def job_id(obj, op: Operation) -> str:
    found = select(obj, op.poll.id)
    if (
        len(found) != 1
        or type(found[0]) not in (str, int)
        or not re.fullmatch("[a-zA-Z0-9_-][a-zA-Z0-9_.:-]{0,255}", str(found[0]))
    ):
        raise Problem("No valid job id. Check poll.id and provider history before submitting again.")
    return str(found[0])


class JobFailed(Problem):
    pass


async def poll(profile: Profile, op: Operation, job: str, headers: dict, trace: Transfer, client):
    config = op.poll
    url = profile.endpoint(config.path.replace("{id}", quote(job, safe="")))
    while True:
        trace.mark("Waiting for next poll")
        await asyncio.sleep(config.interval)
        data = await api_call("GET", url, headers, trace, client=client)
        states = select(data, config.state)
        trace.mark("Check existing job state")
        if len(states) != 1 or not isinstance(states[0], str) or not states[0].strip():
            raise Problem("Missing or invalid job status. Check poll.state.")
        if states[0] in config.failed:
            raise JobFailed("Provider marked this job failed or cancelled.")
        if states[0] in config.ready:
            return data
