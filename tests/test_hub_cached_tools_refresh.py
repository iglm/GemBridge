#!/usr/bin/env python3
"""Phase C tests: MCP Hub zero-config SWR cached-tools refresh, atomic replacement, rollback, and diagnostics."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from gateway import mcp_hub


def _write_fake_mcp_server(script_path: Path, tool_names: list[str], *, fail_tools_list: bool = False) -> None:
    tools_json = json.dumps(
        [
            {
                "name": name,
                "description": f"Tool {name}",
                "inputSchema": {"type": "object", "properties": {}},
                "annotations": {"readOnlyHint": True},
            }
            for name in tool_names
        ]
    )
    code = f"""import json, sys

TOOLS = json.loads({tools_json!r})
FAIL_LIST = {fail_tools_list!r}

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        resp = {{"jsonrpc": "2.0", "id": mid, "result": {{"protocolVersion": "2025-11-25", "capabilities": {{"tools": {{}}}}, "serverInfo": {{"name": "fake", "version": "1.0"}}}}}}
    elif method == "notifications/initialized":
        continue
    elif method == "tools/list":
        if FAIL_LIST:
            resp = {{"jsonrpc": "2.0", "id": mid, "error": {{"code": -32000, "message": "simulated probe failure"}}}}
        else:
            resp = {{"jsonrpc": "2.0", "id": mid, "result": {{"tools": TOOLS}}}}
    elif method == "tools/call":
        tname = (msg.get("params") or {{}}).get("name", "")
        resp = {{"jsonrpc": "2.0", "id": mid, "result": {{"content": [{{"type": "text", "text": f"ok:{{tname}}"}}], "isError": False}}}}
    else:
        if mid is None:
            continue
        resp = {{"jsonrpc": "2.0", "id": mid, "result": {{}}}}
    sys.stdout.write(json.dumps(resp) + "\\n")
    sys.stdout.flush()
