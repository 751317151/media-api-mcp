"""CLI helpers print only local metadata. The stdio server owns stdout while serving."""

from __future__ import annotations

import argparse
import json
import os
import sys
from getpass import getpass
from pathlib import Path

from . import __version__
from .settings import Problem, config_path, load, starter


def registration(client: str) -> str:
    # Preserve the virtual environment path even when python is a symlink.
    command = os.path.abspath(sys.executable)
    args = ["-I", "-B", "-m", "media_api_mcp", "serve"]
    if client == "codex":
        lines = [
            "[mcp_servers.media_api]",
            "command = " + json.dumps(command, ensure_ascii=False),
            "args = " + json.dumps(args),
            "startup_timeout_sec = 60",
            "tool_timeout_sec = 720",
        ]
        for tool in ["media_generate_image", "media_edit_image"]:
            lines += ["", f"[mcp_servers.media_api.tools.{tool}]", 'approval_mode = "prompt"']
        return "\n".join(lines)
    return json.dumps(
        {"mcpServers": {"media_api": {"command": command, "args": args}}}, indent=2, ensure_ascii=False
    )


def initialize(base: str, model: str, name: str, auth: str) -> Path:
    path = config_path()
    if path.exists():
        raise Problem("Configuration already exists. Edit the local file to add or change profiles.")
    try:
        cfg = starter(base, model, name, auth)
    except ValueError:
        raise Problem(
            "Invalid profile. Use an HTTPS base URL or loopback HTTP, and a simple profile name."
        ) from None
    data = cfg.model_dump(exclude_defaults=True)
    data["version"] = 1
    data["output"] = cfg.output
    data["profiles"][name]["images"].update(response_format="url", size="1024x1024", max_count=1)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="media-api-mcp", description="Local media API bridge. Images only in v0.1."
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="cmd")
    commands.add_parser("serve", help="Run an MCP server over stdio (default).")
    init = commands.add_parser(
        "init", help="Create local JSON settings. Existing files are never overwritten."
    )
    init.add_argument("--base-url")
    init.add_argument("--model")
    init.add_argument("--profile", default="default")
    init.add_argument("--auth", choices=["bearer", "header", "none"], default="bearer")
    secret = commands.add_parser("set-key", help="Enter an API key via a hidden terminal prompt.")
    secret.add_argument("--profile", default="")
    commands.add_parser("doctor", help="Validate local settings and credentials offline.")
    commands.add_parser(
        "self-test", help="Verify actual MCP discovery and calls using a temporary loopback provider."
    )
    commands.add_parser("config-path", help="Print the active config file location.")
    example = commands.add_parser(
        "client-config", help="Print a client registration snippet for this Python environment."
    )
    example.add_argument("client", choices=["codex", "json"], default="json", nargs="?")
    commands.add_parser("schema", help="Print JSON Schema for the local settings file.")
    args = parser.parse_args(argv)
    try:
        if args.cmd in (None, "serve"):
            from .server import SERVER

            SERVER.run(transport="stdio")
        elif args.cmd == "init":
            base = args.base_url or input("API base URL including any version prefix > ").strip()
            model = args.model if args.model is not None else input("Model identifier > ").strip()
            print("Created", initialize(base, model, args.profile, args.auth))
        elif args.cmd == "config-path":
            print(config_path())
        elif args.cmd == "self-test":
            from .check import self_test

            self_test()
        elif args.cmd == "schema":
            from .settings import Settings

            print(json.dumps(Settings.model_json_schema(), indent=2))
        elif args.cmd == "set-key":
            from .local import set_secret

            name, profile = load().select(args.profile)
            if not sys.stdin.isatty():
                raise Problem("Run set-key in a private interactive terminal. Do not pipe secrets.")
            set_secret(name, profile, getpass("API key for " + name + " (hidden) > ").strip())
            print("Stored in the OS credential manager. No provider request was made.")
        elif args.cmd == "doctor":
            from .local import auth_headers

            cfg = load()
            print("Local configuration only. No provider requests.")
            problems = False
            for name, profile in cfg.profiles.items():
                try:
                    auth_headers(name, profile)
                    print(name, "OK", "(default)" if name == cfg.default else "")
                except Problem as exc:
                    print(name, str(exc), file=sys.stderr)
                    problems = True
            return int(problems)
        elif args.cmd == "client-config":
            print(registration(args.client))
        return 0
    except Problem as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, EOFError, KeyboardInterrupt):
        print(
            "Local operation interrupted or unavailable. Check paths, permissions and terminal access.",
            file=sys.stderr,
        )
        return 1
