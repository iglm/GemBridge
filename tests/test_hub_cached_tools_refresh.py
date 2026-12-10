"""Opt-in startup refresh for non-empty MCP hub cached tool lists."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import time
import unittest

from gateway import mcp_hub


def _kill_tree(pid: int) -> None:
    if pid <= 0:
        return
    try:
        os.kill(pid, signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
    except OSError:
        pass


def _tool(name: str) -> dict:
    return {
        "name": name,
        "description": name,
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
    }


def _write_child(path: Path, tools: list[dict], *, fail_tools_list: bool = False) -> None:
    path.write_text(
        "import json, sys\n"
        f"tools = {tools!r}\n"
        f"fail_tools_list = {fail_tools_list!r}\n"
        "def emit(obj):\n"
        "    sys.stdout.write(json.dumps(obj) + '\\n')\n"
        "    sys.stdout.flush()\n"
        "for raw in sys.stdin:\n"
        "    if not raw.strip():\n"
        "        continue\n"
        "    msg = json.loads(raw)\n"
        "    method = msg.get('method')\n"
        "    mid = msg.get('id')\n"
        "    if method == 'initialize':\n"
        "        emit({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':'2025-03-26',"
        "'capabilities':{'tools':{'listChanged':False}},'serverInfo':{'name':'fake','version':'1'}}})\n"
        "    elif method == 'tools/list':\n"
        "        if fail_tools_list:\n"
        "            emit({'jsonrpc':'2.0','id':mid,'error':{'code':-32000,'message':'boom'}})\n"
        "        else:\n"
        "            emit({'jsonrpc':'2.0','id':mid,'result':{'tools':tools}})\n",
        encoding="utf-8",
    )


class TestHubCachedToolsRefresh(unittest.TestCase):
    def test_opt_in_refreshes_stale_nonempty_cache_but_default_does_not(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_cache_refresh_") as td:
                root = Path(td)
                home = root / "home"
                home.mkdir()
                child = root / "child.py"
                _write_child(child, [_tool("one"), _tool("two"), _tool("three")])
                old_updated_at = time.time() - 3600
                base = {
                    "command": sys.executable,
                    "args": ["-u", str(child)],
                    "env": {},
                    "cwd": "",
                    "enabled": True,
                    "mode": "direct",
                    "read_only": True,
                    "keep_alive": False,
                    "cached_tools": [_tool("one")],
                    "cached_tools_updated_at": old_updated_at,
                }
                (home / "mcp_hub.json").write_text(
                    json.dumps(
                        {
                            "servers": {
                                "optin": {**base, "refresh_cached_tools_on_start": True},
                                "default": dict(base),
                                "disabled": {
                                    **base,
                                    "enabled": False,
                                    "refresh_cached_tools_on_start": True,
                                },
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                hub = mcp_hub.McpHub(home_dir=home, kill_tree_fn=_kill_tree)
                hub.bind_loop(asyncio.get_running_loop())
                try:
                    before = {
                        s["name"]: s for s in hub.get_ui_summary()["servers"]
                    }
                    self.assertEqual(before["optin"]["cached_tool_count"], 1)
                    self.assertIsNone(before["optin"]["live_tool_count"])
                    self.assertGreaterEqual(before["optin"]["cached_tools_age_sec"], 3590)

                    task = hub.start_background_prewarm(timeout_sec=5.0, cooldown_sec=300.0)
                    self.assertIsNotNone(task)
                    assert task is not None
                    result = await asyncio.wait_for(task, timeout=10.0)
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(result["total"], 1)

                    after = {s["name"]: s for s in hub.get_ui_summary()["servers"]}
                    self.assertEqual(after["optin"]["cached_tool_count"], 3)
                    self.assertEqual(after["optin"]["live_tool_count"], 3)
                    self.assertFalse(after["optin"]["cached_tools_stale"])
                    self.assertLess(after["optin"]["cached_tools_age_sec"], 60)
                    self.assertEqual(after["default"]["cached_tool_count"], 1)
                    self.assertIsNone(after["default"]["live_tool_count"])
                    self.assertEqual(after["disabled"]["cached_tool_count"], 1)
                    self.assertIsNone(after["disabled"]["live_tool_count"])

                    persisted = json.loads((home / "mcp_hub.json").read_text(encoding="utf-8"))
                    self.assertTrue(persisted["servers"]["optin"]["refresh_cached_tools_on_start"])
                    self.assertEqual(len(persisted["servers"]["optin"]["cached_tools"]), 3)
                finally:
                    await hub.close_all()

        asyncio.run(_run())

    def test_failed_probe_preserves_previous_cache(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_cache_fail_") as td:
                root = Path(td)
                home = root / "home"
                home.mkdir()
                child = root / "child.py"
                _write_child(child, [_tool("new")], fail_tools_list=True)
                old_tools = [_tool("old_one"), _tool("old_two")]
                old_updated_at = time.time() - 7200
                (home / "mcp_hub.json").write_text(
                    json.dumps(
                        {
                            "servers": {
                                "broken": {
                                    "command": sys.executable,
                                    "args": ["-u", str(child)],
                                    "enabled": True,
                                    "mode": "direct",
                                    "refresh_cached_tools_on_start": True,
                                    "cached_tools": old_tools,
                                    "cached_tools_updated_at": old_updated_at,
                                }
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                config_before = (home / "mcp_hub.json").read_bytes()
                hub = mcp_hub.McpHub(home_dir=home, kill_tree_fn=_kill_tree)
                hub.bind_loop(asyncio.get_running_loop())
                try:
                    result = await hub.probe_server("broken", timeout_sec=5.0)
                    self.assertFalse(result["ok"], result)
                    server = hub.get_ui_summary()["servers"][0]
                    self.assertEqual(server["cached_tool_count"], 2)
                    self.assertIsNone(server["live_tool_count"])
                    self.assertGreaterEqual(server["cached_tools_age_sec"], 7190)
                    self.assertEqual((home / "mcp_hub.json").read_bytes(), config_before)
                finally:
                    await hub.close_all()

        asyncio.run(_run())

    def test_identical_live_list_is_zero_churn(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_cache_same_") as td:
                root = Path(td)
                home = root / "home"
                home.mkdir()
                child = root / "child.py"
                tools = [_tool("one"), _tool("two")]
                _write_child(child, tools)
                updated_at = time.time() - 1800
                (home / "mcp_hub.json").write_text(
                    json.dumps(
                        {
                            "servers": {
                                "same": {
                                    "command": sys.executable,
                                    "args": ["-u", str(child)],
                                    "enabled": True,
                                    "mode": "direct",
                                    "refresh_cached_tools_on_start": True,
                                    "cached_tools": tools,
                                    "cached_tools_updated_at": updated_at,
                                }
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                callbacks: list[bool] = []
                hub = mcp_hub.McpHub(
                    home_dir=home,
                    kill_tree_fn=_kill_tree,
                    on_tools_changed=lambda: callbacks.append(True),
                )
                hub.bind_loop(asyncio.get_running_loop())
                try:
                    config_before = (home / "mcp_hub.json").read_bytes()
                    generation_before = hub.get_tools_generation()
                    result = await hub.probe_server("same", timeout_sec=5.0)
                    self.assertTrue(result["ok"], result)
                    self.assertFalse(result["cache_changed"])
                    self.assertEqual(result["cached_tool_count"], 2)
                    self.assertEqual(result["live_tool_count"], 2)
                    self.assertEqual((home / "mcp_hub.json").read_bytes(), config_before)
                    self.assertEqual(hub.get_tools_generation(), generation_before)
                    self.assertEqual(callbacks, [])
                    server = hub.get_ui_summary()["servers"][0]
                    self.assertEqual(server["cached_tools_updated_at"], updated_at)
                    self.assertGreaterEqual(server["cached_tools_age_sec"], 1790)
                finally:
                    await hub.close_all()

        asyncio.run(_run())

    def test_flag_can_be_toggled_and_is_preserved_on_upsert(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_cache_flag_") as td:
            hub = mcp_hub.McpHub(home_dir=Path(td), kill_tree_fn=_kill_tree)
            created = hub.upsert_server(
                "demo",
                command=sys.executable,
                args=["-V"],
                refresh_cached_tools_on_start=True,
            )
            self.assertTrue(created["server"]["refresh_cached_tools_on_start"])

            updated = hub.upsert_server("demo", command=sys.executable, args=["-V"])
            self.assertTrue(updated["server"]["refresh_cached_tools_on_start"])

            toggled = hub.toggle_server("demo", refresh_cached_tools_on_start=False)
            self.assertFalse(toggled["server"]["refresh_cached_tools_on_start"])


if __name__ == "__main__":
    unittest.main()
