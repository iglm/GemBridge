# Opt-in cached-tools refresh on startup

## Problem

The MCP hub persisted each bridged server's `cached_tools` list and its
background prewarm only probed enabled servers whose cache was empty. If a
child server upgraded and exposed more tools without emitting
`notifications/tools/list_changed`, clients kept seeing the old list until an
operator manually cleared the cache or forced a refresh.

## Change

- New per-server opt-in, default off:
  `refresh_cached_tools_on_start`.
- Startup background prewarm now probes enabled servers that either have an
  empty cache or have the opt-in enabled, subject to the existing cooldown.
- A successful `tools/list` probe is normalized completely before replacement.
  The old list is never cleared first.
- Replacement is persisted through the existing atomic JSON writer under the
  hub config lock. If persistence fails, in-memory state is restored.
- If the live list is identical to the cached list, the probe is zero-churn:
  no config write, no exposed-index rebuild, and no tools-changed event.
- Failed probes preserve the previous cached list and timestamp.
- Server summaries expose cached-vs-live diagnostics:
  `cached_tool_count`, `live_tool_count`, `cached_tools_updated_at`,
  `cached_tools_age_sec`, `cached_tools_stale`, and `last_live_tools_at`.
  `live_tool_count` is `null` until a successful probe in the current process.

Enable it for one server in `mcp_hub.json`:

```json
{
  "servers": {
    "companion": {
      "refresh_cached_tools_on_start": true
    }
  }
}
```

The flag can also be set through hub upsert/toggle payloads using the same
field name. Existing servers keep the previous behavior because the default is
`false`.

## Tests

New coverage in `tests/test_hub_cached_tools_refresh.py` verifies:

1. A stale non-empty cache refreshes at startup only for the opt-in server.
2. Default and disabled servers are not probed for cached refresh.
3. A failed probe preserves the previous cache and config bytes.
4. An identical live list causes zero churn.
5. Diagnostics report cached/live counts and cache age.
6. The flag can be toggled and is preserved across upserts.

Local verification on 2026-12-10:

- New tests: 4 passed.
- Focused hub/prewarm tests: passed.
- Full discovery: 192 tests, 3 failures, 1 skipped. The 3 failures are local
  Git-environment failures (`git diff` resolves through an unavailable
  `hatch-git` command in this sandbox); one was reproduced on a pristine
  `casa` copy without this change.

## Deployment (requires Lucas's approval)

1. Back up the production checkout/commit and `mcp_hub.json`; record checksums.
2. Deploy this branch in a maintenance window without changing server flags.
3. Restart GemBridge and confirm health, OAuth metadata, and the existing
   cached tool counts.
4. Enable `refresh_cached_tools_on_start` only for the companion server.
5. Restart once more and verify diagnostics: cached count equals live count,
   cache age is fresh, and clients see the complete tool list.
6. Keep the previous release and config backup until one normal restart and
   one client reconnect have both passed.

## Rollback

1. Set `refresh_cached_tools_on_start` back to `false` if only the refresh
   behavior needs to stop; no restart is required for the flag itself to stop
   future startup refreshes, but a restart proves the old behavior.
2. For a full rollback, restore the previous production commit and the backed
   up `mcp_hub.json`, then restart GemBridge.
3. Verify health and tool counts. The added JSON fields are backward-compatible
   and are ignored by older code, so restoring the old code without restoring
   the config is also safe if the cached tool list itself is correct.
