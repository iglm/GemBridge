<div align="center">

<img src="https://raw.githubusercontent.com/mingzi206-gh/GemBridge/main/assets/logo.png?v=0.14.1" alt="GemBridge Logo" width="88" height="88" />

# GemBridge

**通过 HTTPS 将云端网页 AI（Gemini 网页端、Claude 网页端、Meta Muse）与本机编程智能体安全互联：仅 2 个核心依赖、改前自动快照、60fps 可拖拽星图 `/ui` 控制台。**

[![PyPI](https://img.shields.io/pypi/v/gembridge)](https://pypi.org/project/gembridge/)
[![CI](https://github.com/mingzi206-gh/GemBridge/actions/workflows/ci.yml/badge.svg)](https://github.com/mingzi206-gh/GemBridge/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/mingzi206-gh/GemBridge)](https://github.com/mingzi206-gh/GemBridge/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://github.com/mingzi206-gh/GemBridge/blob/main/LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-3776ab.svg)](https://github.com/mingzi206-gh/GemBridge/blob/main/pyproject.toml)

[English](https://github.com/mingzi206-gh/GemBridge/blob/main/README.md) | **简体中文** | [繁體中文](https://github.com/mingzi206-gh/GemBridge/blob/main/README_zh-TW.md) | [日本語](https://github.com/mingzi206-gh/GemBridge/blob/main/README_ja.md) | [Español](https://github.com/mingzi206-gh/GemBridge/blob/main/README_es.md) | [한국어](https://github.com/mingzi206-gh/GemBridge/blob/main/README_ko.md) | [安全策略](https://github.com/mingzi206-gh/GemBridge/blob/main/SECURITY.md) | [更新日志](https://github.com/mingzi206-gh/GemBridge/blob/main/CHANGELOG.md)

<br/>

<img src="https://raw.githubusercontent.com/mingzi206-gh/GemBridge/main/assets/demo.gif?v=0.14.1" alt="GemBridge v0.14 实机演示：60fps 可拖拽轨道星图拓扑、5 工具本地 IDE Stdio MCP 桥、2 分钟 OAuth 配对与零泄露重连替换、统一 MCP Hub 与自动快照 Diff 回滚" width="100%" />

<sub>基于 Python 3.11+（仅 <code>starlette</code>、<code>uvicorn</code> 2 个核心依赖），内置 6 语本机回环控制面板 <code>http://127.0.0.1:8787/ui</code>。</sub>

</div>

---

## 快速开始

需要 Python 3.11+ 与一个云端可访问的 HTTPS 入口（[cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) 免账号临时地址、[Tailscale Funnel](https://tailscale.com/) 永久地址，或通过 `--public-url` 接入自有反向代理）。

```bash
uvx gembridge up
```

首次运行会自动在浏览器打开本机 `/ui` 初始化引导以选择工作区（也可跳过目录选择，直接作为纯 MCP Hub 路由运行）与安全模式（传 `--no-open` 可跳过自动打开；完整参数见 [CLI 参考文档](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/CLI-REFERENCE.md)）。

如需严格只读审计模式，请运行 `uvx gembridge up --workspace /path/to/code --read-only`。日常使用或注册系统后台服务推荐持久化安装：`pip install gembridge`（可选 `pip install "gembridge[office]"` 支持 `.xlsx`/`.docx`/`.pdf`）。

### 3 步连接客户端

1. **复制 HTTPS MCP 地址**：从 `http://127.0.0.1:8787/ui` 或终端输出复制 `/mcp` 地址（只读场景用 `/mcp/ro`），在 **Gemini 网页端**、**Claude 网页端**、**Meta Muse** 或 IDE 中添加为自定义 MCP。
2. **使用 2 分钟配对码授权**：在 `/ui` 点击 **生成 2 分钟配对码**（或运行 `gembridge pair`），在授权页输入一次性 `XXXX-XXXX` 配对码，主 Token 无需接触浏览器表单。
3. **新开对话并输入 `@Gembridge` 激活**：云端网页连接器不会自动挂载到旧对话或普通提问中；请**新开一个对话**并输入 **`@Gembridge`**（对应你的连接器名称），例如 `@Gembridge 查看我当前本地工作区`。

> **Gemini 网页端减少弹窗提示**：打开 [`https://gemini.google.com/customize/connectors`](https://gemini.google.com/customize/connectors) -> 选择你的连接器 -> **Available actions** -> 将 **Read only** 设为 **Always allow**（多步任务也可使用 **Task** 模式；完整说明见 [Gemini 网页端指南](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/GEMINI-WEB-GUIDE.md)）。

## 核心特性

- **可拖拽轨道星图拓扑（`/ui`）**：以 `GemBridge Hub` 为中心同屏可视化所有已连接的云端网页客户端（**Gemini 网页端**、**Claude 网页端**、**Meta Muse**）与本机 IDE，支持 60fps 自由拖拽排布持久化、`collab_board` 方向流向点亮、超 24h 僵尸授权自动隐藏及球体详情卡直连 **重连替换 / 别名 / 吊销**。
- **精简 5 工具本地 IDE Stdio MCP 桥（`gembridge mcp setup`）**：一条零明文密钥命令即可将 **Antigravity、Cursor、Codex CLI、Claude Code、VS Code 或 OpenCode** 接入本机网关（默认 `--preset ide` 仅暴露 `gembridge_status`、`gembridge_control`、`gembridge_dispatch`、`collab_board`、`memory_manage`，零云端 Schema 负担），支持开放式只读调研与多方审查派发（实验性协作板自动回复中继默认关闭且具 4 道 Fail-Closed 护栏）。
- **原生远程 MCP（`/mcp`）与 OAuth 2.1 零泄露重连替换**：基于 Streamable HTTP，通过 Tailscale Funnel、`cloudflared` 或自建 HTTPS 代理直连云端客户端；支持 2 分钟一次性配对码、PKCE S256、公网 `/oauth/authorize` 零枚举同名自动替换与本机 `/ui` 一键槽位替换配对码。
- **纯本机回环控制面板（`/ui`）**：本地 6 语控制面板配备可折叠左侧导航栏，对任何经由公网代理或隧道的请求一律返回 `404`，无头 Linux 可按需开启带私网白名单与 Token 登录的 `--ui-lan`。
- **三档权限、自动快照与凭据脱敏**：支持在 `/ui` 热切换 `power` / `standard` / `readonly` 或走 `/mcp/ro`，改前自动快照、支持一键 Diff 回滚与 32 类凭据脱敏。
- **统一 MCP Hub、纯路由模式与隔离安全副本**：聚合本地 `stdio` 与远程 HTTP MCP（含多机联邦及一键免工作区纯 Hub 路由模式），支持 `direct`/`catalog` 分流、1-RTT 批量串行调用、SWR 缓存刷新、隔离 Git 安全副本与多裁判并行盲审。

<details>
<summary><strong>已经在用 Gemini 桌面客户端或 GitHub 网页集成？为什么还需要 GemBridge？</strong></summary>

- **未提交脏工作区与真实本地测试执行器**：无需先提交推送即可直接查看实时 `git diff`，并在本机运行 `pytest`、`npm`、`cargo` 及本地开发服务器验证改动。
- **隔离安全副本施工与独立 AI 裁判**：在独立 Git Worktree 中并行运行多智能体 DAG 任务而不触碰主分支，由另一独立 AI 盲审底层改动并支持一键返工修复与合并。
- **多机 MCP Hub 聚合与纯路由模式**：把本机 `stdio` 与远端 GPU 工作站 / VPS / NAS 上的 HTTP MCP 汇聚到同一入口，或一键以零本地目录的纯 MCP Hub 路由器运行。
- **32 类凭据自动脱敏与一键快照回滚**：改前自动生成文件快照、PathJail 敏感路径硬隔离，并原生支持 Google Workspace 企业账号与全操作系统/全地区浏览器接入。

</details>

## 权限模式

可在 `/ui` 随时热切换权限档位，无需重启网关（核心仅 2 个依赖 `starlette`、`uvicorn`；可选 `[office]` 在 `power`/`standard` 下增加 2 个工具，`readonly` 增加 1 个）：

| 模式 | 原生工具数 | 开放能力 |
| :--- | :--- | :--- |
| `power` *（默认）* | 24 | 完整工作区读写、批量检索、快照回滚、记忆与协作板、`shell_exec`、常驻进程、受保护 `git push` |
| `standard` | 22 | 工作区读写、快照回滚、记忆与协作板，以及 10 个白名单开发工具（`git`、`rg`、`pytest` 等），禁用自由终端 |
| `readonly` | 15 | 目录列表、检索、大纲、文件/图片读取、只读记忆与协作板、`workspace_spec` 及只读 `git`/回环探测（`/mcp/ro`） |

> [!WARNING]
> **安全边界与服务商政策**：将 Gemini 或任何云端客户端接入 GemBridge 不会改变服务商条款、配额或风控策略；请遵守限流/`429` 信号，切勿通过轮换账号或 API Key 拼凑额度。
> 请从最小权限起步（`/mcp/ro` 或 `gembridge pair --read-only`），将主 Token 视为本机开发访问凭据（切勿提交 `gateway.env`），疑似泄露时立即开启 **暂停写入**（`423 Locked`）并执行 `gembridge rotate-token`。
> 路径护栏用于防误操作而非多租户沙箱；运行定时、无人值守或多客户端协作任务前，请先阅读 [`SECURITY.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/SECURITY.md)、[`docs/SECURITY-AND-LIMITS.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/SECURITY-AND-LIMITS.md) 与 [`docs/PROVIDER-POLICY.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/PROVIDER-POLICY.md)。

<details>
<summary><strong>IDE 与 CLI 客户端一键复制配置片段（Claude Code、Codex CLI、OpenCode、Cursor、VS Code、Gemini CLI）</strong></summary>

将 `https://YOUR-HOST/mcp` 替换为你的隧道或 tailnet 地址（只读场景改为 `/mcp/ro`）。支持 OAuth 2.1 的客户端可省略 `headers` 并用 `gembridge pair` 授权。**Gemini macOS 客户端本地 MCP** 见 [`examples/gemini-macos/README.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/examples/gemini-macos/README.md)。

**Claude Code**（`.mcp.json`，或执行 `claude mcp add --transport http gembridge https://YOUR-HOST/mcp`）：

```json
{ "mcpServers": { "gembridge": { "type": "http", "url": "https://YOUR-HOST/mcp", "headers": { "Authorization": "Bearer ${TASK_GATEWAY_TOKEN}" } } } }
```

**Codex CLI**（`~/.codex/config.toml`，或执行 `codex mcp add gembridge --url https://YOUR-HOST/mcp --bearer-token-env-var TASK_GATEWAY_TOKEN`）：

```toml
[mcp_servers.gembridge]
url = "https://YOUR-HOST/mcp"
bearer_token_env_var = "TASK_GATEWAY_TOKEN"
```

**OpenCode**（`opencode.json`，如需自动走 OAuth 2.1 可省略 `"oauth": false` 与 `"headers"`）：

```json
{ "$schema": "https://opencode.ai/config.json", "mcp": { "servers": { "gembridge": { "type": "remote", "url": "https://YOUR-HOST/mcp", "oauth": false, "headers": { "Authorization": "Bearer {env:TASK_GATEWAY_TOKEN}" } } } } }
```

**Cursor**（`.cursor/mcp.json`）：

```json
{ "mcpServers": { "gembridge": { "url": "https://YOUR-HOST/mcp", "headers": { "Authorization": "Bearer ${env:TASK_GATEWAY_TOKEN}" } } } }
```

**VS Code / Copilot**（`.vscode/mcp.json`，自动支持 OAuth 2.1）：

```json
{ "servers": { "gembridge": { "type": "http", "url": "https://YOUR-HOST/mcp" } } }
```

**Gemini CLI**（`.gemini/settings.json`，Streamable HTTP 使用 `httpUrl`）：

```json
{ "mcpServers": { "gembridge": { "httpUrl": "https://YOUR-HOST/mcp", "headers": { "Authorization": "Bearer $TASK_GATEWAY_TOKEN" }, "trust": true } } }
```

客户端侧免确认白名单：Claude Code `permissions.allow: ["mcp__gembridge__*"]`、Cursor Auto-Run / MCP 白名单、VS Code `chat.tools.autoApprove`、Gemini CLI `"trust": true`。

</details>

## 文档索引

- [`docs/CLI-REFERENCE.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/CLI-REFERENCE.md)：全部 10 个 CLI 子命令、纯 MCP Hub 路由模式（`--hub-only`）、`--no-open`、`--public-url`、`[office]` 扩展与系统后台服务。
- [`docs/CONFIGURATION.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/CONFIGURATION.md)：完整 `gateway.env` 参数清单、`TASK_GATEWAY_HUB_ONLY`、按需开启护栏、项目规则/信任门禁/`@skill:` 技能空间与视觉/OCR 兜底配置。
- [`docs/GEMINI-WEB-GUIDE.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/GEMINI-WEB-GUIDE.md)：`@Gembridge` 激活排障、Gemini 网页端 <-> 本地编程智能体接力、1-RTT 提速、`ImageContent` 兜底与官方桌面端对比 FAQ。
- [`docs/SECURITY-AND-LIMITS.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/SECURITY-AND-LIMITS.md)：工程安全契约手册，涵盖三档权限、PathJail 与命令参数正向白名单、32 类凭据脱敏、双层 SSRF 多 IP 校验、`/ui` 代理 `404` 熔断及负载/LRU 硬上限。
- [`docs/ARCHITECTURE.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/ARCHITECTURE.md)：系统架构图、端点与隔离边界、云端省流与提速设计及内部模块地图（另见 [`CONTRIBUTING.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/CONTRIBUTING.md)）。
- [`docs/PROVIDER-POLICY.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/PROVIDER-POLICY.md)：云端服务商条款、安全使用准则、并发限制与账号保护说明。
- [`docs/MULTI-DEVICE-FEDERATION.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/MULTI-DEVICE-FEDERATION.md)：通过 MCP Hub 挂载 Tailscale 或局域网内其他设备的 GemBridge `/mcp` 或 `/mcp/ro`。
- [`docs/CACHED-TOOLS-REFRESH.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/CACHED-TOOLS-REFRESH.md)：MCP Hub 零配置 SWR 工具缓存自动刷新与回滚机制。
- [`docs/custom-reverse-proxy.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/custom-reverse-proxy.md)：自有域名（`--public-url`）的 Caddy、Nginx 与 frp 安全反代模板。
- [`docs/tailscale-only.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/tailscale-only.md)：仅走私网 Tailnet 的 `tailscale serve` 模式与无头 Linux `/ui` 访问方案。

## 本地自检与协议

运行 `gembridge doctor`（或 `gembridge doctor --live`）检查本机健康状态、文件 ACL、工作区护栏与隧道连通性。本项目基于 [MIT](https://github.com/mingzi206-gh/GemBridge/blob/main/LICENSE) 协议开源。

---

*GemBridge 为独立开源项目，与 Google、Anthropic、Meta 或任何 AI 服务提供商均无隶属、赞助或背书关系。*
