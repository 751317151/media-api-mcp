# Media API MCP

[中文使用说明](README.md) · [Basic profile](examples/basic.json) · [Custom and asynchronous profiles](examples/profiles.json) · [Configuration schema](docs/config.schema.json)

Connect MCP clients to image APIs you choose. Version 0.1 provides text-to-image generation, image editing, project-local file delivery and recovery of existing jobs. Audio and video are future extensions.

## Install

Use Git and Python 3.11 or later. Keep the virtual environment in a stable location.

```powershell
# Windows PowerShell
git clone https://github.com/751317151/media-api-mcp.git
Set-Location media-api-mcp
python -m venv .venv
./.venv/Scripts/python.exe -m pip install .
$media = (Resolve-Path ./.venv/Scripts/media-api-mcp.exe).Path
& $media self-test
& $media init
& $media set-key
& $media doctor
& $media client-config codex
```

```bash
# macOS or Linux
git clone https://github.com/751317151/media-api-mcp.git
cd media-api-mcp
python3 -m venv .venv
.venv/bin/python -m pip install .
media="$PWD/.venv/bin/media-api-mcp"
"$media" self-test
"$media" init
"$media" set-key
"$media" doctor
"$media" client-config json
```

1. `self-test` launches a real stdio session with a temporary loopback API. It checks discovery, workspace isolation and a complete mock image submission without contacting your provider.
2. `init` asks for the base URL including the version prefix, such as `https://api.example.com/v1`, and a model identifier. It creates `~/.config/media-api-mcp/config.json` without replacing an existing file. Override its location using an absolute `MEDIA_API_CONFIG` path in the CLI and server environments.
3. `set-key` reads a key through a hidden prompt and uses the OS credential store. Never paste credentials into chat, command arguments or Git. Use `set-key --profile studio` for a named profile. A new name or base URL requires a new credential. On headless systems, set `auth.key_env` to the **name** of an environment variable available to the server and skip this step. Use `init --auth none` for unauthenticated services.
4. `doctor` validates settings and local credential availability. It does not test your account, model permissions or credits.
5. Run `client-config codex` for TOML or `client-config json` for a generic `mcpServers` snippet. Merge only the `media_api` entry into your client settings. Codex uses `~/.codex/config.toml`. Keep the generated absolute Python path and argument list. For a GUI choose stdio. Allow the client more than the profile timeout, typically 720 seconds. Reconnect or open a new session.

## Discovery and calls

Register once in **each** client. The client launches the server and discovers its tools via `tools/list`. Running the process by hand does not register it in other apps. Client permissions control when an agent can call a tool.

| Tool | Parameters |
| --- | --- |
| `media_status` | Optional `project_dir`. Reports local readiness, supported actions, destination and recovery receipts. No remote call |
| `media_generate_image` | Required `prompt`. Optional `profile`, `project_dir`, `size`, `n` and `preview` |
| `media_edit_image` | Same arguments plus `images`, one to four project-relative paths. Uploads original bytes including metadata |
| `media_recover` | Required `receipt`, optional `project_dir` and `preview`. Only fetches or polls existing work |

Ask an agent to call `media_status` with your project's absolute path first. Authorize paid submissions and file uploads explicitly. No generation or editing POST is retried automatically. Check `structuredContent.files`, `errors`, `events` and `receipts` before trying again. Preview thumbnails are returned by default. Set `preview=false` for paths only.

Use a project under the client's advertised roots. With a single root the project can be inferred. Multiple roots require an explicit choice. Without roots, the server checks the working directory and its parents for project markers. Default output goes to `art_source/images` inside the chosen project. The service accepts static PNG, JPEG and WebP, at most 16,777,216 pixels per image and 24 MiB per result or combined input batch.

## Configure your API

Start from [basic.json](examples/basic.json). Remove unsupported operations. Use `auth.type` of `bearer`, `header` with a configurable `header` field, or `none`. Remote endpoints require HTTPS. Plain HTTP is allowed on loopback. Use relative operation paths. No credentials in URLs. Set `response_format` to `url`, `b64_json` or `omit`. Default requests send model, prompt, size, n and the requested format. Common responses are `data.*.url`, `data.*.b64_json` or a direct image body.

For custom payloads see [profiles.json](examples/profiles.json). The `queue` example maps an input object, submits once and polls a relative `jobs/{id}` path with the same credentials. The `inline` example accepts custom JSON and Base64. Use `body` as a complete JSON template. Whole-value placeholders preserve types. Supported placeholders include `{{prompt}}`, `{{model}}`, `{{size}}`, `{{width}}`, `{{height}}`, `{{n}}` and `{{response_format}}`. For JSON edits use `{{image}}` or `{{images}}` for Base64, `{{data_uri}}` or `{{data_uris}}` for prefixed values and `{{image_mime}}` for the first media type. Multipart edits accept `image_field` of `auto` for `image` or repeated `image[]`, or an explicit field name. Result paths support dotted keys, numeric array indices and `*` for array expansion. Protocols requiring custom signatures, interactive OAuth, streaming events or multiple upload stages need additional adapters.

Mixed batches can use both URL and Base64 results. Use the same array layout and order in both mappings. The server matches the array indices and prefers inline data for duplicate representations of one image. Disable an unused mapping with an empty string.

Download URLs must be public HTTPS on port 443. Download requests carry no API authorization or cookies. Range recovery verifies overlapping bytes during one transfer. Local recovery receipts use Windows DPAPI or the OS keyring where available. They are scoped to the original output folder, expire after an hour and are cleared on success. An expired URL, missing task identifier or truncated inline response may require recovery through your provider's dashboard. A failed transfer may still incur charges.

## Instructions for an installing agent

Read the provider's API example and map the endpoint, authentication, request fields and result shape to a local profile. Use a dedicated virtual environment. Preserve existing profiles and client settings. Ask the user to enter credentials locally through `set-key` or provide the name of an environment variable. Run `self-test` and `doctor`. Merge only the generated registration for the requested client. After reconnection, verify the four tools and call `media_status` with the absolute project path. Report the output directory and any unsupported protocol features. Obtain authorization before making a paid request or uploading an image.

To upgrade, run `git pull --ff-only` followed by `python -m pip install --upgrade .` with the same virtual environment, then reconnect your client. To uninstall, remove the client registration and dedicated virtual environment. Remove unused profile credentials and local settings separately. Files in your projects remain in place.

The optional [GitHub Actions example](docs/github-actions.example.yml) runs the offline tests on Linux, Windows and macOS. To enable it in your own repository, copy it to `.github/workflows/test.yml` and commit with workflow permissions. No provider secrets are needed.
