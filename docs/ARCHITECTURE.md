# GemBridge Architecture

GemBridge is a zero-build, two-dependency (`starlette`, `uvicorn`) Python 3.11+ local ASGI gateway that bridges cloud AI web clients and local IDEs/CLIs to local repositories, dev runners, and aggregated MCP servers over HTTPS.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/mingzi206-gh/GemBridge/main/assets/architecture-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/mingzi206-gh/GemBridge/main/assets/architecture.svg">
  <img alt="GemBridge Architecture" src="https://raw.githubusercontent.com/mingzi206-gh/GemBridge/main/assets/architecture.svg">
</picture>

## Runtime Endpoints & Trust Boundaries

| Surface | Path | Auth & Isolation Boundary |
| :--- | :--- | :--- |
| **Native Remote MCP** | `/mcp` | Streamable HTTP (`2025-11-25`, with `notifications/progress` SSE keepalive when `progressToken` is supplied). Protected by OAuth 2.1 (PKCE S256, RFC 7591 confidential DCR, 2-minute one-time pairing codes, refresh token family revocation) or Bearer token. |
| **Read-Only Clamped MCP** | `/mcp/ro` | Identical MCP Streamable HTTP protocol, hard-clamped to the `readonly` profile regardless of the global profile setting. |
| **OAuth 2.1 Discovery & Auth** | `/.well-known/*`, `/oauth/*` | RFC 9728 Protected Resource Metadata, RFC 8414 Authorization Server Metadata, Dynamic Client Registration, and 6-locale consent pages. |
| **REST & Async Jobs API** | `/v1/*`, `/jobs` | Modular domain REST endpoints (`files`, `exec_jobs`, `state`, `extras`) plus SQLite-backed async job queue (`state/task_jobs.db`) with live log buffers and cancellation. |
| **Local Control Center** | `/ui`, `/_local/*` | Loopback-only and zero-login by default (`http://127.0.0.1:8787/ui`); **any request carrying proxy or tunnel headers returns `404`**. Opt-in `--ui-lan` (`TASK_GATEWAY_UI_ALLOW_LAN=1`) adds private CIDR allowlists, master-token `HttpOnly` session cookies, DNS-rebinding defense, CSRF tokens, and nonce CSP across 6 built-in locales (`en`, `zh`, `zh-TW`, `ja`, `es`, `ko`). |

## Key Engineering Design Points

- **Cloud-Web Quota & Speed Optimizations**: Losslessly slimmed native MCP schemas (~45% smaller in Power mode, up to ~61% with the 1-click **Solo Lite** optional-toolset preset in `/ui` + persistent `t`/`kt`/`Mt` token telemetry), zero-dependency symbol slicing (`files_read(symbol="...")` / `files_read_batch`), atomic edit + inline verify + optional auto-rollback (`files_patch(..., verify="pytest ...", rollback_on_fail=true)` with `.venv` auto-detection and `sha256` concurrent-edit guard), framework-aware post-redaction log compaction (`compact=true` and opt-in `> 8 KB` auto-compact while keeping `files_read`/`files_patch` 100% lossless), batched search/glob/outline (`files_search_batch`, 1 to 8 concurrent queries per turn), cached `tools/list`, 1-shot session orientation (`workspace_spec`), event-driven smart waits, and pure-sleep fast-fail guardrails.
- **Persistent Memory & Multi-Client Collaboration**: Zero-dependency SQLite WAL + FTS5 shared memory (`memory_manage`, 3-layer progressive disclosure, human-pinned rules, automatic conflict detection and 1-click yield to external memory MCPs like `magpie-memory` or `mem0`), plus a multi-client / multi-agent coordination board (`collab_board` with structured blocker inbox `action="blockers"` and verification gate), advisory file leases, OAuth client aliases, and silent Auto Flight Recorder (`activity_trail`) for 1-turn handoffs across web clients, CLIs, and IDEs.
- **Unified MCP Hub (Local `stdio` + Remote HTTP & Federation)**: Discovers local `stdio` servers from Claude Desktop, Claude Code, Cursor, Antigravity, Gemini CLI, VS Code, Windsurf, and Codex CLI, offers 1-click presets (`chrome-devtools` with automatic `127.0.0.1:9222` CDP detection, `playwright`, `context7`, `memory`, `sequential-thinking`), and bridges remote Streamable HTTP MCP servers with DNS-pinned SSRF protection and built-in OAuth 2.1 PKCE. Supports `direct`/`catalog` exposure routing (48 KB output caps), zero-config SWR tool-cache refresh ([`CACHED-TOOLS-REFRESH.md`](CACHED-TOOLS-REFRESH.md)), auto-async promotion into background `hub_*` jobs, and multi-device federation with `X-GemBridge-Via` loop protection ([`MULTI-DEVICE-FEDERATION.md`](MULTI-DEVICE-FEDERATION.md)).
- **Ambient Context & Vision Fallbacks**: Pure-stdlib Context Substrate (`gateway/context_substrate.py`) delivers progressive `AGENTS.md`/`CLAUDE.md`/`GEMINI.md` rules and read-only `@skill:<id>` namespaces gated by a Smart-Default Trust Gate, while `gateway/vision_bridge.py` provides opt-in Ollama/LM Studio/Gemini REST vision fallback and offline OS OCR for `files_read_image` (see [`CONFIGURATION.md`](CONFIGURATION.md)).
- **Defense-in-Depth Guardrails**: Automatic pre-mutation file snapshots with diff/rollback, workspace path isolation keeping `.env`, `.ssh`, private keys, OS core directories, protected local control ports (CDP/proxy/GUI), and `~/.local-agent-gateway` out of reach, secret plus `Set-Cookie`/`Authorization` output redaction, and an instant `423 Locked` **Pause writes** kill switch in `/ui`.

