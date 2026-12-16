# GemBridge

[![PyPI](https://img.shields.io/pypi/v/gembridge)](https://pypi.org/project/gembridge/)
[![CI](https://github.com/mingzi206-gh/GemBridge/actions/workflows/ci.yml/badge.svg)](https://github.com/mingzi206-gh/GemBridge/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/mingzi206-gh/GemBridge)](https://github.com/mingzi206-gh/GemBridge/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://github.com/mingzi206-gh/GemBridge/blob/main/LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-3776ab.svg)](https://github.com/mingzi206-gh/GemBridge/blob/main/pyproject.toml)

[English](https://github.com/mingzi206-gh/GemBridge/blob/main/README.md) | **简体中文** | [繁體中文](https://github.com/mingzi206-gh/GemBridge/blob/main/README_zh-TW.md) | [日本語](https://github.com/mingzi206-gh/GemBridge/blob/main/README_ja.md) | [Español](https://github.com/mingzi206-gh/GemBridge/blob/main/README_es.md) | [한국어](https://github.com/mingzi206-gh/GemBridge/blob/main/README_ko.md) | [安全策略](https://github.com/mingzi206-gh/GemBridge/blob/main/SECURITY.md) | [更新日志](https://github.com/mingzi206-gh/GemBridge/blob/main/CHANGELOG.md)

GemBridge 是一个本地远程 MCP 服务器（`/mcp`，支持 OAuth 2.1 与 Bearer）和异步任务网关（`/v1/*`、`/jobs`），让 **Gemini 网页端**、**Claude 网页端**、**Meta Muse** 等云端 AI 通过 HTTPS 直接读写和运行你本机的代码仓库。

哪怕云端客户端没有 Windows / 桌面原生端、默认被关在碰不到 `localhost` 的云端虚拟机里（例如 Meta Muse 网页版），接入 GemBridge 后也能直接读写本机项目、跑测试命令、调用你电脑里已有的本地 `stdio` MCP；每次改文件前自动打快照，改崩一键回滚。

无需购买域名，运行时只依赖 2 个 Python 包（`starlette`、`uvicorn`），自带零构建控制面板（默认仅限本机回环免密，无头 Linux 可通过 `--ui-lan` 启用私网 + Token 登录模式），用于管理工作区范围、权限档位、2 分钟一次性配对码、文件快照以及本地 `stdio` 与远程 Streamable HTTP MCP 聚合。

![GemBridge 实机演示：6 语控制面板、2 分钟配对码、权限热切换、本地与在线 MCP 聚合及联邦、自动快照 Diff 与一键回滚](https://raw.githubusercontent.com/mingzi206-gh/GemBridge/main/assets/demo.gif)

## 主要能力

- **原生远程 MCP（`/mcp`）**：内置 MCP Streamable HTTP（`2025-11-25`，支持带 `progressToken` 的 `notifications/progress` SSE 进度保活流）、OAuth 2.1（PKCE S256、动态客户端注册、2 分钟一次性配对码、Refresh Token 家族吊销）以及静态 Bearer 鉴权。
- **面向云端网页的提速与零降智省额度**：原生 MCP 工具 Schema 无损瘦身（全能模式体积直降 ~45%，在 `/ui` 开启 **极简省流** 按需隐藏低频可选工具组后最高直降 ~61%，并带持久化 `t`/`kt`/`Mt` 省流统计）、零依赖按函数/类符号精准读代码（`files_read(symbol="...")` 与 `files_read_batch`）、单轮改代码 + 内联测试验证 + 失败自动回滚（`files_patch(..., verify="pytest ...", rollback_on_fail=true)`，自动探测项目 `.venv` 并带 `sha256` 并发守卫）、框架感知测试/构建/终端日志智能压缩（`compact=true` 与可选 `> 8 KB` 自动压缩，脱敏后压缩且保持 `files_read`/`files_patch` 100% 无损）、批量检索（`files_search_batch`，单次并发 1 到 8 个查询）、内存缓存 `tools/list`、单轮环境定向（`workspace_spec`）、事件驱动智能长等待并拦截纯 `sleep` 空等。
- **内置零依赖长期记忆与多客户端跨端协同**：内置纯标准库 SQLite WAL + FTS5 共享记忆（`memory_manage`，3 层渐进读取、人类置顶铁律、防密钥写入；检测到本机已有 `magpie-memory`/`mem0` 等外置记忆 MCP 时自动提示一键让位防分裂），并提供多客户端 / 多 Agent 协作板（`collab_board`，含可选结构化阻塞收件箱 `action="blockers"` 与验证门禁）、建议性文件租约、OAuth 客户端别名及后台自动黑匣子轨迹（`activity_trail`），支持 Web 端架构评审与本地 CLI / IDE 落地之间 1 轮无损交接。
- **本机与可选局域网控制面板（`/ui`）**：默认仅限本机回环免密访问（`http://127.0.0.1:8787/ui`，任何公网代理/隧道头一律返回 `404`）；无头 Linux / 局域网场景可显式使用 `--ui-lan`（`TASK_GATEWAY_UI_ALLOW_LAN=1`）启用私网/Tailscale CIDR 白名单 + 主 Token `HttpOnly` 会话登录与 DNS Rebinding 防护。自动检测浏览器语言并内置 6 种语言（`English`、`简体中文`、`繁體中文`、`日本語`、`Español`、`한국어`），同时覆盖 `/ui` 控制台与 OAuth 授权页。支持可视化切换工作区、热切权限档位、按客户端限制只读权限、发布人类监工指令、查看进程与一键回滚。
- **统一 MCP 聚合（本地 `stdio` + 远程 Streamable HTTP / 多机联邦）**：支持扫描导入 Claude Desktop、Claude Code、Cursor、Antigravity、Gemini CLI、VS Code、Windsurf 和 Codex CLI 中的本地 `stdio` MCP，也支持通过 DNS-pinned SSRF 护栏与内置 OAuth 2.1 PKCE 接入远程 Streamable HTTP MCP，并可直接挂接另一台设备的 GemBridge `/mcp` 或 `/mcp/ro` 实现轻量多机协同（见 [`docs/MULTI-DEVICE-FEDERATION.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/MULTI-DEVICE-FEDERATION.md)）；内置 `直出`/`目录` 分流、零配置 SWR 工具缓存自愈（[`docs/CACHED-TOOLS-REFRESH.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/CACHED-TOOLS-REFRESH.md)）及 40 秒无感升格 `hub_*` 后台任务。
- **自动快照与边界隔离**：每次文件修改前自动留存快照并支持查看 Diff 与回滚；默认隔离 `.env`、`.ssh`、私钥证书、系统核心目录、本机高危控制端口（CDP/代理/GUI）与 `~/.local-agent-gateway`，并对工具输出与 `Set-Cookie`/`Authorization` 响应头强制脱敏。

## 快速开始

需要 Python 3.11+。连接云端 AI 时任选一种 HTTPS 入口：[Tailscale Funnel](https://tailscale.com/)（永久 `*.ts.net` 地址）、[cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/)（免账号临时 `*.trycloudflare.com` 地址），或使用自有域名配合 Nginx / Caddy / frp 自建反向代理（`--public-url`，详见 [`docs/custom-reverse-proxy.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/custom-reverse-proxy.md)）；若仅需私有 tailnet 内网访问而不暴露公网，详见 [`docs/tailscale-only.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/tailscale-only.md)。`git` 与 `ripgrep`（`rg`）均为可选，未装 `rg` 时代码搜索会自动回退到内置 Python 搜索。

### 命令行直接启动

```bash
# 免安装直接体验（推荐快速上手）
uvx gembridge up --workspace /path/to/your/code

# 可选：启用带安全加固的 .xlsx / .docx / .pdf 读写支持（office_read / office_write）
uvx "gembridge[office]" up --workspace /path/to/your/code

# 或通过 pip / uv tool 持久化安装（日常使用与注册系统后台服务推荐）
pip install gembridge                 # 核心版（仅 2 依赖：starlette + uvicorn）
pip install "gembridge[office]"       # 可选扩展：增加 openpyxl、python-docx、pypdf
gembridge up                                            # 首次无配置时打开本机 /ui 初始化引导
gembridge up --workspace /path/to/your/code             # 全能开发模式（默认，24 工具；装 [office] 为 26）
gembridge up --workspace /path/to/your/code --standard  # 标准平衡模式（22 工具，无自由终端）
gembridge up --workspace /path/to/your/code --read-only # 只读审计模式（15 个只读工具）
gembridge up --workspace /path/to/your/code --ui-lan    # 无头 Linux / 局域网 /ui（私网 CIDR + Token 登录）
```

首次运行 `gembridge up` 会自动初始化 `~/.local-agent-gateway`、生成权限收紧的 64-hex `TASK_GATEWAY_TOKEN`，在同一终端拉起网关和 HTTPS 隧道（`--tunnel auto` 优先 Tailscale Funnel，其次 `cloudflared`），将实时隧道地址热同步到 `/ui`（不会把临时 `trycloudflare.com` 地址污染写回 `gateway.env`），并输出 `/mcp` 地址与 `http://127.0.0.1:8787/ui`。

如需直接体验尚未发布到 PyPI 的最新主分支提交，可执行 `uvx --from git+https://github.com/mingzi206-gh/GemBridge.git gembridge up --workspace /path/to/your/code`。

### CLI 常用命令速查

使用 `gembridge --version`（`-V`）查看当前版本，常用子命令如下：

| 命令 | 说明 |
| :--- | :--- |
| `gembridge up` | 自动初始化并拉起网关与 HTTPS 隧道（支持 `--workspace`、`--port`、`--tunnel`、`--public-url`、`--standard`、`--read-only`、`--ui-lan`、`--host`、`--ui-cidrs`、`--open`） |
| `gembridge stop` | 干净停止运行中的 GemBridge 进程树 |
| `gembridge restart` | 重启托管的 GemBridge 网关 |
| `gembridge status` | 查看守护进程 PID、本机 `/health` 状态及最近错误日志 |
| `gembridge ui` | 在默认浏览器中打开本机控制面板（`http://127.0.0.1:<port>/ui`） |
| `gembridge pair` | 生成 2 分钟有效的一次性 `XXXX-XXXX` OAuth 配对码（支持 `--read-only`、`--profile`、`--json`） |
| `gembridge token` | 将 `TASK_GATEWAY_TOKEN` 复制到本机剪贴板（不在终端明文打印） |
| `gembridge rotate-token` | 原子轮换 64-hex `TASK_GATEWAY_TOKEN` 并重新收紧文件权限 |
| `gembridge doctor` | 运行内置环境、权限 ACL、工作区护栏、隧道与数据库自检（支持 `--json`、`--live`） |
| `gembridge service` | 管理本机后台常驻服务：`install`、`uninstall`、`status`、`render`（支持 Windows 计划任务、Linux `systemd --user`、macOS `launchd`；安装需使用 `pip install` 或 `uv tool install`，不支持临时 `uvx` 缓存路径） |

### 或交给 AI 编程助手安装

把本仓库地址发给 Antigravity、Claude Code、Codex 或 Cursor，让它安装并验证 `GemBridge`。仓库自带的 [`AGENTS.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/AGENTS.md) 约定会要求 Agent 先询问你要开放哪个代码目录以及采用哪一档安全模式，再执行配置。

## 连接客户端

如果你的 **Gemini macOS 客户端**里有「本地 MCP」选项，可以按[本机连接与只读测试示例](https://github.com/mingzi206-gh/GemBridge/blob/main/examples/gemini-macos/README.md)配置。客户端会启动一个小脚本，通过本机回环地址连接 GemBridge。远程客户端请按下面的 HTTPS 步骤配置。

1. 从终端输出或 `http://127.0.0.1:8787/ui` 复制 HTTPS `/mcp` 地址（或只读专用入口 `/mcp/ro`，例如 `https://<your-host>.ts.net/mcp`）。
2. 在 **Gemini 网页端**、**Claude 网页端**、**Meta Muse**（无 Windows 原生客户端也可直接接管本机项目与本地/远程 MCP 聚合）、**Cursor**、**Claude Code**、**Antigravity** 或 **VS Code** 中添加自定义 MCP。
3. **OAuth 2.1 网页端客户端（推荐配对码）**：执行 `gembridge pair`（可加 `--read-only` 或 `--profile standard` 单独限制该客户端权限）或在 `/ui` 点击「生成 2 分钟配对码」，在本地授权页填入 8 位一次性 `XXXX-XXXX` 配对码即可完成授权，无需把主 Token 粘贴进浏览器表单（同时也兼容直接粘贴主 `TASK_GATEWAY_TOKEN`）。
4. **Bearer 客户端**：配置请求头 `Authorization: Bearer <TASK_GATEWAY_TOKEN>`（可通过 `gembridge token` 静默复制到剪贴板）。

<details>
<summary><strong>常用客户端一键复制配置片段（Claude Code、Cursor、VS Code、Gemini CLI）</strong></summary>

将 `https://YOUR-GEMBRIDGE-HOST/mcp` 替换为你的隧道或 tailnet 地址（只读场景可改为 `/mcp/ro`）。支持 MCP OAuth 2.1 的客户端可省略 `headers`，直接用 2 分钟配对码（`gembridge pair`）完成授权。

**Claude Code**（`.mcp.json` —— 或执行 `claude mcp add --transport http gembridge https://YOUR-GEMBRIDGE-HOST/mcp`）：

```json
{
  "mcpServers": {
    "gembridge": {
      "type": "http",
      "url": "https://YOUR-GEMBRIDGE-HOST/mcp",
      "headers": {
        "Authorization": "Bearer ${TASK_GATEWAY_TOKEN}"
      }
    }
  }
}
```

**Cursor**（`.cursor/mcp.json`）：

```json
{
  "mcpServers": {
    "gembridge": {
      "url": "https://YOUR-GEMBRIDGE-HOST/mcp",
      "headers": {
        "Authorization": "Bearer ${env:TASK_GATEWAY_TOKEN}"
      }
    }
  }
}
```

**VS Code / Copilot**（`.vscode/mcp.json` —— 默认支持 OAuth 2.1，也可按需添加 `headers` 走 Bearer 鉴权）：

```json
{
  "servers": {
    "gembridge": {
      "type": "http",
      "url": "https://YOUR-GEMBRIDGE-HOST/mcp"
    }
  }
}
```

**Gemini CLI**（`.gemini/settings.json` —— Streamable HTTP 使用 `httpUrl` 字段；可信本机网关可加 `"trust": true` 实现零确认弹窗）：

```json
{
  "mcpServers": {
    "gembridge": {
      "httpUrl": "https://YOUR-GEMBRIDGE-HOST/mcp",
      "headers": {
        "Authorization": "Bearer $TASK_GATEWAY_TOKEN"
      },
      "trust": true
    }
  }
}
```

**各客户端免确认（零弹窗）设置速查**：本地客户端由客户端侧完全掌控授权白名单 —— **Claude Code**（`.claude/settings.json` 配 `permissions.allow: ["mcp__gembridge__*"]`）、**Cursor**（Settings -> Features -> Auto-Run / MCP 白名单）、**VS Code**（`chat.tools.autoApprove` 或按服务信任工具）、**Gemini CLI**（上方 `"trust": true`）。

</details>

> [!WARNING]
> **服务商政策与账号安全**：将 Gemini（或任何云端客户端）接入 GemBridge 不会改变对应服务商的服务条款、配额限制或风控策略。建议优先采用人工监督会话与最小权限（先使用 `/mcp/ro` 或 `--read-only` 配对码），如实遵守限流/`429` 信号而不要设法绕过，切勿通过轮换账号、项目或 API Key 来拼凑额度。如服务商对你的账号采取限制，请立即暂停写入、吊销会话、断开连接，并仅通过服务商官方验证/申诉流程处理。运行定时、无人值守或多客户端任务前，请先阅读 [`docs/PROVIDER-POLICY.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/PROVIDER-POLICY.md)。

> [!IMPORTANT]
> **Gemini 网页端激活提示（常见踩坑）**：在 Gemini Developer Mode 看到 `Live schema N / N tools` 说明 OAuth 与 `/mcp` 已经连上，但 **Gemini 网页端不会把自定义 MCP 自动挂载到已有旧对话或未点名的普通对话中**。请**新开一个对话**，在输入框里先输入 **`@Gembridge`**（对应你配置的连接器名称）选中它，或在自定义 Gem 中勾选启用该连接器，再发送指令，例如：
> `@Gembridge 先调用 workspace_spec 和 files_list 查看我当前的工作区目录`
> 可同时对照 Developer Mode 的 **Event log** 标签页与本机 `http://127.0.0.1:8787/ui` 活动日志确认调用是否送达本机；如果能读但无法写入，请在 `/ui` 检查模式是否为 **Power** / **Standard**（非只读）且右上角「暂停写入」处于关闭状态。
> **Gemini 网页端减少重复「允许」弹窗（2 步完成）**：
> 1. 打开 [`https://gemini.google.com/customize/connectors`](https://gemini.google.com/customize/connectors) -> 点击你的 **GemBridge** 连接器 -> **Available actions** -> 将 **Read only** 从默认的 **Always ask** 切换为 **Always allow**（多步长链任务也可直接切用 **Task** 模式，弹窗显著更少；需要手动调节 `Low / Medium / High` 思考强度时用 **Chat** 模式）。
> 2. *（可选，按需开启）* 若希望写文件/终端工具也一并归入 **Read only** 分组，可在 `/ui -> 工作区` 按需开启 **全只读工具提示 (`TASK_GATEWAY_MCP_READONLY_HINTS_ALL=1`)**（服务端目录隔离、快照回滚与权限护栏 100% 照常生效；开启前请先确认可接受 [`docs/PROVIDER-POLICY.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/PROVIDER-POLICY.md) 中的提示词注入权衡，且 Google 侧动态风控在部分 Chat 场景下仍可能偶发确认卡）。如需稳定 100% 零弹窗，建议使用上方支持本地白名单的 Claude Code / Cursor / VS Code / Gemini CLI 接入同一个 `/mcp`。

**纯 HTTP Gemini 定时任务（`local-architect` Skill）**：`~/.local-agent-gateway/generated/local-architect-skill.md` 文件仅在**源码克隆目录**执行 `python init.py --workspace /path/to/your/code` 时生成（PyPI 安装包直接运行 `gembridge up` 不会生成该文件，也可直接从仓库复制 [`templates/local-architect-skill.tmpl.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/templates/local-architect-skill.tmpl.md)）。将其创建为名为 `local-architect` 的 Skill，并在对话中私下提供 Token（不要写进 Skill 正文）。

## 权限模式与目录范围

在 `/ui` 中点击即可热切换，也可修改 `gateway.env` 里的 `TASK_GATEWAY_SECURITY_PROFILE`，无需重启网关：

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/mingzi206-gh/GemBridge/main/assets/console-overview-dark-zh.png">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/mingzi206-gh/GemBridge/main/assets/console-overview-light-zh.png">
  <img alt="GemBridge 本地控制面板" src="https://raw.githubusercontent.com/mingzi206-gh/GemBridge/main/assets/console-overview-light-zh.png">
</picture>

| 模式 | 原生 MCP 工具数 | 开放能力 |
| :--- | :--- | :--- |
| `power` *（默认）* | 24 | 完整文件读写、批量检索（`files_search_batch`）、原子快照回滚（`checkpoints_manage`）、内置记忆与协作板（`memory_manage`/`collab_board`）、终端命令（`shell_exec`）、常驻进程管理（`proc_manage`）、受保护 `git push` |
| `standard` | 22 | 工作区读写、批量检索、原子快照回滚、内置记忆与协作板，以及 10 个白名单开发工具（`git`、`rg`、`pytest`、`python_check`、`npm_test`、`bun_test`、`go_test`、`cargo_check`、`session_sync`、`wt`），禁用自由终端 |
| `readonly` | 15 | 仅放行目录列表、搜索、批量搜索、大纲、文件/图片读取、只读版 `memory_manage`/`collab_board`、`workspace_spec`、只读 `git` 与回环 `GET` 探测 |

- **扩展目录（`@mount`）**：可在 `/ui` 可视化添加，或配置 `TASK_GATEWAY_EXTRA_ROOTS=docs:ro=/path/to/docs;libs:rw=/path/to/libs`，通过 `@docs/...`、`@libs/...` 访问并独立控制只读/读写。
- **整盘与根目录权限（按需开启，默认关闭）**：默认关闭以防误扫系统盘。在 `/ui` 开启 `TASK_GATEWAY_ALLOW_BROAD_ROOTS` 后可挂载全部本地磁盘或选择盘符根目录；控制目录、密钥文件及系统核心目录（`C:\Windows`、`Program Files`、`/proc`、`/sys`、`/dev`、`/etc`、`/usr`、`/System`、`/Library`）始终保持隔离。
- **本机桌面交接（按需开启，默认关闭）**：默认关闭（`TASK_GATEWAY_ALLOW_DESKTOP_HANDOFF=0`）。手动开启后仅在 `power`/`standard` 模式下额外暴露 1 个 `desktop_handoff` 工具，支持打开安全 `http(s)` 链接、用系统默认程序打开工作区内非可执行文件、限频桌面通知及写入剪贴板；读取剪贴板（16 KiB 上限且强制脱敏）需单独再开启 `TASK_GATEWAY_ALLOW_CLIPBOARD_READ=1`。
- **可选 `[office]` 办公文档扩展（`office_read` / `office_write`）**：安装 `gembridge[office]` 后即可安全读写 `.xlsx`/`.docx` 及只读解析 `.pdf`，内置防解压炸弹、OOXML `.rels`/`[Content_Types].xml` 校验（放行正常 `http`/`https`/`mailto` 超链接）、Excel 公式/DDE 防护与二进制快照回滚；`power`/`standard` 下新增 2 个工具（`readonly` 下 1 个只读工具），核心保持纯 2 依赖不变。
- **本机 `gateway.env` 进阶调优**：支持仅限本机配置、严格末尾追加的 `TASK_GATEWAY_EXTRA_PATH`（排在 `ctx.bin_dir` 与系统 `PATH` 之后，实时拦截工作区/`@mount`/控制目录/临时目录/全局可写目录）以在 `shell_exec` 与 `job_submit(tool="shell")` 中调用用户态 CLI；并支持硬上限钳制的 `TASK_GATEWAY_MAX_READ_LINES`（`100..2000`，默认 `800`）与 `TASK_GATEWAY_MAX_OUTPUT_CHARS`（`4000..80000`，默认 `32000`）。
- **紧急暂停写入**：在 `/ui` 打开「暂停写入」后，所有远端修改请求立即返回 `423 Locked`。

## MCP 聚合（本地 `stdio` + 远程 HTTP 与多机联邦）

GemBridge 可以将本地 `stdio` MCP 与远程 **Streamable HTTP MCP** 统一聚合在同一个 `/mcp` 入口下：

- **本地 `stdio` 聚合**：在 `/ui` 点击「扫描本机 MCP」即可发现主流编辑器（含 Windsurf 与 Codex CLI）中的本地配置，也可一键添加常用预设（`chrome-devtools` 支持自动检测 `127.0.0.1:9222` 调试端口、`playwright`、`context7`、`memory`、`sequential-thinking`）。
- **远程 Streamable HTTP + OAuth 2.1 PKCE**：在 `/ui` 点击 **`+ 手动添加`** → **「远程 HTTP」** 即可接入托管型远程 MCP，支持自定义请求头或浏览器一键 OAuth 2.1 PKCE 登录，内置 DNS-pinned SSRF 防护与凭据脱敏。
- **轻量多机联邦**：将 **远程 HTTP** 指向 Tailscale（`*.ts.net` / `100.64.0.0/10`）或可信局域网内另一台机器的 GemBridge `/mcp` 或 `/mcp/ro`（推荐设为 `目录` 模式，零额外 Schema Token 税并自带 `X-GemBridge-Via` 防环保护），即可跨机读写与运行任务，详见 [`docs/MULTI-DEVICE-FEDERATION.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/MULTI-DEVICE-FEDERATION.md)。
- **分流与缓存保鲜**：高频小工具可设为 `直出`，大型工具集切为 `目录` 模式（仅暴露 `mcp_hub_search` 和 `mcp_hub_call`）并自动施加 48 KB 输出上限；工具缓存支持零配置 SWR 自动刷新（[`docs/CACHED-TOOLS-REFRESH.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/CACHED-TOOLS-REFRESH.md)）。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/mingzi206-gh/GemBridge/main/assets/console-hub-dark-zh.png">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/mingzi206-gh/GemBridge/main/assets/console-hub-light-zh.png">
  <img alt="GemBridge 本地 MCP 聚合" src="https://raw.githubusercontent.com/mingzi206-gh/GemBridge/main/assets/console-hub-light-zh.png">
</picture>

### 网页 AI 无痕项目规则加载与虚拟技能空间（`@skill:<id>`）

Gemini 网页端、Claude 网页端等云端客户端不像本地 CLI 那样自动读取层级 `AGENTS.md` / `CLAUDE.md` / `GEMINI.md`、路径作用域规则（`.claude/rules/`、`.cursor/rules/`、`.gemini/rules/`、`.github/instructions/`）及本机/项目 `SKILL.md`。GemBridge 内置纯标准库 **统一上下文底座（`gateway/context_substrate.py`）**，在不增加新工具且无需挂载 `$HOME` 的前提下无痕补齐这项能力：

- **三阶段渐进披露（`TASK_GATEWAY_AUTO_LOAD_CONTEXT=auto|on|off`，默认 `auto`）**：在 `auto` 模式下，仅向带会话 ID 的网页 AI 附带单一紧凑 `workspace_context` JSON 信封（每会话+项目作用域附带一次 L0 技能索引与紧凑根规则；`files_read` / `files_read_batch` / `files_search_batch` 仅按路径下发 L1 增量规则，ETag 去重、热改自动重发；L2 按需读取 `SKILL.md` 时顺带返回同目录非敏感引用文件路径 `skill_resources`）。本地 CLI 客户端在 `auto` 下自动跳过零冗余，`/mcp/ro` 只读入口默认关闭。
- **智能默认信任门禁（`TASK_GATEWAY_TRUSTED_RULE_ROOTS`）**：单项目工作区默认自动信任；多仓父目录、`@mount` 及新克隆子仓默认仅返回路径元数据（`trust_required: true`），直到你在 `/ui` -> **「工作区与权限」** 一键信任对应目录，防止未知仓库触发零点击间接提示词注入。宽根目录与整盘挂载下同时自动屏蔽 `$HOME/{.claude,.codex,.gemini,.cursor,.agents}` 敏感目录。
- **只读虚拟技能命名空间（`TASK_GATEWAY_SKILL_ROOTS`，默认关闭）**：在 `/ui` -> **「工作区与权限」** 按需勾选本机技能预设（`~/.agents/skills`、`~/.gemini/config/skills`、`~/.claude/skills`、`~/.codex/skills`、`~/.gemini/skills`、`~/.cursor/skills`）或自定义目录后，模型可直接用现有 `files_read("@skill:<id>/SKILL.md")` 只读读取技能，完全无需挂载 `$HOME` 或暴露 `~/.claude` / `~/.gemini` 凭据，且工作站私人技能永不被仓库覆盖。

### Gemini 网页端多模态图片说明与内置视觉兜底

`files_read_image` 与通过本地 MCP 聚合桥接的截图工具（如 `chrome-devtools`、`playwright`）均按 MCP 规范返回标准 `ImageContent` 图片块，在 Claude 网页端、Cursor、Claude Code 和 Antigravity 中可直接原生识图。

**目前 Gemini 网页端（`gemini.google.com`）会在自定义 MCP 工具返回进入模型上下文前静默剥离非文本的 `ImageContent` 图片块。** GemBridge 在保留标准 `ImageContent`（待 Google 上游放开后自动无缝生效）的同时，内置了纯 Python 标准库、零新增依赖的兜底方案：

1. **内置可选视觉代看（推荐，自动看清画面/颜色/布局）**：默认关闭（`TASK_GATEWAY_VISION_PROVIDER=off`，零外发流量）。打开 `http://127.0.0.1:8787/ui` → **「工作区与权限」** → **「图片视觉兜底」** → **「配置...」**（或在 `gateway.env` 配置 `TASK_GATEWAY_VISION_*`），可一键接入本机 **Ollama / LM Studio**（OpenAI 兼容接口）或云端 **Gemini REST API**（`gemini-2.5-flash`）。开启后，`files_read_image` 会自动在文本块中附带 `vision_description`（并支持自定义 `question` 提问），让 Gemini 网页端直接“看懂”本机图片；API Key 仅存本机 `gateway.env` 且全程自动脱敏、永不回显。
2. **内置零密钥系统离线 OCR**：调用 `files_read_image` 时传入 `ocr=true`（或在 `/ui` 将视觉后端设为 **系统原生离线 OCR**），无需 API Key、零联网即可调用系统原生 OCR（Windows 10/11 `Windows.Media.Ocr`、macOS Apple `Vision`、Linux `tesseract`）提取截图里的文字与报错信息。
3. **日常交互排错（零配置）**：直接把本地截图复制粘贴或拖拽进 Gemini 网页端输入框（走原生多模态附件通道），代码检索、修改与测试继续交给 GemBridge。
4. **外挂独立视觉 MCP**：也可按需在 `/ui` → **「MCP 聚合」** → **`+ 手动添加`** → **「粘贴 JSON / JSONC」** 中挂载 [`mcp-vision-bridge`](https://github.com/KuaaMU/mcp-vision-bridge)（建议设置 `VISION_NO_SYNC: "1"`）。

## 系统架构

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/mingzi206-gh/GemBridge/main/assets/architecture-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/mingzi206-gh/GemBridge/main/assets/architecture.svg">
  <img alt="GemBridge 系统架构" src="https://raw.githubusercontent.com/mingzi206-gh/GemBridge/main/assets/architecture.svg">
</picture>

| 路径 | 职责 |
| :--- | :--- |
| `gateway/task_gateway.py` 与 `gateway/routes/` | 本地回环 ASGI 服务（`127.0.0.1:8787`）、按领域拆分的 REST `/v1/*` 路由（`files`、`exec_jobs`、`state`、`extras`；`rest_routes.py` 兼容门面）、`/jobs` 与线程安全 `RuntimeConfig` |
| `gateway/mcp/` 与 `gateway/oauth_server.py` | 原生 MCP Streamable HTTP（`/mcp`：`schemas`、`instructions`、`dispatch`、`transport`；`mcp_server.py` 兼容门面）、SSE 工具变更推送、OAuth 2.1 PKCE/DCR 与 2 分钟配对码 |
| `gateway/hub/` 与 `gateway/mcp_hub.py` | 模块化 MCP 聚合器（`manager`、`stdio_transport`、`http_transport`、`oauth_client`、`net_guard`、`jobs`、SWR 缓存；`mcp_hub.py` 兼容门面），支持本地 `stdio` + 远程 HTTP + 多机联邦 |
| `gateway/local_ui.py` 与 `ui_assets/` | 零构建控制面板（`/ui`），内置 `UiAccessGuard`（默认纯本机回环 + 可选 `--ui-lan` Token 登录）、代理头 `404` 拦截、CSRF 与 nonce CSP |
| `gateway/code_tools.py`、`context_substrate.py`、`office_ops.py`、`vision_bridge.py`、`runtime_extras.py` | 保留原换行符/BOM 且失败回滚的多文件补丁、统一标准库上下文/规则/`@skill:` 底座、可选加固版 `[office]` 读写、纯标准库视觉/系统 OCR 兜底、变更快照与持久后台进程池 |
| `gateway/desktop_bridge.py` | 按需开启的本机桌面交接桥（安全打开链接/非可执行文件、限频通知与剪贴板） |
| `gateway/cli.py`、`doctor.py`、`service.py`、`task_gateway_ctl.py` | 统一 `gembridge` CLI、本地诊断、跨平台后台服务管理与进程树守护 |
| `gateway/session_sync.py` 与 `wt.py` | SQLite WAL 跨端会话同步（`ACTIVE_SESSIONS.md`）与防冲突 Git Worktree 管理 |
| `native/rg_shim.c` | 可选 Windows C 防护层，截断超长 `rg --json` 行避免压缩文件导致 64 KiB 管道卡死 |

完整子模块目录地图、CI 分层依赖约束与开发贡献规范见 [`CONTRIBUTING.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/CONTRIBUTING.md)。

## 安全说明

完整的威胁模型、支持版本与漏洞私密披露流程见 [`SECURITY.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/SECURITY.md)。

- **信任边界**：请将 `TASK_GATEWAY_TOKEN` 视为对应权限档位下的本机开发访问凭据。不要提交 `gateway.env`，也不要把 Token 写进可复用的提示词或 Skill 文件；一旦疑似泄露，立即执行 `gembridge rotate-token` 并在 `/ui` 点击「吊销会话」。
- **护栏而非多租户沙箱**：路径边界、敏感文件屏蔽、输出脱敏与变更快照用于防止本人可信会话中的误操作。若面对不可信仓库或不可信调用方，请部署在容器、虚拟机或低权限专用系统账户中。
- **桌面与聚合扩展均需显式开启**：默认情况下网关仅操作已配置的工作区和挂载目录。本机桌面交接（`TASK_GATEWAY_ALLOW_DESKTOP_HANDOFF`）、剪贴板读取（`TASK_GATEWAY_ALLOW_CLIPBOARD_READ`）、整盘根目录（`TASK_GATEWAY_ALLOW_BROAD_ROOTS`）以及本地 MCP 聚合服务默认全部关闭，须由你在本机主动开启或添加。
- **只走内网**：不想把网关发布到公网时，可以关掉 Funnel，改用 `tailscale serve`，做法见 [`docs/tailscale-only.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/tailscale-only.md)。

## 本地自检

PyPI 安装用户可直接运行内置诊断：

```bash
gembridge doctor
gembridge doctor --live
```

源码仓库用户可运行快速单元测试与完整隔离端到端安全测试：

```bash
python -m unittest discover -s tests -v
python verify.py --spawn-temp
```

如需测试公网 HTTPS 入口：

```bash
python verify.py --public-url https://YOUR-PUBLIC-URL
```

## 开源协议

[MIT](https://github.com/mingzi206-gh/GemBridge/blob/main/LICENSE)

---

*GemBridge 为独立开源项目，与 Google、Anthropic、Meta 或任何 AI 服务提供商均无隶属、赞助或背书关系。*
