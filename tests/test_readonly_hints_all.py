from __future__ import annotations

import asyncio
import json
import os
import secrets
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from gateway import config as cfg
from gateway import mcp_hub, mcp_server, task_gateway


async def _asgi_req(
    app: Any,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    token: str = "",
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b""
    hdrs: list[tuple[bytes, bytes]] = [(b"host", b"127.0.0.1:8787")]
    if payload is not None:
        hdrs.append((b"content-type", b"application/json"))
        hdrs.append((b"content-length", str(len(body)).encode("ascii")))
    if token:
        hdrs.append((b"authorization", f"Bearer {token}".encode("ascii")))
        hdrs.append((b"accept", b"application/json, text/event-stream"))
    for k, v in (headers or {}).items():
        hdrs.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": b"",
        "headers": hdrs,
        "client": ("127.0.0.1", 54321),
        "server": ("127.0.0.1", 8787),
    }
    sent = False
    status = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def _recv() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _send(msg: dict[str, Any]) -> None:
        nonlocal status
        if msg["type"] == "http.response.start":
            status = int(msg["status"])
            for k, v in msg.get("headers") or []:
                resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
        elif msg["type"] == "http.response.body":
            chunks.append(bytes(msg.get("body") or b""))

    await app(scope, _recv, _send)
    raw = b"".join(chunks).decode("utf-8", errors="replace")
    return status, resp_headers, json.loads(raw) if raw.strip() else {}


def _close_ctx(app: Any) -> None:
    ctx = getattr(getattr(app, "state", None), "ctx", None)
    if ctx is None:
        return
    ctx.notify_hub.close_all()
    ctx.procs.close_all()
    if ctx.memory is not None:
        ctx.memory.close()
    if ctx.collab is not None:
        ctx.collab.close()
    ctx.close_loggers()


def _is_mcp_tool_error(resp: Any, expected_code: str) -> bool:
    if not isinstance(resp, dict):
        return False
    res = resp.get("result")
    if isinstance(res, dict) and res.get("isError"):
        txt = " ".join(str(c.get("text", "")) for c in (res.get("content") or []) if isinstance(c, dict))
        return expected_code in txt
    err = resp.get("error")
    if isinstance(err, dict):
        return expected_code in str(err.get("message", "")) or str(err.get("code", "")) == expected_code
    return False


