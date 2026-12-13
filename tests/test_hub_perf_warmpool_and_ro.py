"""Tests for P0/P1 MCP Hub performance, catalog turn-collapse, mcp_hub_call_ro, LRU warm-pool, and HTTP executor/gzip."""

from __future__ import annotations

import asyncio
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from gateway import mcp_discovery, mcp_hub
from gateway.hub import http_transport, net_guard, stdio_transport, transport


def _kill_tree_simple(pid: int) -> None:
    if pid <= 0:
        return
    try:
        os.kill(pid, signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
    except OSError:
        pass


def _write_warm_mock_server(script_path: Path) -> None:
    script_path.write_text(
        "import json, os, sys\n"
        "TOOLS = [\n"
        "  {'name': 'ping_ro', 'description': 'Read-only ping returning pid and cwd', 'inputSchema': {'type': 'object', 'properties': {'tag': {'type': 'string'}}}, 'annotations': {'readOnlyHint': True, 'destructiveHint': False}},\n"
        "  {'name': 'write_op', 'description': 'Mutating write op', 'inputSchema': {'type': 'object', 'properties': {'val': {'type': 'string'}}}, 'annotations': {'readOnlyHint': False, 'destructiveHint': True}},\n"
        "  {'name': 'with_sc', 'description': 'Returns upstream structuredContent', 'inputSchema': {'type': 'object', 'properties': {}}, 'annotations': {'readOnlyHint': True, 'destructiveHint': False}},\n"
        "]\n"
        "def emit(obj):\n"
        "    sys.stdout.write(json.dumps(obj) + '\\n')\n"
        "    sys.stdout.flush()\n"
        "for raw in sys.stdin:\n"
        "    raw = raw.strip()\n"
        "    if not raw:\n"
        "        continue\n"
        "    msg = json.loads(raw)\n"
        "    mid = msg.get('id')\n"
        "    m = msg.get('method')\n"
        "    if m == 'initialize':\n"
        "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'protocolVersion': '2025-03-26', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'warm-mock', 'version': '1'}}})\n"
        "    elif m == 'tools/list':\n"
        "        emit({'jsonrpc': '2.0', 'id': mid, 'result': {'tools': TOOLS}})\n"
        "    elif m == 'tools/call':\n"
        "        tn = (msg.get('params') or {}).get('name')\n"
        "        if tn == 'ping_ro':\n"
        "            payload = {'pid': os.getpid(), 'cwd': os.getcwd()}\n"
        "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'content': [{'type': 'text', 'text': json.dumps(payload)}], 'isError': False}})\n"
        "        elif tn == 'with_sc':\n"
        "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'content': [{'type': 'text', 'text': 'summary'}], 'structuredContent': {'upstream_key': 42}, 'isError': False}})\n"
        "        elif tn == 'write_op':\n"
        "            emit({'jsonrpc': '2.0', 'id': mid, 'result': {'content': [{'type': 'text', 'text': 'written'}], 'isError': False}})\n",
        encoding="utf-8",
    )


class TestHubPerfWarmpoolAndRo(unittest.TestCase):
    def test_sync_grace_25s_net_guard_accept_encoding_and_presets(self) -> None:
        self.assertEqual(transport.DEFAULT_SYNC_GRACE_SEC, 25.0)
        self.assertEqual(mcp_hub.DEFAULT_SYNC_GRACE_SEC, 25.0)
        self.assertIn("accept-encoding", net_guard._PROTOCOL_MANAGED_HEADERS)

        with tempfile.TemporaryDirectory(prefix="gb_grace_") as td:
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("TASK_GATEWAY_HUB_SYNC_GRACE_SEC", None)
                hub = mcp_hub.McpHub(home_dir=Path(td))
                self.assertEqual(hub.sync_grace_sec, 25.0)

        presets = {p["id"]: p for p in mcp_discovery.list_presets()}
        self.assertEqual(presets["chrome-devtools"]["mode"], "catalog")
        self.assertEqual(presets["playwright"]["mode"], "catalog")
        self.assertEqual(presets["context7"]["mode"], "direct")
        self.assertEqual(presets["memory"]["mode"], "direct")
        self.assertEqual(presets["sequential-thinking"]["mode"], "direct")

    def test_http_gzip_bounded_decompression_accept_encoding_strip_and_dedicated_executor(self) -> None:
        seen_accept_encoding: list[str] = []

        class _GzipHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                seen_accept_encoding.append(str(self.headers.get("Accept-Encoding") or ""))
                msg = json.loads(raw.decode("utf-8")) if raw else {}
                mid = msg.get("id")
                method = msg.get("method")
                if method == "initialize":
                    body_obj = {
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "gz-srv", "version": "1"},
                        },
                    }
                elif method == "notifications/initialized":
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                elif method == "tools/list":
                    body_obj = {
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {
                            "tools": [
                                {
                                    "name": "gz_echo",
                                    "description": "Gzipped tool",
                                    "inputSchema": {"type": "object", "properties": {}},
                                    "annotations": {"readOnlyHint": True},
                                }
                            ]
                        },
                    }
                else:
                    body_obj = {
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {"content": [{"type": "text", "text": "gz_ok"}], "isError": False},
                    }
                gz = gzip.compress(json.dumps(body_obj).encode("utf-8"))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(gz)))
                self.end_headers()
                self.wfile.write(gz)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _GzipHandler)
        srv.daemon_threads = True
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        port = int(srv.server_address[1])
        try:
            # 1. Zip-bomb cap in decompress_gzip_bounded / read_bounded_response
            bomb = gzip.compress(b"Z" * 200_000)
            self.assertLess(len(bomb), 4096)
            with self.assertRaises(ValueError):
                net_guard.decompress_gzip_bounded(bomb, max_bytes=4096)

            class _FakeResp:
                def __init__(self, payload: bytes, enc: str) -> None:
                    self._p = payload
                    self._enc = enc

                def read(self, n: int = -1) -> bytes:
                    return self._p[:n] if n >= 0 else self._p

                def getheader(self, name: str) -> str | None:
                    return self._enc if name.lower() == "content-encoding" else None

            self.assertEqual(
                net_guard.read_bounded_response(_FakeResp(gzip.compress(b'{"ok":true}'), "gzip"), limit=1024),
                b'{"ok":true}',
            )
            with self.assertRaises(ValueError):
                net_guard.read_bounded_response(_FakeResp(bomb, "gzip"), limit=4096)

            # 2. Custom Accept-Encoding header stripped & gzip response decoded via dedicated executor
            observed_threads: list[str] = []
            orig_send = http_transport.send_http_jsonrpc

            def _wrapped_send(*args: object, **kwargs: object) -> http_transport.HttpRpcResult:
                observed_threads.append(threading.current_thread().name)
                return orig_send(*args, **kwargs)  # type: ignore[arg-type]

            async def _run() -> None:
                with tempfile.TemporaryDirectory(prefix="gb_http_gz_") as td:
                    hub = mcp_hub.McpHub(home_dir=Path(td))
                    try:
                        hub.upsert_server(
                            "gzsrv",
                            transport="http",
                            url=f"http://127.0.0.1:{port}/mcp",
                            headers={"Accept-Encoding": "gzip, br", "X-Tag": "ok"},
                            mode="direct",
                            enabled=True,
                        )
                        with mock.patch.object(http_transport, "send_http_jsonrpc", side_effect=_wrapped_send):
                            pr = await hub.probe_server("gzsrv")
                            self.assertTrue(pr["ok"], pr)
                            self.assertEqual(pr["tool_count"], 1)
                            res = await hub.call_tool("gzsrv__gz_echo", {})
                            self.assertFalse(res.get("isError", False), res)
                            self.assertIn("gz_ok", res["content"][0]["text"])
                        self.assertTrue(observed_threads)
                        self.assertTrue(
                            all(tn.startswith("gembridge-hub-http") for tn in observed_threads),
                            observed_threads,
                        )
                        self.assertTrue(seen_accept_encoding)
                        self.assertTrue(
                            all("gzip" not in ae.lower() for ae in seen_accept_encoding),
                            seen_accept_encoding,
                        )
                    finally:
                        await hub.close_all()
                    self.assertIsNone(hub._http_transport._executor)

            asyncio.run(_run())
        finally:
            srv.shutdown()
            srv.server_close()

    def test_mcp_hub_search_auto_inline_and_explicit_modes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_srch_auto_") as td:
            hub = mcp_hub.McpHub(home_dir=Path(td))
            hub.upsert_server("cat", command=sys.executable, args=["-V"], enabled=True, mode="catalog")
            tools = []
            for i in range(10):
                tools.append(
                    {
                        "name": f"tool_{i}",
                        "description": f"Sample catalog tool #{i} for testing auto schema",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "arg": {"type": "string", "description": "D" * 260},
                            },
                            "required": ["arg"],
                            "$schema": "https://json-schema.org/draft/2020-12/schema",
                        },
                        "annotations": {"readOnlyHint": True},
                    }
                )
            with hub._config_lock:
                hub._servers["cat"]["cached_tools"] = tools
                hub._rebuild_exposed_index_locked()

            # 1. Omitted include_schema with >6 matches (10) -> omits inputSchema
            res_many = hub.search_tools(query="catalog")
            self.assertEqual(res_many["total_matches"], 10)
            self.assertFalse(res_many["include_schema"])
            self.assertTrue(all("inputSchema" not in t for t in res_many["tools"]))

            # 2. Omitted include_schema with <=6 matches (1) -> auto-inlines compact inputSchema
            res_few = hub.search_tools(query="tool_3")
            self.assertEqual(res_few["total_matches"], 1)
            self.assertTrue(res_few["include_schema"])
            self.assertIn("inputSchema", res_few["tools"][0])
            inlined = res_few["tools"][0]["inputSchema"]
            self.assertNotIn("$schema", inlined)
            self.assertLessEqual(len(inlined["properties"]["arg"]["description"]), 160)
            self.assertEqual(inlined["required"], ["arg"])

            # 3. Exactly 6 matches -> still auto-inlines
            with hub._config_lock:
                hub._servers["cat"]["cached_tools"] = tools[:6]
                hub._rebuild_exposed_index_locked()
            res_six = hub.search_tools(query="catalog")
            self.assertEqual(res_six["total_matches"], 6)
            self.assertTrue(res_six["include_schema"])
            self.assertTrue(all("inputSchema" in t for t in res_six["tools"]))

            # 4. Explicit include_schema=False honored even when <=6 matches
            res_false = hub.search_tools(query="tool_1", include_schema=False)
            self.assertEqual(res_false["total_matches"], 1)
            self.assertFalse(res_false["include_schema"])
            self.assertNotIn("inputSchema", res_false["tools"][0])

            # 5. Explicit include_schema=True honored even when >6 matches
            with hub._config_lock:
                hub._servers["cat"]["cached_tools"] = tools
                hub._rebuild_exposed_index_locked()
            res_true = hub.search_tools(query="catalog", include_schema=True)
            self.assertEqual(res_true["total_matches"], 10)
            self.assertTrue(res_true["include_schema"])
            self.assertTrue(all("inputSchema" in t for t in res_true["tools"]))

            # 6. Exact server+tool lookup auto-inlines even if query matches >6 descriptions
            with hub._config_lock:
                hub._servers["cat"]["cached_tools"] = [
                    {
                        "name": "click",
                        "description": "Click an element",
                        "inputSchema": {"type": "object", "properties": {"sel": {"type": "string"}}, "required": ["sel"]},
                        "annotations": {"readOnlyHint": False},
                    },
                    *[
                        {
                            "name": f"helper_{i}",
                            "description": f"Helper related to click #{i}",
                            "inputSchema": {"type": "object", "properties": {}},
                            "annotations": {"readOnlyHint": True},
                        }
                        for i in range(8)
                    ],
                ]
                hub._rebuild_exposed_index_locked()
            res_exact = hub.search_tools(query="click", server="cat")
            self.assertEqual(res_exact["total_matches"], 9)
            self.assertTrue(res_exact["include_schema"])
            self.assertEqual(res_exact["tools"][0]["name"], "click")
            self.assertIn("inputSchema", res_exact["tools"][0])

            # 7. JSON schema for include_schema stays scalar "boolean" (Gemini-Web safe)
            exposed = hub.list_exposed_tools(read_only=False)
            search_def = next(t for t in exposed if t["name"] == "mcp_hub_search")
            inc_prop = search_def["inputSchema"]["properties"]["include_schema"]
            self.assertEqual(inc_prop["type"], "boolean")
            self.assertNotIn("anyOf", inc_prop)
            self.assertNotIn("oneOf", inc_prop)

    def test_mcp_hub_call_ro_schema_budget_gating_and_structured_content_invariant(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_call_ro_") as td:
                root = Path(td).resolve()
                script = root / "mock_srv.py"
                _write_warm_mock_server(script)
                hub = mcp_hub.McpHub(home_dir=root / "home", kill_tree_fn=_kill_tree_simple)
                try:
                    # 0 catalog servers -> 0 meta-tools and is_bridged_tool_readonly False
                    self.assertFalse(hub.is_bridged_tool_readonly("mcp_hub_call_ro"))
                    self.assertEqual(hub.list_exposed_tools(), [])

                    await hub.upsert_server_async(
                        "cat",
                        command=sys.executable,
                        args=["-u", str(script)],
                        enabled=True,
                        mode="catalog",
                        read_only=False,
                    )
                    pr = await hub.probe_server("cat")
                    self.assertTrue(pr["ok"], pr)

                    # Combined 3 meta-tools schema budget <= 1,650 chars
                    for ro_flag in (False, True):
                        exposed = hub.list_exposed_tools(read_only=ro_flag)
                        names = [t["name"] for t in exposed]
                        self.assertEqual(names, ["mcp_hub_search", "mcp_hub_call_ro", "mcp_hub_call"])
                        total_chars = len(json.dumps(exposed, separators=(",", ":"), ensure_ascii=False))
                        self.assertLessEqual(total_chars, 1650, f"ro={ro_flag} chars={total_chars}")

                    call_ro_def = next(t for t in hub.list_exposed_tools(read_only=False) if t["name"] == "mcp_hub_call_ro")
                    ann = call_ro_def["annotations"]
                    self.assertIs(ann["readOnlyHint"], True)
                    self.assertIs(ann["destructiveHint"], False)
                    self.assertIs(ann["openWorldHint"], True)
                    self.assertTrue(hub.is_bridged_tool_readonly("mcp_hub_call_ro"))

                    # mcp_hub_search respects include_structured_content=False
                    handled_s0, res_s0 = await hub.handle_meta_or_bridged_call(
                        "mcp_hub_search",
                        {"query": "ping_ro"},
                        include_structured_content=False,
                    )
                    self.assertTrue(handled_s0)
                    assert res_s0 is not None
                    self.assertNotIn("structuredContent", res_s0)
                    parsed_s0 = json.loads(res_s0["content"][0]["text"])
                    self.assertTrue(parsed_s0["include_schema"])
                    self.assertIn("inputSchema", parsed_s0["tools"][0])

                    handled_s1, res_s1 = await hub.handle_meta_or_bridged_call(
                        "mcp_hub_search",
                        {"query": "ping_ro"},
                        include_structured_content=True,
                    )
                    self.assertTrue(handled_s1)
                    assert res_s1 is not None
                    self.assertIn("structuredContent", res_s1)

                    # mcp_hub_call_ro rejects write_op with 403 BEFORE spawning child!
                    rt_cat = hub._get_runtime("cat")
                    self.assertFalse(rt_cat.is_running())
                    handled_w, res_w = await hub.handle_meta_or_bridged_call(
                        "mcp_hub_call_ro",
                        {"server": "cat", "tool": "write_op", "arguments": {"val": "x"}},
                        read_only=False,
                    )
                    self.assertTrue(handled_w)
                    assert res_w is not None
                    self.assertTrue(res_w.get("isError"))
                    self.assertIn('"status":403', res_w["content"][0]["text"])
                    self.assertFalse(rt_cat.is_running(), "Blocked write must never spawn cold child")

                    # mcp_hub_call_ro allows confirmed read-only tool and NEVER strips upstream structuredContent!
                    handled_r, res_r = await hub.handle_meta_or_bridged_call(
                        "mcp_hub_call_ro",
                        {"server": "cat", "tool": "with_sc", "arguments": {}},
                        read_only=False,
                        include_structured_content=False,
                    )
                    self.assertTrue(handled_r)
                    assert res_r is not None
                    self.assertFalse(res_r.get("isError", False), res_r)
                    self.assertEqual(res_r.get("structuredContent"), {"upstream_key": 42})
                finally:
                    await hub.close_all()

        asyncio.run(_run())

    def test_ui_summary_stable_no_float_drift_and_optimize_thresholds(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_ui_stable_") as td:
                root = Path(td).resolve()
                script = root / "mock_srv.py"
                _write_warm_mock_server(script)
                hub = mcp_hub.McpHub(home_dir=root / "home", kill_tree_fn=_kill_tree_simple)
                try:
                    await hub.upsert_server_async(
                        "alpha",
                        command=sys.executable,
                        args=["-u", str(script)],
                        enabled=True,
                        mode="direct",
                    )
                    pr = await hub.probe_server("alpha")
                    self.assertTrue(pr["ok"], pr)

                    s1 = hub.get_ui_summary()
                    await asyncio.sleep(0.06)
                    s2 = hub.get_ui_summary()
                    self.assertEqual(s1, s2, "get_ui_summary() must be stable across 60ms with no floating age drift")
                    srv0 = s1["servers"][0]
                    self.assertNotIn("cached_tools_age_sec", srv0)
                    self.assertIsNotNone(srv0["cached_tools_updated_at"])

                    # Verify optimize_smart thresholds: 12 per server, 20 total, <=8192 schema chars
                    def _mk_tools(n: int, desc_len: int = 20) -> list[dict[str, object]]:
                        return [
                            {
                                "name": f"t_{i}",
                                "description": "x" * desc_len,
                                "inputSchema": {"type": "object", "properties": {}},
                                "annotations": {"readOnlyHint": True},
                            }
                            for i in range(n)
                        ]

                    await hub.upsert_server_async("med10", command=sys.executable, args=["-V"], mode="direct")
                    await hub.upsert_server_async("big13", command=sys.executable, args=["-V"], mode="direct")
                    await hub.upsert_server_async("fat_schema", command=sys.executable, args=["-V"], mode="direct")
                    with hub._config_lock:
                        hub._servers["alpha"]["cached_tools"] = _mk_tools(5)
                        hub._servers["med10"]["cached_tools"] = _mk_tools(10)
                        hub._servers["big13"]["cached_tools"] = _mk_tools(13)
                        hub._servers["fat_schema"]["cached_tools"] = _mk_tools(6, desc_len=1600)
                        hub._rebuild_exposed_index_locked()

                    opt = await hub.optimize_modes_async(strategy="smart")
                    self.assertEqual(opt["threshold"], 12)
                    self.assertEqual(opt["max_direct_total"], 20)
                    modes = {s["name"]: s["mode"] for s in opt["summary"]["servers"]}
                    self.assertEqual(modes["alpha"], "direct")
                    self.assertEqual(modes["med10"], "direct")
                    self.assertEqual(modes["big13"], "catalog")
                    self.assertEqual(modes["fat_schema"], "catalog")
                finally:
                    await hub.close_all()

        asyncio.run(_run())

    def test_demand_lru_warm_pool_workspace_invalidation_and_windows_job_object(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_warmpool_") as td:
                root = Path(td).resolve()
                ws_a = root / "ws_a"
                ws_b = root / "ws_b"
                ws_a.mkdir()
                ws_b.mkdir()
                active_ws = [ws_a]

                script = root / "mock_warm.py"
                _write_warm_mock_server(script)

                hub = mcp_hub.McpHub(
                    home_dir=root / "home",
                    workspace_root=lambda: active_ws[0],
                    kill_tree_fn=_kill_tree_simple,
                    max_warm_stdio=2,
                )
                hub.bind_loop(asyncio.get_running_loop())
                try:
                    for name, ka in (("s1", False), ("s2", False), ("s3", False), ("pinned", True)):
                        await hub.upsert_server_async(
                            name,
                            command=sys.executable,
                            args=["-u", str(script)],
                            enabled=True,
                            mode="direct",
                            keep_alive=ka,
                        )

                    # 1. probe_server MUST still stop freshly spawned non-keep_alive children
                    pr1 = await hub.probe_server("s1")
                    self.assertTrue(pr1["ok"], pr1)
                    self.assertFalse(hub._get_runtime("s1").is_running())

                    # Browser preset idle timeout vs lightweight server timeout
                    self.assertEqual(
                        hub._effective_idle_timeout_sec("chrome-devtools", {"transport": "stdio", "command": "npx", "args": []}),
                        180.0,
                    )
                    self.assertEqual(
                        hub._effective_idle_timeout_sec("playwright", {"transport": "stdio", "command": "npx", "args": []}),
                        180.0,
                    )
                    self.assertEqual(
                        hub._effective_idle_timeout_sec("s1", {"transport": "stdio", "command": "python", "args": []}),
                        600.0,
                    )

                    # 2. Real call_tool keeps s1 & s2 warm (same PID reused on 2nd call)
                    r_s1_a = await hub.call_tool("ping_ro", {}, server_name="s1")
                    self.assertFalse(r_s1_a.get("isError"), r_s1_a)
                    d_s1_a = json.loads(r_s1_a["content"][0]["text"])
                    self.assertEqual(Path(d_s1_a["cwd"]).resolve(), ws_a)

                    r_s2 = await hub.call_tool("ping_ro", {}, server_name="s2")
                    self.assertFalse(r_s2.get("isError"), r_s2)
                    self.assertTrue(hub._get_runtime("s1").is_running())
                    self.assertTrue(hub._get_runtime("s2").is_running())

                    # Touch s1 again -> reuses exact same PID and makes s2 the oldest warm runtime!
                    r_s1_b = await hub.call_tool("ping_ro", {}, server_name="s1")
                    d_s1_b = json.loads(r_s1_b["content"][0]["text"])
                    self.assertEqual(d_s1_b["pid"], d_s1_a["pid"])

                    # Pinned keep_alive server starts and does NOT count against max_warm=2
                    r_pin = await hub.call_tool("ping_ro", {}, server_name="pinned")
                    self.assertFalse(r_pin.get("isError"), r_pin)
                    self.assertTrue(hub._get_runtime("pinned").is_running())
                    self.assertTrue(hub._get_runtime("s1").is_running())
                    self.assertTrue(hub._get_runtime("s2").is_running())

                    # 3. Calling 3rd non-keep_alive server s3 evicts oldest idle (s2), keeping s1, s3, and pinned!
                    r_s3 = await hub.call_tool("ping_ro", {}, server_name="s3")
                    self.assertFalse(r_s3.get("isError"), r_s3)
                    self.assertFalse(hub._get_runtime("s2").is_running(), "Oldest idle s2 must be LRU-evicted")
                    self.assertTrue(hub._get_runtime("s1").is_running())
                    self.assertTrue(hub._get_runtime("s3").is_running())
                    self.assertTrue(hub._get_runtime("pinned").is_running())

                    # 4. Changing workspace_root updates launch_fp and transparently restarts child in ws_b!
                    fp_a = hub._stdio_transport.compute_launch_fingerprint(hub._get_server_cfg_snapshot("s1") or {})
                    active_ws[0] = ws_b
                    fp_b = hub._stdio_transport.compute_launch_fingerprint(hub._get_server_cfg_snapshot("s1") or {})
                    self.assertNotEqual(fp_a, fp_b)

                    r_s1_wsb = await hub.call_tool("ping_ro", {}, server_name="s1")
                    self.assertFalse(r_s1_wsb.get("isError"), r_s1_wsb)
                    d_s1_wsb = json.loads(r_s1_wsb["content"][0]["text"])
                    self.assertNotEqual(d_s1_wsb["pid"], d_s1_a["pid"])
                    self.assertEqual(Path(d_s1_wsb["cwd"]).resolve(), ws_b)

                    # 5. invalidate_workspace_runtimes stops idle warm / drifted stdio runtimes
                    stopped = await hub.invalidate_workspace_runtimes()
                    self.assertIn("s1", stopped)
                    self.assertIn("s3", stopped)
                    self.assertIn("pinned", stopped)  # drifted from ws_a -> ws_b
                    self.assertFalse(hub._get_runtime("s1").is_running())
                    self.assertFalse(hub._get_runtime("s3").is_running())
                    self.assertFalse(hub._get_runtime("pinned").is_running())

                    # 6. Cross-thread schedule_invalidate_workspace_runtimes stops warm stdio server cleanly
                    await hub.call_tool("ping_ro", {}, server_name="s1")
                    self.assertTrue(hub._get_runtime("s1").is_running())
                    scheduled = await asyncio.to_thread(hub.schedule_invalidate_workspace_runtimes)
                    self.assertTrue(scheduled)
                    for _ in range(40):
                        if not hub._get_runtime("s1").is_running():
                            break
                        await asyncio.sleep(0.05)
                    self.assertFalse(hub._get_runtime("s1").is_running())

                    # 7. Windows Job Object sanity check (on Windows)
                    if os.name == "nt":
                        self.assertIsNotNone(hub._stdio_transport._win_job)
                        await hub.call_tool("ping_ro", {}, server_name="s1")
                        self.assertIsNotNone(hub._stdio_transport._win_job._handle)
                        # Verify fail-open behavior on invalid pid
                        self.assertFalse(hub._stdio_transport._win_job.assign_pid(999999999))
                finally:
                    await hub.close_all()
                if os.name == "nt" and hub._stdio_transport._win_job is not None:
                    self.assertIsNone(hub._stdio_transport._win_job._handle)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
