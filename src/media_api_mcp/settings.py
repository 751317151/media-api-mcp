"""Configuration is read on each call. Nothing is pulled from the caller's workspace."""

from __future__ import annotations

import os
import re
from functools import cached_property
from pathlib import Path
from typing import Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

SERVICE = "media-api-mcp"
NAME = r"^[a-zA-Z][a-zA-Z0-9_-]{0,47}$"
TOKEN = r"^[A-Za-z_][A-Za-z0-9_-]{0,79}$"
LOOPBACK = {"localhost", "127.0.0.1", "::1"}
IMAGE_DATA = {"image", "images", "data_uri", "data_uris"}
IMAGE_VARS = IMAGE_DATA | {"image_mime"}
TEMPLATE_VARS = IMAGE_VARS | {"model", "prompt", "n", "size", "width", "height", "response_format"}


class ConfigIssue(ValueError):
    """Static configuration advice safe to include in CLI and tool errors."""


class Problem(Exception):
    """Only static messages and validated non-sensitive metadata should cross the MCP boundary."""


def config_path() -> Path:
    value = os.environ.get("MEDIA_API_CONFIG")
    path = Path(value).expanduser() if value else Path.home() / ".config" / SERVICE / "config.json"
    if not path.is_absolute():
        raise Problem("MEDIA_API_CONFIG must be an absolute local path.")
    return path


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Auth(Model):
    type: Literal["bearer", "header", "none"] = "bearer"
    header: str = Field(default="X-API-Key", pattern=TOKEN)
    key_env: str | None = Field(default=None, pattern=r"^[a-zA-Z_][a-zA-Z_0-9]{0,95}$")

    @model_validator(mode="after")
    def header_allowed(self) -> Self:
        if self.header.lower() in {
            "host",
            "connection",
            "content-length",
            "transfer-encoding",
            "cookie",
            "proxy-authorization",
            "accept-encoding",
            "content-type",
        }:
            raise ValueError("Reserved header")
        return self


class ResultMap(Model):
    # Each path yields a value, a list or a wildcard selection in display order.
    url: str = "data.*.url"
    base64: str = "data.*.b64_json"


class Poll(Model):
    path: str
    id: str = "id"
    state: str = "status"
    ready: list[str] = Field(default_factory=lambda: ["succeeded", "completed"])
    failed: list[str] = Field(default_factory=lambda: ["failed", "cancelled", "canceled", "error"])
    interval: float = Field(default=3, ge=1, le=120)

    @model_validator(mode="after")
    def same_origin(self) -> Self:
        if self.path.count("{id}") != 1 or not valid_route(self.path):
            raise ValueError("Use a relative status path with {id}")
        if not self.id.strip() or not self.state.strip() or not self.ready:
            raise ConfigIssue("Provide poll.id, poll.state and at least one ready state.")
        if set(self.ready).intersection(self.failed) or any(not s.strip() for s in self.ready + self.failed):
            raise ConfigIssue("Use distinct, nonempty values for poll.ready and poll.failed.")
        return self


def valid_route(path: str) -> bool:
    u = urlsplit(path)
    return bool(
        path
        and not u.scheme
        and not u.netloc
        and not path.startswith("//")
        and "\\" not in path
        and not u.fragment
        and not u.query
        and ".." not in path.split("/")
        and not any(c.isspace() for c in path)
    )


class Operation(Model):
    path: str
    transport: Literal["json", "multipart"] = "json"
    body: dict[str, Any] | None = None
    image_field: str = Field(default="auto", pattern=r"^(auto|[a-zA-Z_][a-zA-Z0-9_.-]{0,63}(\[\])?)$")
    result: ResultMap = Field(default_factory=ResultMap)
    poll: Poll | None = None

    @cached_property
    def variables(self) -> frozenset[str]:
        """Follow the same values as render(). Object keys are never interpolated."""
        names = set()

        def visit(obj):
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if k.lower().replace("-", "_") in (
                        "api_key",
                        "apikey",
                        "access_token",
                        "authorization",
                        "password",
                    ):
                        raise ConfigIssue("Use local credentials instead of a request body field.")
                    visit(v)
            elif isinstance(obj, list):
                for v in obj:
                    visit(v)
            elif isinstance(obj, str):
                names.update(re.findall(r"\{\{(.*?)\}\}", obj))

        visit(self.body)
        return frozenset(names)

    @model_validator(mode="after")
    def valid_operation(self) -> Self:
        if not valid_route(self.path):
            raise ValueError("Path must be relative to base_url")
        if self.poll and not (self.result.url.strip() or self.result.base64.strip()):
            raise ConfigIssue("Configure result.url or result.base64 for a polled JSON response.")
        if self.variables - TEMPLATE_VARS:
            raise ConfigIssue("Unknown template variable. Check body placeholders.")
        if self.body is not None and "prompt" not in self.variables:
            raise ConfigIssue("Include {{prompt}} in a body value.")
        return self


