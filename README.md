# Media API MCP

[English setup guide](README.en.md) · [基础配置](examples/basic.json) · [多接口配置](examples/profiles.json) · [本地配置结构](docs/config.schema.json)

让支持 MCP 的 AI 客户端调用你自己选择的媒体 API。**第一版支持文生图和图生图**，支持同步响应、异步任务、原图下载、断线续传和项目隔离。视频和音频暂未实现。

服务运行在你的电脑上，通过标准输入输出（stdio）与客户端通信。安装后无需常驻后台，也不需要对外开放端口。客户端首次注册后，会在连接时通过 `tools/list` 发现工具。只运行终端命令不会让其他应用自动找到这个服务。

| 工具 | 作用 | 是否访问服务商 |
| --- | --- | --- |
| `media_status` | 查看配置状态、项目输出路径、可恢复任务 | 否 |
| `media_generate_image` | 从提示词生成图片并保存原图 | 是，可能收费 |
| `media_edit_image` | 上传用户选定的项目图片并编辑 | 是，可能收费 |
| `media_recover` | 查询已提交的任务或重新下载图片 | 只发 GET，不重新提交生成 |

## 给 AI 或 Agent 的安装任务

可以直接把下面这段话和本仓库地址交给 AI。

> 请在本机为当前用户安装 Media API MCP。先确认客户端和 Python 版本，使用独立虚拟环境。读本 README 和服务商提供的 API 示例，识别基础地址、模型、认证、请求体和结果字段。保留用户已有配置，仅新增或更新 `media_api` 条目。把接口配置写入 `config-path` 输出的用户文件。密钥只通过本机 `set-key` 交互或用户指定的环境变量提供，不要让我把密钥发到聊天里。使用 `self-test`、`doctor` 验证。按目标客户端格式执行 `client-config`，合并注册，重新连接后确认能列出四个工具。用实际项目路径调用 `media_status` 核对输出位置。报告验证结果，不要展示秘密。没有生成或上传授权时只做离线测试。若接口协议超出支持范围，说明缺少哪项能力。

## 1. 安装和离线自检

需要 Python 3.11 或更高版本和 Git。下面的命令在仓库目录执行。虚拟环境可以放在其他固定位置，注册后不要移动它。

### Windows PowerShell

```powershell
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

### macOS / Linux

```bash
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

- `self-test` 创建临时项目、启动独立 MCP 进程和只监听 127.0.0.1 的临时模拟接口。检查工具列表、工作区切换、模拟出图、文件内容和提交次数，结束后自动清理。不读取真实 API 配置，不需要真实密钥。
- `init` 交互输入基础 URL 和模型名。示例地址为 `https://api.example.com/v1`。若生成地址以 `/v1/images/generations` 结束，基础地址应保留 `/v1`，去掉 `/images/generations`。已有配置不会被覆盖。
- `set-key` 只在本机交互终端输入密钥，自动隐藏输入。一个配置对应一项系统凭据。更换配置名称或基础地址后需要重新设置。多配置时用 `set-key --profile studio`。
- `doctor` 检查 JSON 和本机凭据。`OK` 不代表远端一定有额度或模型权限。没有可用系统凭据库时，按第 3 节配置 `key_env`。无需密钥的本地接口可用 `init --auth none` 并跳过 `set-key`。

> 以下命令简称为 `media-api-mcp`。未激活虚拟环境时，PowerShell 继续使用 `& $media`，macOS / Linux 使用 `"$media"`。新开终端后可以直接使用可执行文件的绝对路径。

## 2. 注册客户端并发现工具

**每个客户端首次注册一次即可。** 客户端启动服务，完成 MCP 初始化并列出工具。是否自动选择工具和是否需要确认由客户端的权限策略决定。

### Codex