"""
    script_path.write_text(code, encoding="utf-8")


class TestHubCachedToolsRefresh(unittest.TestCase):
    def test_opt_in_refresh_and_zero_churn_on_unchanged(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_hub_swr1_") as td:
            root = Path(td).resolve()
            home = root / "home"
            home.mkdir()
            srv_py = root / "srv.py"
            _write_fake_mcp_server(srv_py, ["alpha"])

            changed_calls = 0

            def _on_changed() -> None:
                nonlocal changed_calls
                changed_calls += 1

            async def _run() -> None:
                nonlocal changed_calls
                hub = mcp_hub.McpHub(home_dir=home, on_tools_changed=_on_changed, cache_ttl_sec=86400.0)
                try:
                    hub.upsert_server("demo", command=sys.executable, args=[str(srv_py)], enabled=True, mode="direct")
                    changed_calls = 0

                    r1 = await hub.probe_server("demo")
                    self.assertTrue(r1["ok"], r1)
                    self.assertTrue(r1["cache_changed"])
                    self.assertEqual(r1["cached_tool_count"], 1)
                    self.assertEqual(r1["live_tool_count"], 1)
                    self.assertEqual(changed_calls, 1)
                    gen_after_first = hub.get_tools_generation()

                    # Second probe with identical tools: zero churn, no generation bump, no callback
                    r2 = await hub.probe_server("demo")
                    self.assertTrue(r2["ok"], r2)
                    self.assertFalse(r2["cache_changed"])
                    self.assertEqual(hub.get_tools_generation(), gen_after_first)
                    self.assertEqual(changed_calls, 1)

                    # Upgrade script while preserving old mtime to isolate opt-in flag
                    orig_stat = srv_py.stat()
                    _write_fake_mcp_server(srv_py, ["alpha", "beta"])
                    os.utime(srv_py, (orig_stat.st_atime, orig_stat.st_mtime))

                    # Default opt-in=False & unchanged mtime & fresh TTL -> prewarm skips
                    pw_skip = await hub.prewarm_unprobed_servers(cooldown_sec=0.0)
                    self.assertTrue(pw_skip.get("skipped_cached"))

                    # Enable opt-in refresh_cached_tools_on_start -> prewarm refreshes atomically
                    toggled = await hub.toggle_server_async("demo", refresh_cached_tools_on_start=True)
                    self.assertTrue(toggled["server"]["refresh_cached_tools_on_start"])
                    changed_calls = 0
                    pw_ref = await hub.prewarm_unprobed_servers(cooldown_sec=0.0)
                    self.assertTrue(pw_ref["ok"])
                    self.assertEqual(changed_calls, 1)
                    names = [t["name"] for t in hub.list_exposed_tools()]
                    self.assertEqual(sorted(names), ["demo__alpha", "demo__beta"])
                finally:
                    await hub.close_all()

            asyncio.run(_run())

    def test_zero_config_mtime_drift_auto_refreshes_on_startup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_hub_mtime_") as td:
            root = Path(td).resolve()
            home = root / "home"
            home.mkdir()
            srv_py = root / "local_srv.py"
            _write_fake_mcp_server(srv_py, ["tool_a"])

            async def _run() -> None:
                hub1 = mcp_hub.McpHub(home_dir=home, cache_ttl_sec=86400.0)
                try:
                    hub1.upsert_server("script", command=sys.executable, args=[str(srv_py)], enabled=True, mode="direct")
                    r1 = await hub1.probe_server("script")
                    self.assertTrue(r1["ok"])
                    self.assertEqual(r1["cached_tool_count"], 1)
                finally:
                    await hub1.close_all()

                # Simulate upgrading the local script on disk (mtime advances) with opt-in still False
                _write_fake_mcp_server(srv_py, ["tool_a", "tool_b"])
                new_t = time.time() + 10.0
                os.utime(srv_py, (new_t, new_t))

                hub2 = mcp_hub.McpHub(home_dir=home, cache_ttl_sec=86400.0)
                try:
                    self.assertFalse(hub2._servers["script"]["refresh_cached_tools_on_start"])
                    pw = await hub2.prewarm_unprobed_servers(cooldown_sec=0.0)
                    self.assertTrue(pw["ok"])
                    self.assertFalse(pw.get("skipped_cached", False))
                    names = sorted(t["name"] for t in hub2.list_exposed_tools())
                    self.assertEqual(names, ["script__tool_a", "script__tool_b"])
                finally:
                    await hub2.close_all()

                # Next restart with unchanged mtime skips prewarm cleanly
                hub3 = mcp_hub.McpHub(home_dir=home, cache_ttl_sec=86400.0)
                try:
                    pw3 = await hub3.prewarm_unprobed_servers(cooldown_sec=0.0)
                    self.assertTrue(pw3.get("skipped_cached"))
                finally:
                    await hub3.close_all()

            asyncio.run(_run())

    def test_zero_config_ttl_expiration_refreshes_and_resets_without_generation_churn(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_hub_ttl_") as td:
            root = Path(td).resolve()
            home = root / "home"
            home.mkdir()
            srv_py = root / "ttl_srv.py"
            _write_fake_mcp_server(srv_py, ["only_tool"])

            async def _run() -> None:
                hub1 = mcp_hub.McpHub(home_dir=home, cache_ttl_sec=60.0)
                try:
                    hub1.upsert_server("ttl", command=sys.executable, args=[str(srv_py)], enabled=True, mode="direct")
                    self.assertTrue((await hub1.probe_server("ttl"))["ok"])
                    # Backdate cached_tools_updated_at past TTL on disk
                    with hub1._config_lock:
                        hub1._servers["ttl"]["cached_tools_updated_at"] = time.time() - 180.0
                        hub1._persist_config_metadata_locked()
                finally:
                    await hub1.close_all()

                changed = 0
                hub2 = mcp_hub.McpHub(
                    home_dir=home,
                    cache_ttl_sec=60.0,
                    on_tools_changed=lambda: None,
                )
                try:
                    def _bump() -> None:
                        nonlocal changed
                        changed += 1

                    hub2.set_on_tools_changed(_bump)
                    gen0 = hub2.get_tools_generation()
                    pw = await hub2.prewarm_unprobed_servers(cooldown_sec=0.0)
                    self.assertTrue(pw["ok"])
                    self.assertFalse(pw.get("skipped_cached", False))
                    # Same tools -> zero generation churn & zero tools_changed notification, yet timestamp refreshed
                    self.assertEqual(hub2.get_tools_generation(), gen0)
                    self.assertEqual(changed, 0)
                    srv_summary = hub2.get_ui_summary()["servers"][0]
                    self.assertNotIn("cached_tools_age_sec", srv_summary)
                    updated_at = srv_summary.get("cached_tools_updated_at")
                    self.assertIsNotNone(updated_at)
                    self.assertLess(abs(time.time() - float(updated_at)), 15.0)
                finally:
                    await hub2.close_all()

                # Next restart sees fresh timestamp and skips prewarm
                hub3 = mcp_hub.McpHub(home_dir=home, cache_ttl_sec=60.0)
                try:
                    pw3 = await hub3.prewarm_unprobed_servers(cooldown_sec=0.0)
                    self.assertTrue(pw3.get("skipped_cached"))
                finally:
                    await hub3.close_all()

            asyncio.run(_run())

    def test_opportunistic_background_reconcile_on_first_live_call(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_hub_opp_") as td:
            root = Path(td).resolve()
            home = root / "home"
            home.mkdir()
            srv_py = root / "opp_srv.py"
            _write_fake_mcp_server(srv_py, ["ping_tool"])

            async def _run() -> None:
                hub1 = mcp_hub.McpHub(home_dir=home, cache_ttl_sec=86400.0)
                try:
                    hub1.upsert_server("opp", command=sys.executable, args=[str(srv_py)], enabled=True, mode="direct", keep_alive=True)
                    self.assertTrue((await hub1.probe_server("opp"))["ok"])
                finally:
                    await hub1.close_all()

                # Upgrade server tool list WITHOUT advancing mtime (simulating remote/npx package update)
                orig_stat = srv_py.stat()
                _write_fake_mcp_server(srv_py, ["ping_tool", "new_tool"])
                os.utime(srv_py, (orig_stat.st_atime, orig_stat.st_mtime))

                notified = asyncio.Event()
                hub2 = mcp_hub.McpHub(home_dir=home, cache_ttl_sec=86400.0, on_tools_changed=lambda: notified.set())
                try:
                    # First live call_tool starts child and opportunistically reconciles cached tools in background
                    res = await hub2.call_tool("opp__ping_tool", {})
                    self.assertFalse(res.get("isError"), res)
                    self.assertIn("ok:ping_tool", res["content"][0]["text"])
                    await asyncio.wait_for(notified.wait(), timeout=5.0)
                    names = sorted(t["name"] for t in hub2.list_exposed_tools())
                    self.assertEqual(names, ["opp__new_tool", "opp__ping_tool"])
                    summary = hub2.get_ui_summary()["servers"][0]
                    self.assertEqual(summary["cached_tool_count"], 2)
                    self.assertEqual(summary["live_tool_count"], 2)
                    self.assertFalse(summary["cached_tools_stale"])
                    self.assertIsNotNone(summary["last_live_tools_at"])
                finally:
                    await hub2.close_all()

            asyncio.run(_run())

    def test_failed_probe_preserves_cache_and_save_error_rolls_back(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_hub_rb_") as td:
            root = Path(td).resolve()
            home = root / "home"
            home.mkdir()
            srv_py = root / "rb_srv.py"
            _write_fake_mcp_server(srv_py, ["keep_me"])

            async def _run() -> None:
                hub = mcp_hub.McpHub(home_dir=home, cache_ttl_sec=86400.0)
                try:
                    hub.upsert_server("rb", command=sys.executable, args=[str(srv_py)], enabled=True, mode="direct")
                    self.assertTrue((await hub.probe_server("rb"))["ok"])

                    # 1. Failed probe leaves previous cached tools completely intact
                    _write_fake_mcp_server(srv_py, ["should_not_appear"], fail_tools_list=True)
                    r_fail = await hub.probe_server("rb")
                    self.assertFalse(r_fail["ok"])
                    self.assertEqual([t["name"] for t in hub.list_exposed_tools()], ["rb__keep_me"])

                    # 2. Persistence error rolls back in-memory cache and exposed index cleanly
                    _write_fake_mcp_server(srv_py, ["keep_me", "new_one"])
                    with patch.object(mcp_hub, "_atomic_write_json", side_effect=OSError("disk full")):
                        r_err = await hub.probe_server("rb")
                    self.assertFalse(r_err["ok"])
                    self.assertEqual([t["name"] for t in hub.list_exposed_tools()], ["rb__keep_me"])
                    # Diagnostics reflect mismatch (live=2 vs cached=1 -> cached_tools_stale=True)
                    srv_sum = hub.get_ui_summary()["servers"][0]
                    self.assertEqual(srv_sum["cached_tool_count"], 1)
                    self.assertEqual(srv_sum["live_tool_count"], 2)
                    self.assertTrue(srv_sum["cached_tools_stale"])
                finally:
                    await hub.close_all()

            asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