class Images(Model):
    generate: Operation | None = None
    edit: Operation | None = None
    response_format: Literal["url", "b64_json", "omit"] = "url"
    size: str = "1024x1024"
    max_count: int = Field(default=1, ge=1, le=4)

    @model_validator(mode="after")
    def has_action(self) -> Self:
        if not self.generate and not self.edit:
            raise ValueError("Configure at least one image operation")
        for op in (self.generate, self.edit):
            if op is None:
                continue
            if self.response_format == "omit" and "response_format" in op.variables:
                raise ConfigIssue("Remove {{response_format}} when images.response_format is omit.")
            if op is self.edit and op.transport == "json":
                if not op.variables & IMAGE_DATA:
                    raise ConfigIssue("Include an image placeholder in a JSON edit body value.")
            elif op.variables & IMAGE_VARS:
                raise ConfigIssue("Image placeholders are only available for JSON editing.")
        dimensions(self.size)
        return self


def dimensions(size: str) -> tuple[int, int]:
    if not re.fullmatch("[1-9][0-9]{1,3}x[1-9][0-9]{1,3}", size):
        raise ValueError("Invalid image size")
    w, h = map(int, size.split("x"))
    if not 64 <= min(w, h) <= max(w, h) <= 4096:
        raise ValueError("Invalid image size")
    return w, h


class Profile(Model):
    base_url: str
    model: str = Field(default="", max_length=256)
    auth: Auth = Field(default_factory=Auth)
    images: Images
    timeout: int = Field(default=660, ge=10, le=3600)

    @model_validator(mode="after")
    def validate_profile(self) -> Self:
        for op in (self.images.generate, self.images.edit):
            if op and op.poll and op.poll.interval >= self.timeout:
                raise ConfigIssue("Set poll.interval below the profile timeout to allow the first query.")
        u = urlsplit(self.base_url)
        if (
            not u.hostname
            or u.username is not None
            or u.password is not None
            or u.query
            or u.fragment
            or any(c.isspace() for c in self.base_url)
            or "\\" in self.base_url
            or (u.scheme != "https" and not (u.scheme == "http" and u.hostname in LOOPBACK))
            or u.port == 0
        ):
            raise ValueError("Use HTTPS or local loopback HTTP. No query, fragment or embedded credentials.")
        return self

    def endpoint(self, path: str) -> str:
        if not valid_route(path):
            raise Problem("Invalid API route.")
        return self.base_url.rstrip("/") + "/" + path.lstrip("/")


class Settings(Model):
    version: Literal[1] = 1
    default: str = Field(pattern=NAME)
    profiles: dict[str, Profile]
    output: str = "art_source/images"

    @model_validator(mode="after")
    def valid_defaults(self) -> Self:
        if self.default not in self.profiles or any(not re.fullmatch(NAME, x) for x in self.profiles):
            raise ValueError("Check profiles and default profile name")
        if not all(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", part) for part in self.output.split("/")):
            raise ValueError("Use a relative output directory")
        return self

    def select(self, name: str) -> tuple[str, Profile]:
        key = name or self.default
        if key not in self.profiles:
            raise Problem("Unknown profile. Use media_status to see configured names.")
        return key, self.profiles[key]


def load() -> Settings:
    try:
        return Settings.model_validate_json(config_path().read_text("utf-8-sig"))
    except FileNotFoundError:
        raise Problem("No local config. Run media-api-mcp init, then media-api-mcp doctor.") from None
    except ValidationError as exc:
        issue = exc.errors(include_input=False, include_url=False)[0]
        advice = issue.get("ctx", {}).get("error")
        safe_path = ".".join(
            str(x)
            for x in issue["loc"]
            if str(x)
            in {
                "default",
                "version",
                "profiles",
                "base_url",
                "model",
                "images",
                "auth",
                "key_env",
                "header",
                "type",
                "path",
                "generate",
                "edit",
                "size",
                "transport",
                "response_format",
                "body",
                "poll",
                "result",
                "output",
                "timeout",
            }
        )
        if isinstance(advice, ConfigIssue):
            raise Problem(f"Invalid local configuration near {safe_path or 'root'}. {advice}") from None
        raise Problem(
            "Invalid local configuration near "
            + (safe_path or "root")
            + " ("
            + issue["type"]
            + "). See README."
        ) from None
    except (OSError, ValueError):
        raise Problem("Cannot read local configuration. Use a UTF-8 JSON file.") from None


def starter(base_url: str, model: str, name: str = "default", auth: str = "bearer") -> Settings:
    return Settings.model_validate(
        {
            "default": name,
            "profiles": {
                name: {
                    "base_url": base_url,
                    "model": model,
                    "auth": {"type": auth},
                    "images": {
                        "generate": {"path": "images/generations"},
                        "edit": {"path": "images/edits", "transport": "multipart"},
                    },
                }
            },
        }
    )