运行 `media-api-mcp client-config codex`，把输出合并到当前用户的 `~/.codex/config.toml`。Windows 中 `~` 指当前用户主目录。若已有 `[mcp_servers.media_api]`，更新原块，避免重复表头。该命令打印本机真实路径，包含启动时限、工具时限以及生成和编辑操作的确认设置。详见 [Codex 的 MCP 配置说明](https://developers.openai.com/codex/mcp/)。

也可以在安装目录用 CLI 注册，再按上面的输出补充超时和确认设置。生成任务可能需要数分钟，建议将 `tool_timeout_sec` 设为 720。两种注册方式二选一。

```powershell
# Windows PowerShell
codex mcp add media_api -- (Resolve-Path ./.venv/Scripts/python.exe).Path -I -B -m media_api_mcp serve
codex mcp get media_api
```

```bash
# macOS / Linux
codex mcp add media_api -- "$PWD/.venv/bin/python" -I -B -m media_api_mcp serve
codex mcp get media_api
```

### 支持 stdio 的其他客户端

运行 `media-api-mcp client-config json`，把输出的 `media_api` 对象合并到目标客户端的 MCP 配置。常见外层键为 `mcpServers`。使用图形设置时，选择 stdio，复制 `command` 和每个独立的参数。不同客户端的外层配置名可能不同。

```json
{
  "mcpServers": {
    "media_api": {
      "command": "/absolute/path/to/.venv/bin/python",
      "args": ["-I", "-B", "-m", "media_api_mcp", "serve"]
    }
  }
}
```

连接后在客户端请求「用 media_status 检查当前项目的输出路径，不生成图片」。若没有工具，重新连接 MCP 或新开会话。某些客户端会加服务名前缀。检查 Python 绝对路径、安装环境和客户端日志。不要把服务的工作目录固定在安装仓库。

## 3. 配置提供商

默认文件为 `~/.config/media-api-mcp/config.json`。运行 `media-api-mcp config-path` 查看本机位置。也可让服务进程继承 `MEDIA_API_CONFIG` 指向另一个绝对路径。每次调用都会重新读取配置。若使用自定义路径或环境变量，CLI 与客户端启动的服务必须获得相同的变量。部分 GUI 客户端会过滤环境变量。

下方是一个**占位示例**。用服务商文档中的地址和模型名替换它们。每个配置都可以独立设置认证、操作、超时和响应映射。没有编辑接口时删掉 `edit`，工具会在请求之前报告该操作不可用。

```json
{
  "version": 1,
  "default": "studio",
  "output": "art_source/images",
  "profiles": {
    "studio": {
      "base_url": "https://api.example.com/v1",
      "model": "your-image-model",
      "auth": {
        "type": "bearer"
      },
      "images": {
        "size": "1024x1024",
        "max_count": 1,
        "response_format": "url",
        "generate": {
          "path": "images/generations"
        },
        "edit": {
          "path": "images/edits",
          "transport": "multipart",
          "image_field": "auto"
        }
      }
    }
  }
}
```

### 认证

| 服务商要求 | 在配置中写入的 auth |
| --- | --- |
| Bearer 令牌 | `{"type":"bearer"}`，使用系统凭据库 |
| 自定义请求头 | `{"type":"header","header":"X-API-Key"}`，使用系统凭据库 |
| 环境变量 | `{"type":"bearer","key_env":"STUDIO_API_KEY"}`，只填变量名，可配合 header 使用 |
| 无认证 | `{"type":"none"}` |

运行中的 API 配置应留在用户目录。密钥请勿写进 JSON、提示词、Git 仓库、URL 或命令行参数。服务通过系统的 Python keyring 后端读取凭据。无桌面凭据服务的主机适合使用环境变量。远程 API 需要 HTTPS。本机回环地址允许 HTTP，例如 `http://127.0.0.1:8080/v1`。

### 三种接入方式

1. **常见图片接口**。省略 `body` 时自动发送 `model`、`prompt`、`size`、`n` 和 `response_format`。默认优先请求 `url`，便于断线续传。也可指定 `b64_json` 或 `omit`。默认解析 `data.*.url` 和 `data.*.b64_json`，另支持直接返回 Content-Type 为 image/* 的图片字节。
2. **自定义 JSON 或 multipart**。使用 `body` 完整定义请求体，使用 `result` 定义返回路径。例子见 [profiles.json 的 inline 配置](examples/profiles.json)。单图和多图上传支持 multipart，也支持 JSON 内嵌 Base64。
3. **先提交任务，再查结果**。在 `generate` 或 `edit` 增加 `poll`。见 [profiles.json 的 queue 配置](examples/profiles.json)。任务提交一次，后续查询只使用 GET。查询地址由本机模板构造，使用相同的认证和基础 URL。

```json
{
  "path": "jobs",
  "body": {
    "engine": "{{model}}",
    "input": {"text": "{{prompt}}", "width": "{{width}}", "height": "{{height}}", "samples": "{{n}}"}
  },
  "poll": {
    "path": "jobs/{id}", "id": "job.id", "state": "job.state",
    "ready": ["done"], "failed": ["error", "rejected"], "interval": 3
  },
  "result": {"url": "output.images.*.src", "base64": ""}
}
```

上例是一个操作对象，放在某个配置的 `images.generate` 中。提交时从 `job.id` 提取任务编号，每次等待 3 秒后查询，读到 `job.state` 为 `done` 后，从 `output.images` 数组逐项取 `src`。同一任务的提交与查询复用 HTTP 客户端，每次请求前清除 Cookie。图片下载始终独立连接。

`doctor` 和实际调用会在提交前检查以下条件。

- `poll.interval` 必须小于配置的总时限 `timeout`，还应留足提交和下载所需的时间。成功与失败状态不能重叠。`poll.id` 应指向字符串或整数任务号，`poll.state` 应指向非空状态字符串。收到无效状态时停止查询，有恢复码时可稍后继续。轮询结果至少启用一个图片映射，直接返回图片字节的同步接口可以关闭两者。
- 自定义请求体在字段值中填写 `{{prompt}}`，字段名不参与替换。`response_format` 设为 `omit` 时，移除模板里的 `{{response_format}}`。图片变量只用于 JSON 编辑，multipart 编辑自动附加文件。

| 设置 | 说明 |
| --- | --- |
| `default` / `profiles` | 默认配置名称与命名配置集合。工具的 `profile` 参数可覆盖默认选择 |
| `output` | 相对项目根目录的路径，默认 `art_source/images`。路径段允许字母、数字、下划线和连字符 |
| `timeout` | 每个 profile 的总时限，默认 660 秒，范围 10 到 3600。客户端外层时限应留有余量 |
| `images.size` / `images.max_count` | 默认 1024x1024 和 1 张，可配置每次最多 4 张。具体规格由服务商决定 |
| `path` | 相对基础 URL 的路径，无查询参数。版本前缀只在一处填写 |
| `transport` | `json` 或 `multipart`。multipart 由客户端生成边界 |
| `image_field` | multipart 文件字段。默认 `auto` 在单图使用 `image`，多图重复 `image[]`。也可固定指定其他字段名 |
| `body` | 数据模板，可嵌套数组和对象，必须包含 `{{prompt}}`。可用 `{{model}}`、`{{n}}`、`{{size}}`、`{{width}}`、`{{height}}`、`{{response_format}}`。占位符独占一个值时保留数值或数组类型 |
| JSON 编辑 | `{{image}}` / `{{images}}` 为纯 Base64，`{{data_uri}}` / `{{data_uris}}` 含 MIME 前缀，`{{image_mime}}` 为首图 MIME。复数表示数组 |
| `result.url` / `result.base64` | 点分路径，支持 `*` 数组展开和 `0` 等从零起算的索引。空字符串关闭对应映射 |

一批图片可以混合返回 URL 与 Base64。两条路径应使用相同的数组层级和顺序，服务按数组位置逐张配对。优先使用 Base64，解码或图片校验失败时才尝试同一位置的 URL。写盘失败不会触发再次下载。若两条路径返回独立且顺序不同的列表，请只启用其中一条。

配置模板只替换数据，不执行脚本。无法仅凭改地址适配需要专有签名、OAuth 交互、流式事件或多步上传协议的服务。此类协议需要新增代码适配器。查看完整字段可运行 `media-api-mcp schema`。

## 4. 让 Agent 调用

客户端代码或支持工具调用的 AI 可以使用下列工具参数。把示例路径换成真实的项目绝对路径。建议先确认状态，再进行已授权的生成操作。

**检查项目** · `media_status`

```json
{"project_dir":"D:/Projects/MyGame"}
```

**文生图** · `media_generate_image`

```json
{"prompt":"一盏黄铜提灯，深蓝背景，清晰的轮廓", "size":"1024x1024", "n":1, "project_dir":"D:/Projects/MyGame", "preview":false}
```

**编辑** · `media_edit_image`

```json
{"prompt":"将第一张图的提灯改成第二张图的配色", "images":["art/lamp.png","art/palette.png"], "project_dir":"D:/Projects/MyGame"}
```

**恢复** · `media_recover`

```json
{"receipt":"从本项目的 media_status 复制恢复码", "project_dir":"D:/Projects/MyGame", "preview":false}
```

- 可直接对 Agent 说「用 media_api 在当前项目生成一张原创黄铜提灯，保存原图并告诉我路径」。若指定配置名，传入 `profile`。默认 `preview=true` 会将缩略图返回给调用客户端。关闭预览仍会保存原图。
- 生成和编辑可能计费。编辑会向所选接口发送输入文件原始字节，包括可能存在的元数据。仅上传用户明确允许的文件。工具不会发送本机路径和原始文件名。API 服务商的计费、留存及版权条款由使用者自行核对。
- 生成、编辑和恢复的结果包含可读文本和 `structuredContent`。其中 `files` 是本次新保存文件的绝对路径数组，`receipts` 是恢复码数组，`submitted` 表示是否尝试过提交，`events` 记录阶段时间，`errors` 记录失败原因，`warnings` 提示需要核对的事项。部分成功时 `isError` 仍为真，请检查已经保存的文件和恢复码，避免重新提交整批。

## 文件位置与恢复

1. 优先传入项目根目录 `project_dir`。客户端提供 MCP roots 时，路径必须在声明的工作区内。只有一个根目录时可省略，多根目录需要明确指定。没有 roots 时从进程当前目录向上找项目标记，无法识别则在提交前停止。请仅在可信客户端中使用服务。
2. 默认保存到 `<项目>/art_source/images/`，预检目录可写性，下载并校验图片后才以唯一文件名落盘。输入文件路径必须相对于项目目录。支持 PNG、JPEG、WebP 静态图，单张输出不超过 24 MiB，每次最多 4 张输入且合计不超过 24 MiB，单图不超过 16,777,216 像素。
3. 服务不会自动重发生成或编辑 POST。下载地址只允许公网标准 HTTPS，独立连接不附带 API 密钥和 Cookie，最多跟随三次重定向。长连接中断时优先使用 Range 续传，校验文件长度和重叠字节。若服务端忽略 Range 并返回 200，将从头下载。
4. 获得下载地址或异步任务号后，服务会尝试保存本机恢复记录。Windows 使用 DPAPI，其他系统使用操作系统凭据库。恢复码绑定输出目录，成功后清除，一小时后失效，过期文件在后续保存或恢复时清理。无法保存恢复记录时，工具会在 `warnings` 中提示，普通传输仍可继续。重启后通过恢复码重新下载或继续查询任务，未完成的图片字节只在单次调用期间保留。
5. 若只收到半段 Base64、等待响应头时断开或链接已被服务商清理，可能无法自动恢复。先查服务商记录和画廊。即使没有保存文件，也可能已经计费。

### 批量图片的恢复

每批最多同时下载两张图片。混合批次会优先处理已收到的内联图片，以免下载超时导致它们丢失。文件列表和预览按原始顺序返回。单项格式错误会保留同批可用图片。服务商返回的图片数量超过请求值时，整批停止保存，请先核对服务商记录和映射。

从 0.1.1 起，异步任务记录原始请求数量和已处理的数组位置。例如请求两张、只收到一张时，工具返回已保存文件、数量不符的错误以及可用的恢复码。恢复时跳过已保存或已有独立下载码的位置。若返回多个恢复码，每个码分别调用一次 `media_recover`。相同恢复码同一时间只允许一个调用使用。看到正在使用的提示时，请等待原调用结束后再查 `media_status`。

去重依赖服务商在多次查询中保持数组位置稳定。恢复部分完成的任务前，请保持原有 `result` 映射。旧版记录没有请求数量时，工具会提示无法核对张数。进度未能持久化时，请先检查已保存的文件，避免重复下载。更新进度不会延长原恢复码的有效期。若工具警告某个已完成的恢复码无法清理，请勿再次使用该码。若写盘时取消调用，服务会先完成已开始的写入和恢复记录更新。重新连接后，请先检查输出目录和 `media_status`。

## 排查与更新

| 现象 | 先检查 |
| --- | --- |
| 工具列表为空 | 运行 `self-test`，核对客户端使用的绝对路径，重新连接客户端 |
| 本机 CLI 成功，客户端缺少配置 | 比较运行账户、`MEDIA_API_CONFIG` 和密钥环境变量，确认凭据库对该进程可用 |
| API 返回 400 / 422 | 检查模型名、路径是否重复、尺寸和数量。接口不接受返回格式时将 `response_format` 设为 `omit` |
| API 返回成功但没有图片 | 核对 `result` 映射、`poll` 的任务号与状态值。先检查 `media_status` 是否有恢复码 |
| 图片下载被拒绝 | 内网、非 HTTPS 或需要额外授权的下载 URL 不受支持。可让服务直接返回 Base64 或图片字节 |
| 工具在任务结束前退出 | 检查客户端工具超时是否大于 profile 总时限。若使用代理，注意本服务默认不继承系统代理 |
| Windows 找不到 Python 模块 | 使用运行 `client-config` 时所用的虚拟环境，确认已执行 `python -m pip install .` |

更新时在仓库目录执行 `git pull --ff-only`，再用同一虚拟环境执行 `python -m pip install --upgrade .`，然后重连客户端。卸载时移除客户端中的 `media_api` 条目和独立虚拟环境。可以按需从系统凭据库移除本服务条目，清理用户配置目录并在提供商后台撤销密钥。项目原图不会随卸载删除。

## 开发与验证

在独立开发环境内执行以下命令。所有测试都使用模拟接口，不需要任何真实 API 密钥。

```bash
python -m pip install -e . ruff
python -m unittest discover -s tests -t . -v
python -m media_api_mcp self-test
ruff check src tests
ruff format --check src tests
```

可选的 [GitHub Actions 工作流示例](docs/github-actions.example.yml) 覆盖 Linux、Windows 和 macOS。需要自动测试时，将它复制到你仓库的 `.github/workflows/test.yml`，并使用有权管理工作流的账户提交。此示例不需要 API 密钥。

`settings.py` 和 `adapters.py` 负责本地配置、数据模板与返回映射。`transport.py` 和 `receipts.py` 负责 HTTP 与恢复。`images.py` 负责图片检查与保存。新增媒体类型时可以复用传输层，同时单独定义该类型的输入限制、文件校验和 MCP 工具。