## Internal Module Map

| Path | Role |
| :--- | :--- |
| `gateway/task_gateway.py` & `gateway/routes/` | Loopback ASGI server (`127.0.0.1:8787`), modular REST `/v1/*` routes (`files`, `exec_jobs`, `state`, `extras`; `rest_routes.py` facade), `/jobs`, live `RuntimeConfig` |
| `gateway/mcp/` & `gateway/oauth_server.py` | Native MCP Streamable HTTP (`/mcp`: `schemas`, `instructions`, `dispatch`, `transport`; `mcp_server.py` facade), SSE notifications, OAuth 2.1 PKCE/DCR & 2-minute pairing codes |
| `gateway/hub/` & `gateway/mcp_hub.py` | Modular MCP Hub (`manager`, `stdio_transport`, `http_transport`, `oauth_client`, `net_guard`, `jobs`, SWR cache; `mcp_hub.py` facade), editor discovery, 1-click presets, `direct`/`catalog` routing, multi-device federation |
| `gateway/local_ui.py` & `ui_assets/` | Zero-build Local Control Center (`/ui`) with `UiAccessGuard` (loopback-only default + opt-in `--ui-lan` token login), strict proxy `404`, CSRF, and nonce CSP |
| `gateway/code_tools.py`, `context_substrate.py`, `office_ops.py`, `vision_bridge.py`, `runtime_extras.py` | EOL/BOM-preserving atomic file patching, unified stdlib context/rules/`@skill:` substrate, optional hardened `[office]` ops, stdlib vision/OS OCR fallback, checkpoints, persistent process pool |
| `gateway/desktop_bridge.py` | Opt-in local desktop handoff (`open_url`, non-exec `open_file`, rate-limited `notify`, clipboard) |
| `gateway/cli.py`, `doctor.py`, `service.py`, `task_gateway_ctl.py` | Unified `gembridge` CLI, diagnostics, OS background services, and process-tree supervisor |
| `gateway/session_sync.py` & `wt.py` | SQLite WAL cross-agent session handoff (`ACTIVE_SESSIONS.md`) and Git worktree manager |
| `native/rg_shim.c` | Optional Windows C shim capping `rg --json` lines to prevent 64 KiB pipe stalls on minified files |

For the full submodule layout, CI-enforced import boundaries, and contributor workflow, see [`CONTRIBUTING.md`](../CONTRIBUTING.md). For the full threat model and vulnerability disclosure policy, see [`SECURITY.md`](../SECURITY.md).
