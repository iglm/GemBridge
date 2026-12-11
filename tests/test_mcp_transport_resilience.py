"""Tests for MCP transport resilience: 499 disconnect handling, SSE principal cap, fast executor, and stale_after_sec validation."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
import unittest
from unittest import mock

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse

from gateway import mcp_server, task_gateway
from gateway.routes import exec_jobs


async def _asgi_post_raw(
    app: Starlette,
    path: str,
    raw_body: bytes,
    *,
    headers: dict[str, str] | None = None,
    receive_override=None,
) -> tuple[int, dict[str, str], bytes]:
    raw_headers: list[tuple[bytes, bytes]] = [
        (b"host", b"127.0.0.1:8787"),
        (b"content-type", b"application/json"),
        (b"content-length", str(len(raw_body)).encode("ascii")),
    ]
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 54321),
        "server": ("127.0.0.1", 8787),
    }
    sent = False
    resp_done = asyncio.Event()

    async def default_receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": raw_body, "more_body": False}
        await resp_done.wait()
        return {"type": "http.disconnect"}

    receive = receive_override or default_receive
    status = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(msg):
        nonlocal status
        if msg["type"] == "http.response.start":
            status = int(msg["status"])
            for hk, hv in msg.get("headers", []):
                resp_headers[hk.decode("latin-1").lower()] = hv.decode("latin-1")
        elif msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))
            if not msg.get("more_body", False):
                resp_done.set()

    await app(scope, receive, send)
    return status, resp_headers, b"".join(chunks)


def _close_app(app: Starlette) -> None:
    ctx = getattr(getattr(app, "state", None), "ctx", None)
    if ctx is None:
        return
    if getattr(ctx, "memory", None) is not None:
        ctx.memory.close()
    if getattr(ctx, "collab", None) is not None:
        ctx.collab.close()
    ctx.close_loggers()


class TestMcpTransportResilience(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="gb_mcp_resil_")
        self.tmp_dir = Path(self._tmp.name)
        self.api_token = "tok_" + secrets.token_hex(24)
        self.store = mcp_server.OAuthStore(self.tmp_dir / "oauth.db", self.api_token)
        self.audit_events: list[tuple[str, str, str, int, dict]] = []

    def tearDown(self) -> None:
        try:
            self.store.close()
        except Exception:
            pass
        self._tmp.cleanup()

    def _build_app(
        self,
        *,
        handlers: dict | None = None,
        control_executor: concurrent.futures.Executor | None = None,
        get_runtime_state=None,
        get_capability_state=None,
        check_auth=None,
        mcp_hub=None,
    ) -> Starlette:
        def _default_check_auth(req: Request):
            auth = (req.headers.get("authorization") or "").strip()
            if auth == f"Bearer {self.api_token}":
                return True, None
            return False, JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)

        routes = mcp_server.build_mcp_and_oauth_routes(
            oauth_store=self.store,
            workspace_root=self.tmp_dir,
            public_url_configured="https://gw.example",
            bind_port=8787,
            trusted_proxy_hops=1,
            api_token=self.api_token,
            check_auth=check_auth or _default_check_auth,
            record_auth_failure=lambda _ip: None,
            is_ip_rate_limited=lambda _ip: False,
            client_ip=lambda req: req.client.host if req.client else "127.0.0.1",
            audit_event=lambda ip, m, p, st, meta=None: self.audit_events.append((ip, m, p, st, dict(meta or {}))),
            max_body_bytes=1024 * 1024,
            handlers=handlers or {},
            get_runtime_state=get_runtime_state,
            get_capability_state=get_capability_state,
            mcp_hub=mcp_hub,
            control_executor=control_executor,
        )
        return Starlette(routes=routes)

    def test_client_disconnect_during_body_read_returns_499(self) -> None:
        called: list[str] = []

        async def _fake_spec(_req: Request) -> JSONResponse:
            called.append("spec")
            return JSONResponse({"ok": True})

        app = self._build_app(handlers={"spec": _fake_spec})
        calls = 0

        async def _disconnect_mid_body():
            nonlocal calls
            calls += 1
            if calls == 1:
                return {"type": "http.request", "body": b'{"jsonrpc":"2.0",', "more_body": True}
            return {"type": "http.disconnect"}

        st, _, raw = asyncio.run(
            _asgi_post_raw(
                app,
                "/mcp",
                b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
                headers={"Authorization": f"Bearer {self.api_token}"},
                receive_override=_disconnect_mid_body,
            )
        )
        self.assertEqual(st, 499)
        self.assertEqual(raw, b"")
        self.assertEqual(called, [])
        audits_499 = [e for e in self.audit_events if e[3] == 499 and e[4].get("stage") == "body_read"]
        self.assertEqual(len(audits_499), 1)

    def test_pre_exec_and_mid_batch_disconnect_return_499_and_skip_remaining(self) -> None:
        executed_ids: list[int] = []

        async def _fake_spec(req: Request) -> JSONResponse:
            executed_ids.append(len(executed_ids) + 1)
            return JSONResponse({"ok": True, "call": len(executed_ids)})

        app = self._build_app(handlers={"spec": _fake_spec})

        # 1) Pre-exec disconnect: body delivered, next receive() immediately returns http.disconnect
        body_single = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "workspace_spec", "arguments": {}}}
        ).encode("utf-8")
        sent_pre = False

        async def _recv_pre_disconnect():
            nonlocal sent_pre
            if not sent_pre:
                sent_pre = True
                return {"type": "http.request", "body": body_single, "more_body": False}
            return {"type": "http.disconnect"}

        st_pre, _, _ = asyncio.run(
            _asgi_post_raw(
                app,
                "/mcp",
                body_single,
                headers={"Authorization": f"Bearer {self.api_token}"},
                receive_override=_recv_pre_disconnect,
            )
        )
        self.assertEqual(st_pre, 499)
        self.assertEqual(executed_ids, [])
        self.assertTrue(any(e[3] == 499 and e[4].get("stage") == "pre_exec" for e in self.audit_events))

        # 2) Mid-batch disconnect: item 1 runs and trips disconnect; items 2 and 3 must NOT run
        async def _run_batch() -> None:
            disc_evt = asyncio.Event()
            batch_executed: list[int] = []

            async def _batch_spec(_req: Request) -> JSONResponse:
                batch_executed.append(len(batch_executed) + 1)
                disc_evt.set()
                return JSONResponse({"ok": True})

            app_b = self._build_app(handlers={"spec": _batch_spec})
            batch_payload = [
                {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": "workspace_spec", "arguments": {}}}
                for i in (1, 2, 3)
            ]
            raw_batch = json.dumps(batch_payload).encode("utf-8")
            sent_b = False

            async def _recv_mid_batch():
                nonlocal sent_b
                if not sent_b:
                    sent_b = True
                    return {"type": "http.request", "body": raw_batch, "more_body": False}
                if disc_evt.is_set():
                    return {"type": "http.disconnect"}
                await disc_evt.wait()
                return {"type": "http.disconnect"}

            st_b, _, _ = await _asgi_post_raw(
                app_b,
                "/mcp",
                raw_batch,
                headers={"Authorization": f"Bearer {self.api_token}"},
                receive_override=_recv_mid_batch,
            )
            self.assertEqual(st_b, 499)
            self.assertEqual(batch_executed, [1])
            batch_499 = [e for e in self.audit_events if e[3] == 499 and e[4].get("stage") == "batch"]
            self.assertEqual(len(batch_499), 1)
            self.assertEqual(batch_499[0][4].get("completed"), 1)

        asyncio.run(_run_batch())

    def test_write_gate_queued_request_aborts_499_on_disconnect_without_running_or_leaking(self) -> None:
        async def _run() -> None:
            first_entered = asyncio.Event()
            release_first = asyncio.Event()
            disconnect_second = asyncio.Event()
            ran_paths: list[str] = []

            async def _fake_write(req: Request) -> JSONResponse:
                data = json.loads((await req.body()).decode("utf-8"))
                p = str(data.get("path") or "")
                ran_paths.append(p)
                if p == "first.txt":
                    first_entered.set()
                    await release_first.wait()
                return JSONResponse({"ok": True, "path": p})

            app = self._build_app(handlers={"files_write": _fake_write})
            sid = f"lagk_mcp_{secrets.token_hex(16)}"
            hdrs = {"Authorization": f"Bearer {self.api_token}", "Mcp-Session-Id": sid}

            def _make_body(req_id: int, path: str) -> bytes:
                return json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": "tools/call",
                        "params": {"name": "files_write", "arguments": {"path": path, "content": "x"}},
                    }
                ).encode("utf-8")

            body_a = _make_body(1, "first.txt")
            body_b = _make_body(2, "second_aborted.txt")
            body_c = _make_body(3, "third_after.txt")

            sent_b = False

            async def _recv_b():
                nonlocal sent_b
                if not sent_b:
                    sent_b = True
                    return {"type": "http.request", "body": body_b, "more_body": False}
                if disconnect_second.is_set():
                    return {"type": "http.disconnect"}
                await disconnect_second.wait()
                return {"type": "http.disconnect"}

            with mock.patch.dict(os.environ, {"TASK_GATEWAY_MAX_CONCURRENT_WRITES": "1", "TASK_GATEWAY_WRITE_QUEUE_TIMEOUT": "10"}):
                task_a = asyncio.create_task(_asgi_post_raw(app, "/mcp", body_a, headers=hdrs))
                await asyncio.wait_for(first_entered.wait(), timeout=2.0)

                task_b = asyncio.create_task(_asgi_post_raw(app, "/mcp", body_b, headers=hdrs, receive_override=_recv_b))
                await asyncio.sleep(0.05)
                disconnect_second.set()

                st_b, _, _ = await asyncio.wait_for(task_b, timeout=2.0)
                self.assertEqual(st_b, 499)
                self.assertNotIn("second_aborted.txt", ran_paths)

                release_first.set()
                st_a, _, _ = await asyncio.wait_for(task_a, timeout=2.0)
                self.assertEqual(st_a, 200)

                # Slot must not be leaked: a third write acquires immediately
                st_c, _, _ = await asyncio.wait_for(_asgi_post_raw(app, "/mcp", body_c, headers=hdrs), timeout=2.0)
                self.assertEqual(st_c, 200)
                self.assertEqual(ran_paths, ["first.txt", "third_after.txt"])

        asyncio.run(_run())

    def test_exec_jobs_sync_semaphore_aborts_499_on_disconnect_without_spawning_proc(self) -> None:
        ws = self.tmp_dir / "ws"
        home = self.tmp_dir / "home"
        ws.mkdir()
        home.mkdir()
        app = task_gateway.create_app(
            home_dir=home,
            env_overrides={
                "TASK_GATEWAY_TOKEN": self.api_token,
                "TASK_GATEWAY_WORKSPACE_ROOT": str(ws),
                "TASK_GATEWAY_SECURITY_PROFILE": "power",
            },
        )
        try:
            ctx = app.state.ctx

            async def _run() -> None:
                sem = ctx.get_sync_semaphore()
                # Drain all sync semaphore permits to force queuing
                held = 0
                while not sem.locked():
                    await sem.acquire()
                    held += 1
                self.assertGreaterEqual(held, 1)

                disc_evt = asyncio.Event()
                body = json.dumps({"tool": "git", "args": ["status"], "cwd": "."}).encode("utf-8")
                sent = False

                async def _recv():
                    nonlocal sent
                    if not sent:
                        sent = True
                        return {"type": "http.request", "body": body, "more_body": False}
                    if disc_evt.is_set():
                        return {"type": "http.disconnect"}
                    await disc_evt.wait()
                    return {"type": "http.disconnect"}

                try:
                    with mock.patch.object(exec_jobs, "_run_sync_proc", side_effect=AssertionError("must not spawn proc")):
                        req_task = asyncio.create_task(
                            _asgi_post_raw(
                                app,
                                "/v1/exec",
                                body,
                                headers={"Authorization": f"Bearer {self.api_token}"},
                                receive_override=_recv,
                            )
                        )
                        await asyncio.sleep(0.05)
                        disc_evt.set()
                        st, _, _ = await asyncio.wait_for(req_task, timeout=2.0)
                        self.assertEqual(st, 499)
                finally:
                    for _ in range(held):
                        sem.release()

                # Verify semaphore is healthy and un-leaked after abort
                self.assertFalse(sem.locked())

            asyncio.run(_run())
        finally:
            _close_app(app)

    def test_sse_per_principal_cap_isolates_looping_client_and_prunes_closed_loops(self) -> None:
        async def _run() -> None:
            hub = mcp_server.MCPNotificationHub(max_global=6, max_per_session=2)
            q_healthy = hub.subscribe("sid:healthy_1", family_id="fam_healthy")
            assert q_healthy is not None

            # Simulate a looping client minting fresh sid: keys under the same OAuth family_id
            loop_queues: list[asyncio.Queue[str | None]] = []
            for i in range(12):
                q = hub.subscribe(f"sid:loop_{i}", family_id="fam_looping")
                assert q is not None
                loop_queues.append(q)
            await asyncio.sleep(0)

            # Healthy client's stream must remain untouched; looping principal capped at max_per_principal=2
            self.assertEqual(hub.active_count(), 3)
            self.assertTrue(q_healthy.empty())
            for old_q in loop_queues[:-2]:
                self.assertIsNone(old_q.get_nowait())
            for live_q in loop_queues[-2:]:
                self.assertTrue(live_q.empty())

            sent = hub.notify_tools_changed()
            await asyncio.sleep(0)
            self.assertEqual(sent, 3)
            self.assertIn("notifications/tools/list_changed", str(q_healthy.get_nowait()))

            # Closed event loop entry must be pruned before eviction / active_count / notify
            dead_loop = asyncio.new_event_loop()
            dead_q: asyncio.Queue[str | None] = asyncio.Queue()
            with hub._lock:
                hub._subscribers.append((dead_loop, dead_q, "sid:dead", "fam_healthy"))
            dead_loop.close()
            self.assertEqual(hub.active_count(), 3)
            # Subscribing a second stream for fam_healthy must NOT evict q_healthy after dead loop is pruned
            q_healthy_2 = hub.subscribe("sid:healthy_2", family_id="fam_healthy")
            assert q_healthy_2 is not None
            await asyncio.sleep(0)
            self.assertTrue(q_healthy.empty())
            self.assertEqual(hub.active_count(), 4)

        asyncio.run(_run())

    def test_collab_board_resume_stale_after_sec_strict_validation_and_schema(self) -> None:
        seen_qps: list[dict[str, str]] = []

        async def _fake_collab_resume(req: Request) -> JSONResponse:
            qp = dict(req.query_params)
            seen_qps.append(qp)
            return JSONResponse({"ok": True, "received_qp": qp})

        app = self._build_app(handlers={"collab_resume": _fake_collab_resume})
        hdrs = {"Authorization": f"Bearer {self.api_token}"}

        # 1) Schema exposes stale_after_sec on collab_board
        st_tl, _, raw_tl = asyncio.run(
            _asgi_post_raw(
                app,
                "/mcp",
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode("utf-8"),
                headers=hdrs,
            )
        )
        self.assertEqual(st_tl, 200)
        tools = json.loads(raw_tl.decode("utf-8"))["result"]["tools"]
        cb_tool = next(t for t in tools if t["name"] == "collab_board")
        self.assertIn("stale_after_sec", cb_tool["inputSchema"]["properties"])

        # 2) Invalid values must return MCP isError=True and NEVER invoke collab_resume
        invalid_values: list[object] = ["60", True, False, "", -0.0, -1, float("nan"), float("inf"), float("-inf"), 7776001]
        for idx, bad_val in enumerate(invalid_values):
            payload = {
                "jsonrpc": "2.0",
                "id": 100 + idx,
                "method": "tools/call",
                "params": {
                    "name": "collab_board",
                    "arguments": {"action": "resume", "stale_after_sec": bad_val},
                },
            }
            raw_body = json.dumps(payload, allow_nan=True).encode("utf-8")
            st, _, raw = asyncio.run(_asgi_post_raw(app, "/mcp", raw_body, headers=hdrs))
            self.assertEqual(st, 200, f"bad_val={bad_val!r}")
            res = json.loads(raw.decode("utf-8"))["result"]
            self.assertTrue(res.get("isError"), f"Expected isError=True for stale_after_sec={bad_val!r}, got {res}")
        self.assertEqual(seen_qps, [])

        # 3) Valid values (0, 60, 7776000) and None/omitted must succeed and forward canonical float string
        for req_id, val, expected in ((201, 0, "0.0"), (202, 60, "60.0"), (203, 7776000, "7776000.0")):
            payload = {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": "collab_board", "arguments": {"action": "resume", "stale_after_sec": val}},
            }
            st, _, raw = asyncio.run(_asgi_post_raw(app, "/mcp", json.dumps(payload).encode("utf-8"), headers=hdrs))
            self.assertEqual(st, 200)
            res = json.loads(raw.decode("utf-8"))["result"]
            self.assertFalse(res.get("isError"), res)
            self.assertEqual(seen_qps[-1].get("stale_after_sec"), expected)

        # Omitted stale_after_sec -> not sent in query params
        payload_none = {
            "jsonrpc": "2.0",
            "id": 204,
            "method": "tools/call",
            "params": {"name": "collab_board", "arguments": {"action": "resume", "stale_after_sec": None}},
        }
        st_n, _, raw_n = asyncio.run(_asgi_post_raw(app, "/mcp", json.dumps(payload_none).encode("utf-8"), headers=hdrs))
        self.assertEqual(st_n, 200)
        self.assertFalse(json.loads(raw_n.decode("utf-8"))["result"].get("isError"))
        self.assertNotIn("stale_after_sec", seen_qps[-1])

    def test_control_executor_wiring_and_federation_context_preserved(self) -> None:
        auth_threads: list[str] = []
        state_threads: list[str] = []
        fed_calls: list[tuple[list[str], int]] = []

        def _check_auth(req: Request):
            auth_threads.append(threading.current_thread().name)
            if (req.headers.get("authorization") or "").strip() == f"Bearer {self.api_token}":
                return True, None
            return False, JSONResponse({"ok": False}, status_code=401)

        def _get_state() -> dict:
            state_threads.append(threading.current_thread().name)
            return {}

        class _FakeHub:
            @contextlib.contextmanager
            def federation_scope(self, via_ids: list[str], hop: int):
                fed_calls.append((list(via_ids), hop))
                yield

        with concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="custom-ctrl") as pool:
            app = self._build_app(
                check_auth=_check_auth,
                get_runtime_state=_get_state,
                control_executor=pool,
                mcp_hub=_FakeHub(),
            )
            st, _, _ = asyncio.run(
                _asgi_post_raw(
                    app,
                    "/mcp",
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}}).encode("utf-8"),
                    headers={
                        "Authorization": f"Bearer {self.api_token}",
                        "X-GemBridge-Via": "peer_a",
                        "X-GemBridge-Hop": "1",
                    },
                )
            )
        self.assertEqual(st, 200)
        self.assertTrue(any(t.startswith("custom-ctrl") for t in auth_threads), auth_threads)
        self.assertTrue(any(t.startswith("custom-ctrl") for t in state_threads), state_threads)
        self.assertEqual(fed_calls, [(["peer_a"], 1)])


        # Verify default shared control-plane executor (`gembridge-ctrl`) is used when control_executor=None
        default_threads: list[str] = []
        app_default = self._build_app(
            check_auth=lambda req: (
                (default_threads.append(threading.current_thread().name), (True, None))[1]
                if (req.headers.get("authorization") or "").strip() == f"Bearer {self.api_token}"
                else (False, JSONResponse({"ok": False}, status_code=401))
            ),
            get_runtime_state=lambda: (default_threads.append(threading.current_thread().name), {})[1],
            get_capability_state=lambda: {},
        )
        st_def, _, _ = asyncio.run(
            _asgi_post_raw(
                app_default,
                "/mcp",
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}}).encode("utf-8"),
                headers={"Authorization": f"Bearer {self.api_token}"},
            )
        )
        self.assertEqual(st_def, 200)
        self.assertEqual(len(default_threads), 2, default_threads)
        self.assertTrue(all(t.startswith("gembridge-ctrl") for t in default_threads), default_threads)

    def test_collab_board_resume_stale_after_sec_e2e_with_real_app(self) -> None:
        ws = self.tmp_dir / "ws_e2e"
        home = self.tmp_dir / "home_e2e"
        ws.mkdir()
        home.mkdir()
        app = task_gateway.create_app(
            home_dir=home,
            env_overrides={"TASK_GATEWAY_TOKEN": self.api_token, "TASK_GATEWAY_WORKSPACE_ROOT": str(ws)},
        )
        try:
            hdrs = {"Authorization": f"Bearer {self.api_token}"}
            for req_id, val, expected_val in ((1, 0, 0.0), (2, 60, 60.0)):
                payload = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {"name": "collab_board", "arguments": {"action": "resume", "stale_after_sec": val}},
                }
                st, _, raw = asyncio.run(_asgi_post_raw(app, "/mcp", json.dumps(payload).encode("utf-8"), headers=hdrs))
                self.assertEqual(st, 200)
                res = json.loads(raw.decode("utf-8"))["result"]
                self.assertFalse(res.get("isError"), res)
                sc = res.get("structuredContent") or {}
                self.assertEqual(sc.get("stale_after_sec"), expected_val)
                self.assertEqual(sc.get("handoff_status"), "none")
                self.assertIs(sc.get("handoff_stale"), False)
        finally:
            _close_app(app)


if __name__ == "__main__":
    unittest.main()
