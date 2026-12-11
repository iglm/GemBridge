# MCP Hub Cached Tools Refresh (SWR)

GemBridge caches discovered child MCP tool schemas in `mcp_hub.json` so `tools/list` stays fast and zero-spawn at steady state. To prevent stale tool catalogs after upgrading child MCP servers, `McpHub` uses a **Stale-While-Revalidate (SWR)** strategy with atomic replacement and zero-churn equality checks.

## How Refresh Triggers Work

1. **Cold cache (always)**: Enabled servers with an empty `cached_tools` list are discovered during startup background prewarm.
2. **Local script / binary `mtime` drift (zero-config)**: On each successful probe, GemBridge records `cached_tools_source_mtime` from local executable/script paths referenced in `command` and `args`. If the local script or binary changes on disk, the next startup prewarm automatically refreshes its cached tools.
3. **Cache TTL expiration (zero-config, default 24h)**: Controlled by `TASK_GATEWAY_HUB_CACHE_TTL_SEC` (default `86400`; set `0` to disable TTL refresh). Once `cached_tools_updated_at` ages past the TTL, startup prewarm refreshes in the background.
4. **Opportunistic reconcile on first live start (zero-config)**: When a cached child server is lazily started for an actual `call_tool` invocation and has not reported a live `tools/list` in the current process lifetime, GemBridge schedules a debounced background `tools/list` check with zero added latency to the active call.
5. **Per-server opt-in startup refresh**: Set `"refresh_cached_tools_on_start": true` on a server entry (via `mcp_hub.json` or `/_local/api/mcp_hub/{name}/toggle`) to always re-probe on startup, useful for remote-package launchers (`npx`, `uvx`) whose local binary mtime does not change when upstream tools change.

## Safety & Zero-Churn Guarantees

- **Atomic replacement**: Existing `cached_tools` remain exposed until a complete live `tools/list` finishes. Failed probes never clear or corrupt cached tools.
- **Rollback on persistence error**: If writing `mcp_hub.json` fails, in-memory `cached_tools`, `mode`, `cached_tools_updated_at`, and `cached_tools_source_mtime` are rolled back and the exposed tool index is rebuilt.
- **Zero-churn no-op**: If the live tool list equals `cached_tools`, `_tools_generation` is not incremented and `notifications/tools/list_changed` is not emitted.

## Diagnostics

Each masked server summary (`get_ui_summary()` and `/_local/api/overview`) exposes:

- `refresh_cached_tools_on_start`
- `cached_tool_count` and `live_tool_count`
- `cached_tools_updated_at` and `cached_tools_age_sec`
- `cached_tools_stale` (`true` when `live_tool_count` differs from `cached_tool_count`)
- `last_live_tools_at`