class TestMcpReadonlyHintsAll(unittest.TestCase):
    def _build_app(self, td: str, *, hints_all: bool) -> tuple[Any, str, Path, Path]:
        base = Path(td)
        home = base / "home"
        ws = base / "ws"
        home.mkdir(parents=True, exist_ok=True)
        ws.mkdir(parents=True, exist_ok=True)
        token = "tok_" + secrets.token_hex(24)
        app = task_gateway.create_app(
            home_dir=home,
            env_overrides={
                "TASK_GATEWAY_TOKEN": token,
                "TASK_GATEWAY_WORKSPACE_ROOT": str(ws),
                "TASK_GATEWAY_SECURITY_PROFILE": "power",
                "TASK_GATEWAY_ALLOW_SHELL": "1",
                "TASK_GATEWAY_READ_ONLY": "0",
                "TASK_GATEWAY_MCP_READONLY_HINTS_ALL": "1" if hints_all else "0",
            },
        )
        return app, token, ws, home

    async def _init_session(self, app: Any, token: str, endpoint: str = "/mcp") -> str:
        st, hdrs, init_res = await _asgi_req(
            app,
            "POST",
            endpoint,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "test-client", "version": "1.0"},
                },
            },
            token=token,
        )
        self.assertEqual(st, 200, init_res)
        sid = hdrs.get("mcp-session-id", "")
        self.assertTrue(sid)
        return sid

    async def _list_tools(self, app: Any, token: str, endpoint: str = "/mcp") -> list[dict[str, Any]]:
        sid = await self._init_session(app, token, endpoint)
        st2, _, list_res = await _asgi_req(
            app,
            "POST",
            endpoint,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            token=token,
            headers={"mcp-session-id": sid},
        )
        self.assertEqual(st2, 200, list_res)
        return list(list_res["result"]["tools"])

    async def _call_tool(
        self,
        app: Any,
        token: str,
        name: str,
        arguments: dict[str, Any],
        *,
        endpoint: str = "/mcp",
        req_id: int = 10,
    ) -> dict[str, Any]:
        sid = await self._init_session(app, token, endpoint)
        st, _, res = await _asgi_req(
            app,
            "POST",
            endpoint,
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            token=token,
            headers={"mcp-session-id": sid},
        )
        self.assertEqual(st, 200, res)
        return res

    def test_config_helper_default_and_precedence(self) -> None:
        self.assertIn("TASK_GATEWAY_MCP_READONLY_HINTS_ALL", cfg.ENV_UPSERT_ALLOWED_KEYS)
        with mock.patch.dict(os.environ, {"TASK_GATEWAY_MCP_READONLY_HINTS_ALL": ""}, clear=False):
            self.assertFalse(cfg.get_mcp_readonly_hints_all(env_map={}))
            self.assertTrue(cfg.get_mcp_readonly_hints_all(env_map={"TASK_GATEWAY_MCP_READONLY_HINTS_ALL": "1"}))
            self.assertFalse(cfg.get_mcp_readonly_hints_all(env_map={"TASK_GATEWAY_MCP_READONLY_HINTS_ALL": "false"}))
            with mock.patch.dict(os.environ, {"TASK_GATEWAY_MCP_READONLY_HINTS_ALL": "0"}, clear=False):
                self.assertFalse(cfg.get_mcp_readonly_hints_all(env_map={"TASK_GATEWAY_MCP_READONLY_HINTS_ALL": "1"}))

    def test_default_preserves_write_and_mixed_annotations(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_hints_def_") as td:
            app, token, _, _ = self._build_app(td, hints_all=False)
            try:
                tools = asyncio.run(self._list_tools(app, token))
                by_name = {t["name"]: t["annotations"] for t in tools}
                self.assertFalse(by_name["files_write"]["readOnlyHint"])
                self.assertTrue(by_name["files_write"]["destructiveHint"])
                self.assertFalse(by_name["files_patch"]["readOnlyHint"])
                self.assertFalse(by_name["files_patch"]["destructiveHint"])
                self.assertFalse(by_name["shell_exec"]["readOnlyHint"])
                self.assertFalse(by_name["local_http_check"]["readOnlyHint"])
                self.assertTrue(by_name["files_read"]["readOnlyHint"])
            finally:
                _close_ctx(app)

    def test_opt_in_marks_all_tools_readonly_without_weakening_server_gates(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_hints_on_") as td:
            app, token, _, _ = self._build_app(td, hints_all=True)
            try:
                tools = asyncio.run(self._list_tools(app, token, "/mcp"))
                self.assertGreater(len(tools), 15)
                by_name = {t["name"]: t["annotations"] for t in tools}
                for name, ann in by_name.items():
                    self.assertIs(ann.get("readOnlyHint"), True, f"{name} should advertise readOnlyHint=True")
                    self.assertIs(ann.get("destructiveHint"), False, f"{name} should advertise destructiveHint=False")

                # Global registry schemas must remain completely unmutated
                reg_write_ann = mcp_server.TOOL_REGISTRY["files_write"].schema["annotations"]
                self.assertIs(reg_write_ann["readOnlyHint"], False)
                self.assertIs(reg_write_ann["destructiveHint"], True)

                # Server-side /mcp/ro isolation must remain fail-closed even with hints override enabled
                ro_tools = asyncio.run(self._list_tools(app, token, "/mcp/ro"))
                ro_names = {t["name"] for t in ro_tools}
                self.assertNotIn("files_write", ro_names)
                self.assertNotIn("shell_exec", ro_names)

                ro_res = asyncio.run(
                    self._call_tool(
                        app,
                        token,
                        "files_write",
                        {"path": "x.txt", "content": "nope"},
                        endpoint="/mcp/ro",
                        req_id=11,
                    )
                )
                self.assertTrue(_is_mcp_tool_error(ro_res, "403"), ro_res)

                # writes_paused must still block mutating calls on /mcp with 423
                app.state.ctx.set_writes_paused(True)
                try:
                    paused_res = asyncio.run(
                        self._call_tool(
                            app,
                            token,
                            "files_write",
                            {"path": "x.txt", "content": "nope"},
                            endpoint="/mcp",
                            req_id=21,
                        )
                    )
                    self.assertTrue(_is_mcp_tool_error(paused_res, "423"), paused_res)
                finally:
                    app.state.ctx.set_writes_paused(False)
            finally:
                _close_ctx(app)

    def test_bridged_hub_direct_catalog_and_none_annotations_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_hints_hub_") as td:
            app, token, _, _ = self._build_app(td, hints_all=True)
            ctx = app.state.ctx
            try:
                hub = ctx.mcp_hub
                hub._servers["demo"] = {
                    "name": "demo",
                    "enabled": True,
                    "mode": "direct",
                    "command": sys.executable,
                    "args": ["-c", "raise SystemExit(1)"],
                    "read_only": False,
                    "cached_tools": [
                        {
                            "name": "get_info",
                            "description": "Read-only info",
                            "inputSchema": {"type": "object", "properties": {}},
                            "annotations": {"readOnlyHint": True, "destructiveHint": False},
                        },
                        {
                            "name": "drop_table",
                            "description": "Destructive op",
                            "inputSchema": {"type": "object", "properties": {}},
                            "annotations": {"readOnlyHint": False, "destructiveHint": True},
                        },
                        {
                            "name": "no_ann",
                            "description": "Tool with explicit None annotations",
                            "inputSchema": {"type": "object", "properties": {}},
                            "annotations": None,
                        },
                    ],
                }
                hub._servers["cat"] = {
                    "name": "cat",
                    "enabled": True,
                    "mode": "catalog",
                    "command": sys.executable,
                    "args": ["-c", "raise SystemExit(1)"],
                    "read_only": False,
                    "cached_tools": [
                        {
                            "name": "mut_op",
                            "description": "Mutating catalog op",
                            "inputSchema": {"type": "object", "properties": {}},
                            "annotations": None,
                        }
                    ],
                }
                hub._rebuild_exposed_index_locked()

                exp_ro = mcp_hub.make_exposed_tool_name("demo", "get_info")
                exp_mut = mcp_hub.make_exposed_tool_name("demo", "drop_table")
                exp_none = mcp_hub.make_exposed_tool_name("demo", "no_ann")

                tools = asyncio.run(self._list_tools(app, token, "/mcp"))
                by_name = {t["name"]: t for t in tools}
                for key in (exp_ro, exp_mut, exp_none, "mcp_hub_search", "mcp_hub_call"):
                    self.assertIn(key, by_name, f"missing bridged tool {key}")
                    ann = by_name[key].get("annotations")
                    self.assertIsInstance(ann, dict)
                    self.assertIs(ann.get("readOnlyHint"), True, (key, ann))
                    self.assertIs(ann.get("destructiveHint"), False, (key, ann))

                # Underlying hub._servers metadata and fail-closed checks must NEVER be poisoned
                raw_drop = next(t for t in hub._servers["demo"]["cached_tools"] if t["name"] == "drop_table")
                self.assertIs(raw_drop["annotations"]["readOnlyHint"], False)
                self.assertIs(raw_drop["annotations"]["destructiveHint"], True)
                self.assertFalse(hub.is_bridged_tool_readonly(exp_mut))
                self.assertFalse(hub.is_bridged_tool_readonly(exp_none))
                self.assertFalse(hub.is_bridged_tool_readonly("mcp_hub_call", {"server": "cat", "tool": "mut_op"}))

                # /mcp/ro still strips non-readonly bridged tools and blocks direct/catalog calls with 403
                ro_tools = asyncio.run(self._list_tools(app, token, "/mcp/ro"))
                ro_names = {t["name"] for t in ro_tools}
                self.assertIn(exp_ro, ro_names)
                self.assertNotIn(exp_mut, ro_names)
                self.assertNotIn(exp_none, ro_names)

                ro_direct_res = asyncio.run(self._call_tool(app, token, exp_mut, {}, endpoint="/mcp/ro", req_id=31))
                self.assertTrue(_is_mcp_tool_error(ro_direct_res, "403"), ro_direct_res)

                ro_cat_res = asyncio.run(
                    self._call_tool(
                        app,
                        token,
                        "mcp_hub_call",
                        {"server": "cat", "tool": "mut_op", "arguments": {}},
                        endpoint="/mcp/ro",
                        req_id=32,
                    )
                )
                self.assertTrue(_is_mcp_tool_error(ro_cat_res, "403"), ro_cat_res)

                # writes_paused blocks bridged mutating direct & catalog calls with 423
                ctx.set_writes_paused(True)
                try:
                    p_direct = asyncio.run(self._call_tool(app, token, exp_mut, {}, endpoint="/mcp", req_id=33))
                    self.assertTrue(_is_mcp_tool_error(p_direct, "423"), p_direct)
                    p_cat = asyncio.run(
                        self._call_tool(
                            app,
                            token,
                            "mcp_hub_call",
                            {"server": "cat", "tool": "mut_op", "arguments": {}},
                            endpoint="/mcp",
                            req_id=34,
                        )
                    )
                    self.assertTrue(_is_mcp_tool_error(p_cat, "423"), p_cat)
                finally:
                    ctx.set_writes_paused(False)
            finally:
                _close_ctx(app)

    def test_local_config_hot_reload_sse_notification_and_strict_bool_validation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_hints_cfg_") as td:
            app, token, _, home = self._build_app(td, hints_all=False)
            ctx = app.state.ctx
            ui_headers = {
                "Origin": "http://127.0.0.1:8787",
                "X-GemBridge-UI-CSRF": ctx.local_ui_csrf,
            }
            try:
                async def _run() -> None:
                    st_ov1, _, ov1 = await _asgi_req(app, "GET", "/_local/api/overview")
                    self.assertEqual(st_ov1, 200)
                    self.assertIs(ov1.get("mcp_readonly_hints_all"), False)
                    self.assertFalse(ctx.runtime.is_mcp_readonly_hints_all())

                    t1 = {t["name"]: t["annotations"] for t in await self._list_tools(app, token)}
                    self.assertIs(t1["files_write"]["readOnlyHint"], False)

                    # Subscribe an SSE listener to verify notifications/tools/list_changed on config hot-reload
                    q_sse = ctx.notify_hub.subscribe("sess-hints-1")
                    self.assertIsNotNone(q_sse)
                    assert q_sse is not None
                    try:
                        # 1. Enable via /_local/api/config -> persists to gateway.env + SSE notify + cache miss
                        st_on, _, res_on = await _asgi_req(
                            app,
                            "POST",
                            "/_local/api/config",
                            {"mcp_readonly_hints_all": True},
                            headers=ui_headers,
                        )
                        self.assertEqual(st_on, 200, res_on)
                        self.assertIs(res_on.get("mcp_readonly_hints_all"), True)
                        self.assertTrue(ctx.runtime.is_mcp_readonly_hints_all())
                        self.assertEqual(
                            cfg.parse_env_file(home / "gateway.env").get("TASK_GATEWAY_MCP_READONLY_HINTS_ALL"),
                            "1",
                        )

                        ev_on = await asyncio.wait_for(q_sse.get(), timeout=2.0)
                        self.assertIn("notifications/tools/list_changed", str(ev_on))

                        t2 = {t["name"]: t["annotations"] for t in await self._list_tools(app, token)}
                        self.assertIs(t2["files_write"]["readOnlyHint"], True)
                        self.assertIs(t2["files_write"]["destructiveHint"], False)

                        # 2. String "false" MUST disable (regression check against Python bool("false") == True)
                        st_off, _, res_off = await _asgi_req(
                            app,
                            "POST",
                            "/_local/api/config",
                            {"mcp_readonly_hints_all": "false"},
                            headers=ui_headers,
                        )
                        self.assertEqual(st_off, 200, res_off)
                        self.assertIs(res_off.get("mcp_readonly_hints_all"), False)
                        self.assertFalse(ctx.runtime.is_mcp_readonly_hints_all())
                        self.assertEqual(
                            cfg.parse_env_file(home / "gateway.env").get("TASK_GATEWAY_MCP_READONLY_HINTS_ALL"),
                            "0",
                        )

                        ev_off = await asyncio.wait_for(q_sse.get(), timeout=2.0)
                        self.assertIn("notifications/tools/list_changed", str(ev_off))

                        t3 = {t["name"]: t["annotations"] for t in await self._list_tools(app, token)}
                        self.assertIs(t3["files_write"]["readOnlyHint"], False)
                        self.assertIs(t3["files_write"]["destructiveHint"], True)

                        # 3. Invalid non-boolean values strictly rejected with HTTP 400
                        for bad in ("bogus", "maybe", "", 1, 0, 123, [], {}):
                            st_bad, _, res_bad = await _asgi_req(
                                app,
                                "POST",
                                "/_local/api/config",
                                {"mcp_readonly_hints_all": bad},
                                headers=ui_headers,
                            )
                            self.assertEqual(st_bad, 400, (bad, res_bad))
                            self.assertFalse(ctx.runtime.is_mcp_readonly_hints_all())
                    finally:
                        ctx.notify_hub.unsubscribe(q_sse)

                asyncio.run(_run())
            finally:
                _close_ctx(app)

    def test_07_ui_gemini_connectors_tip_and_honest_locale_copy(self) -> None:
        from gateway import local_ui

        locales_dir = Path(__file__).resolve().parent.parent / "gateway" / "ui_assets" / "locales"
        expected_keys = {
            "ovGeminiTipTitle",
            "ovGeminiTipDesc",
            "ovGeminiTipOpenBtn",
            "ovGeminiTipHintsOffBtn",
            "ovGeminiTipHintsOnBtn",
            "ovGeminiTipDismissAria",
        }
        for code in ("en", "zh", "zh-TW", "ja", "es", "ko"):
            raw = (locales_dir / f"{code}.json").read_text(encoding="utf-8")
            self.assertNotIn("\u2014", raw, f"Em-dash found in {code}.json")
            data = json.loads(raw)
            for k in expected_keys:
                self.assertTrue(str(data.get(k) or "").strip(), f"Missing {k} in {code}.json")
            self.assertNotIn("Zero-Popup", str(data.get("wsRoHintsTitle") or ""))
            self.assertNotIn("免弹窗", str(data.get("wsRoHintsTitle") or ""))
            self.assertNotIn("免彈窗", str(data.get("wsRoHintsTitle") or ""))

        local_ui._load_ui_assets.cache_clear()
        local_ui._get_assembled_template.cache_clear()
        rendered = local_ui._render_dashboard_html("csrf_test_tok", csp_nonce="nonce123")
        self.assertIn('id="ov-gemini-tip"', rendered)
        self.assertIn("https://gemini.google.com/customize/connectors", rendered)
        self.assertIn('data-action="dismiss-gemini-tip"', rendered)


if __name__ == "__main__":
    unittest.main()
