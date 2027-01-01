<p align="center"><img src="assets/readme-hero.svg" alt="GemBridge — Lucas Mateo Tabares Franco" width="100%"></p>

<p align="center"><strong>Fork de Lucas Mateo Tabares Franco</strong> · Proyecto original: <a href="https://github.com/mingzi206-gh/GemBridge">mingzi206-gh/GemBridge</a></p>

**Bridge cloud AI web clients (Gemini Web, Claude Web, Meta Muse) and local coding agents safely over HTTPS: 2 Python deps, auto snapshots, and a 60fps orbital `/ui` console.**

[![PyPI](https://img.shields.io/pypi/v/gembridge)](https://pypi.org/project/gembridge/)
[![CI](https://github.com/iglm/GemBridge/actions/workflows/ci.yml/badge.svg)](https://github.com/iglm/GemBridge/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/mingzi206-gh/GemBridge)](https://github.com/iglm/GemBridge/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://github.com/iglm/GemBridge/blob/main/LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-3776ab.svg)](https://github.com/iglm/GemBridge/blob/main/pyproject.toml)

**English** | [简体中文](https://github.com/iglm/GemBridge/blob/main/README_zh.md) | [繁體中文](https://github.com/iglm/GemBridge/blob/main/README_zh-TW.md) | [日本語](https://github.com/iglm/GemBridge/blob/main/README_ja.md) | [Español](https://github.com/iglm/GemBridge/blob/main/README_es.md) | [한국어](https://github.com/iglm/GemBridge/blob/main/README_ko.md) | [Security Policy](https://github.com/iglm/GemBridge/blob/main/SECURITY.md) | [Changelog](https://github.com/iglm/GemBridge/blob/main/CHANGELOG.md)

<br/>

<img src="assets/demo.gif" alt="GemBridge v0.14 Demo" width="100%" />

<sub>Runs locally on Python 3.11+ with two core dependencies (<code>starlette</code>, <code>uvicorn</code>) and a 6-language loopback control console at <code>http://127.0.0.1:8787/ui</code>.</sub>

## Quickstart

Requires Python 3.11+ and an HTTPS endpoint for cloud clients ([cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) for an instant free URL, [Tailscale Funnel](https://tailscale.com/) for a permanent URL, or your own reverse proxy via `--public-url`).

```bash
uvx gembridge up
```

First run opens the loopback `/ui` Setup Wizard in your browser automatically to pick a workspace (or skip folder selection for Pure MCP Hub Router mode) and security profile (pass `--no-open` to skip; see [CLI Reference](https://github.com/iglm/GemBridge/blob/casa/docs/CLI-REFERENCE.md) for all flags).

Need read-only audit mode? Run `uvx gembridge up --workspace /path/to/code --read-only`. For daily use or OS background services, install persistently with `pip install gembridge` (optional `pip install "gembridge[office]"` for `.xlsx`/`.docx`/`.pdf`).

### Connect in 3 steps

1. **Copy your HTTPS MCP URL**: Grab the `/mcp` URL (or `/mcp/ro` for read-only) from `http://127.0.0.1:8787/ui` or terminal output and add it as a Custom MCP server in **Gemini Web**, **Claude Web**, **Meta Muse**, or your IDE.
2. **Authorize with a 2-minute pairing code**: Click **Generate 2m Pairing Code** in `/ui` (or run `gembridge pair`) and paste the one-time `XXXX-XXXX` code on the consent screen so your master token stays private.
3. **Open a new chat and mention `@Gembridge`**: Cloud web connectors do not auto-attach to existing chats or plain prompts. Open a **new chat** and type **`@Gembridge`** (matching your connector name), e.g. `@Gembridge inspect my local workspace`.

> **Gemini Web popup tip**: Open [`https://gemini.google.com/customize/connectors`](https://gemini.google.com/customize/connectors) -> select your connector -> **Available actions** -> change **Read only** to **Always allow** (or use **Task** mode for multi-step runs; full tips in [Gemini Web Guide](https://github.com/iglm/GemBridge/blob/main/docs/GEMINI-WEB-GUIDE.md)).

## Why GemBridge

- **Draggable Orbital Multi-Client Topology (`/ui`)**: Visualize connected cloud web clients (**Gemini Web**, **Claude Web**, **Meta Muse**) and local IDEs around the central `GemBridge Hub` orb with 60fps drag-and-drop layout persistence, live directional `collab_board` flow arrows, automatic zombie-grant filtering, and inline **Replace / Alias / Revoke** controls.
- **Focused 5-Tool Local IDE Stdio MCP Bridge (`gembridge mcp setup`)**: Connect **Antigravity, Cursor, Codex CLI, Claude Code, VS Code, or OpenCode** in one zero-secret command (`--preset ide`: `gembridge_status`, `gembridge_control`, `gembridge_dispatch`, `collab_board`, `memory_manage`) with zero cloud schema bloat and provider-neutral read-only research/review dispatch (`collab_workers.json` or local CLIs; opt-in fail-closed board auto-reply relay is OFF by default).
- **Native Remote MCP (`/mcp`) & Zero-Leak OAuth 2.1 Replace**: Streamable HTTP via Tailscale Funnel, `cloudflared`, or custom HTTPS proxies, protected by 2-min one-time pairing codes, PKCE S256, zero-enumeration `/oauth/authorize` same-alias auto-replacement, and 1-click loopback slot-targeted reconnect codes.
- **Loopback-Only Console (`/ui`)**: Local 6-language control panel with collapsible sidebar returns `404` on any proxy request, with opt-in token-gated `--ui-lan` mode for headless Linux.
- **Profiles, Snapshots & Redaction**: Live-switch `power`, `standard`, and `readonly` profiles or `/mcp/ro`, backed by pre-mutation snapshots, 1-click diff rollback, and 32-pattern secret redaction.
- **Unified MCP Hub, Pure Router & Isolated Worktrees**: Aggregate local `stdio` servers and remote HTTP MCPs (plus multi-device federation and 1-click folderless Hub-only routing) with `direct`/`catalog` modes, 1-RTT batch calls, SWR refresh, isolated Git safe copies, and multi-judge parallel cross-review.

<details>
<summary><strong>Already using Gemini Desktop App or GitHub Web integration? Why GemBridge?</strong></summary>

- **Uncommitted dirty working tree & real local runners**: Inspect live `git diff` edits and run local test/build suites (`pytest`, `npm`, `cargo`, dev servers) before committing or pushing.
- **Isolated safe-copy builds & independent AI Judge**: Run multi-agent DAG workflows in isolated Git worktrees without touching your main branch, cross-audited by a separate AI engine with 1-click auto-fix and merge.
- **Multi-machine MCP Hub & pure router mode**: Bridge local `stdio` and remote GPU/VPS/NAS HTTP MCP servers behind one endpoint, or run as a folderless Pure MCP Hub Router in 1 click.
- **32-pattern secret redaction & 1-click snapshot rollback**: Pre-mutation checkpoints, PathJail secret exclusions, and browser-native HTTPS support across Google Workspace accounts and all regions.

</details>

## Permission profiles

Switch profiles live in `/ui` without restarting (core ships 2 dependencies: `starlette` and `uvicorn`; optional `[office]` adds 2 tools in `power`/`standard`, 1 in `readonly`):

| Profile | Native tools | Capabilities |
| :--- | :--- | :--- |
| `power` *(default)* | 24 | Full workspace edits, batch search, snapshots/rollback, memory & collab board, `shell_exec`, persistent processes, guarded `git push` |
| `standard` | 22 | Workspace edits, snapshots/rollback, memory & collab board, and 10 allowlisted dev runners (`git`, `rg`, `pytest`, etc.), no arbitrary shell |
| `readonly` | 15 | Listing, search, outlines, file/image reads, read-only memory/collab, `workspace_spec`, and read-only `git`/loopback probes (`/mcp/ro`) |

> [!WARNING]
> **Security & Provider Policy**: Connecting Gemini or any cloud client to GemBridge does not change provider terms, quotas, or abuse protections; respect limit/`429` signals and never rotate accounts or API keys to combine allowances.
> Start with least privilege (`/mcp/ro` or `gembridge pair --read-only`), treat your master token as local shell access (never commit `gateway.env`), and use **Pause writes** (`423 Locked`) or `gembridge rotate-token` if exposed.
> Guardrails protect against accidental drift and are not a multi-tenant VM; read [`SECURITY.md`](https://github.com/iglm/GemBridge/blob/casa/SECURITY.md), [`docs/SECURITY-AND-LIMITS.md`](https://github.com/iglm/GemBridge/blob/casa/docs/SECURITY-AND-LIMITS.md), and [`docs/PROVIDER-POLICY.md`](https://github.com/iglm/GemBridge/blob/casa/docs/PROVIDER-POLICY.md) before running scheduled, unattended, or multi-client workloads.

<details>
<summary><strong>IDE & CLI client config snippets (Claude Code, Codex CLI, OpenCode, Cursor, VS Code, Gemini CLI)</strong></summary>

Replace `https://YOUR-HOST/mcp` with your tunnel or tailnet URL (or `/mcp/ro` for read-only). OAuth 2.1 clients can omit `headers` and sign in with `gembridge pair`. For **Gemini macOS Local MCP**, see [`examples/gemini-macos/README.md`](https://github.com/iglm/GemBridge/blob/main/examples/gemini-macos/README.md).

**Claude Code** (`.mcp.json`, or run `claude mcp add --transport http gembridge https://YOUR-HOST/mcp`):

```json
{ "mcpServers": { "gembridge": { "type": "http", "url": "https://YOUR-HOST/mcp", "headers": { "Authorization": "Bearer ${TASK_GATEWAY_TOKEN}" } } } }
```

**Codex CLI** (`~/.codex/config.toml`, or run `codex mcp add gembridge --url https://YOUR-HOST/mcp --bearer-token-env-var TASK_GATEWAY_TOKEN`):

```toml
[mcp_servers.gembridge]
url = "https://YOUR-HOST/mcp"
bearer_token_env_var = "TASK_GATEWAY_TOKEN"
```

**OpenCode** (`opencode.json`, or omit `"oauth": false` and `"headers"` for automatic OAuth 2.1):

```json
{ "$schema": "https://opencode.ai/config.json", "mcp": { "servers": { "gembridge": { "type": "remote", "url": "https://YOUR-HOST/mcp", "oauth": false, "headers": { "Authorization": "Bearer {env:TASK_GATEWAY_TOKEN}" } } } } }
```

**Cursor** (`.cursor/mcp.json`):

```json
{ "mcpServers": { "gembridge": { "url": "https://YOUR-HOST/mcp", "headers": { "Authorization": "Bearer ${env:TASK_GATEWAY_TOKEN}" } } } }
```

**VS Code / Copilot** (`.vscode/mcp.json`, OAuth 2.1 automatic):

```json
{ "servers": { "gembridge": { "type": "http", "url": "https://YOUR-HOST/mcp" } } }
```

**Gemini CLI** (`.gemini/settings.json`, Streamable HTTP via `httpUrl`):

```json
{ "mcpServers": { "gembridge": { "httpUrl": "https://YOUR-HOST/mcp", "headers": { "Authorization": "Bearer $TASK_GATEWAY_TOKEN" }, "trust": true } } }
```

Client-side auto-approval: Claude Code `permissions.allow: ["mcp__gembridge__*"]`, Cursor Auto-Run / MCP allowlist, VS Code `chat.tools.autoApprove`, Gemini CLI `"trust": true`.

</details>

## Documentation

- [`docs/CLI-REFERENCE.md`](https://github.com/iglm/GemBridge/blob/casa/docs/CLI-REFERENCE.md): All 10 CLI subcommands, Pure MCP Hub Router mode (`--hub-only`), `--no-open`, `--public-url`, `[office]` extra, and OS background services.
- [`docs/CONFIGURATION.md`](https://github.com/iglm/GemBridge/blob/casa/docs/CONFIGURATION.md): Full `gateway.env` reference, `TASK_GATEWAY_HUB_ONLY`, opt-in guardrails, ambient project rules/trust gate/`@skill:` mounts, and vision/OCR fallback settings.
- [`docs/GEMINI-WEB-GUIDE.md`](https://github.com/iglm/GemBridge/blob/casa/docs/GEMINI-WEB-GUIDE.md): `@Gembridge` activation, Gemini Web <-> Local Coding Agent handoff, 1-RTT speedups, `ImageContent` fallbacks, and Desktop App FAQ.
- [`docs/GROK-WORKFLOW.md`](https://github.com/iglm/GemBridge/blob/casa/docs/GROK-WORKFLOW.md): Pairing xAI Grok / Grok Build and OpenAI-compatible MCP clients with `/mcp`, `/mcp/ro`, isolated Git worktrees, and optional xAI vision fallback.
- [`docs/SECURITY-AND-LIMITS.md`](https://github.com/iglm/GemBridge/blob/casa/docs/SECURITY-AND-LIMITS.md): Authoritative security contract covering profiles, PathJail & positive CLI allowlists, 32-pattern redaction, 2-tier SSRF multi-IP guard, `/ui` proxy `404`, and hard payload/LRU bounds.
- [`docs/ARCHITECTURE.md`](https://github.com/iglm/GemBridge/blob/casa/docs/ARCHITECTURE.md): System diagram, endpoint/trust boundaries, quota/speed engineering, and internal module map (see also [`CONTRIBUTING.md`](https://github.com/iglm/GemBridge/blob/casa/CONTRIBUTING.md)).
- [`docs/PROVIDER-POLICY.md`](https://github.com/iglm/GemBridge/blob/casa/docs/PROVIDER-POLICY.md): Cloud provider terms, safe-use rules, concurrency limits, and account protection guidance.
- [`docs/MULTI-DEVICE-FEDERATION.md`](https://github.com/iglm/GemBridge/blob/casa/docs/MULTI-DEVICE-FEDERATION.md): Mount another machine's GemBridge `/mcp` or `/mcp/ro` over Tailscale or LAN via MCP Hub.
- [`docs/CACHED-TOOLS-REFRESH.md`](https://github.com/iglm/GemBridge/blob/casa/docs/CACHED-TOOLS-REFRESH.md): Zero-config SWR tool-cache refresh guarantees for bridged MCP Hub servers.
- [`docs/custom-reverse-proxy.md`](https://github.com/iglm/GemBridge/blob/casa/docs/custom-reverse-proxy.md): Hardened Caddy, Nginx, and frp templates for custom domains (`--public-url`).
- [`docs/tailscale-only.md`](https://github.com/iglm/GemBridge/blob/casa/docs/tailscale-only.md): Private tailnet-only access via `tailscale serve` and headless Linux `/ui` options.

## Diagnostics & License

Run `gembridge doctor` (or `gembridge doctor --live`) to verify local health, file ACLs, workspace guardrails, and tunnel status. Licensed under [MIT](https://github.com/iglm/GemBridge/blob/main/LICENSE).

---

*GemBridge is an independent open-source project and is not affiliated with, sponsored by, or endorsed by Google, Anthropic, Meta, or any AI provider.*

## Fork iglm/GemBridge (rama casa)

Rama `casa` integrada sobre upstream v0.12.4: el gateway, `memory_store`
(memoria persistente SQLite+FTS5) y `collab_board` (tablón multiagente)
son del upstream y no se duplican. Casa añade la capa de trabajo con
garantías que el upstream no trae: (1) cola por tandas con 6 estados, bloqueo
codificado y verificación obligatoria antes de terminar
(`mission_queue`); (2) briefs de apertura/cierre y compactación con
digest trazable ligados a tandas (`memory_bank`, ya no memoria genérica:
esa la cubre `memory_store`); (3) selector de contexto con presupuesto,
diff/rollback por checkpoint y tarjetas de recuperación de sesión
(`context_tools`, CLI `python -m context_tools`); (4) diagnóstico e
instalador (`scripts/doctor_casa.py`, `install.sh`). Enjambre, panel,
paralelismo y métricas siguen experimentales internos. Clasificación y
resolución de duplicados con v0.9.5: `docs/CORE-EXPERIMENTAL.md` y
`docs/V090-INTEGRACION.md`. `main` sigue siendo espejo limpio del
upstream; sin pull request sin palabra expresa del dueño del fork.

Nota de la casa (2026-12-10, Lucas Mateo Tabares Franco): este fork es
el bus de datos de un **sistema operativo de agentes** — Muse 1
procesador verificador, Muse 6/7/8/9/10 núcleos, Hermes planificador,
cola de misiones como tabla de procesos, beacon firmado como
interrupciones, watchdog de leases, RAM de intermedios que se libera
al completar, GitHub como disco/cerebro y Lucas como root. Estado
honesto: en observación, sin sonda limpia completa todavía por núcleo.
Mapa completo en el companion:
[docs/agent-operating-system.md](https://github.com/iglm/gembridge-companion/blob/main/docs/agent-operating-system.md)
y en el repo cerebro `iglm/respaldo-muse`,
`sucesion/metodologia-casa/SISTEMA-OPERATIVO-DE-AGENTES-2026-12-10.md`.
Esta nota vive solo en la rama `casa`; `main` sigue espejo limpio del
upstream.
