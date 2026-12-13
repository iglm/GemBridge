"""Tests for `/ui` ETag/304, SSE `/_local/api/events`, Hub schema caching, workspace Hub invalidation, and 6-locale parity."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import secrets
import tempfile
import threading
import time
import unittest
from typing import Any

from starlette.applications import Starlette

from gateway import local_ui, task_gateway, ui_bridge


REPO_ROOT = Path(__file__).resolve().parent.parent
UI_ASSETS_DIR = REPO_ROOT / "gateway" / "ui_assets"
LOCALES_DIR = UI_ASSETS_DIR / "locales"
EXPECTED_LOCALES: tuple[str, ...] = ("en", "zh", "zh-TW", "ja", "ko", "es")


async def _asgi_req(
    app: Any,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    client_ip: str = "127.0.0.1",
    host: str = "127.0.0.1:18799",
    port: int = 18799,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b""
    hdrs: list[tuple[bytes, bytes]] = [(b"host", host.encode("latin-1"))]
    if payload is not None:
        hdrs.append((b"content-type", b"application/json"))
        hdrs.append((b"content-length", str(len(body)).encode("ascii")))
    for k, v in (headers or {}).items():
        hdrs.append((k.lower().encode("latin-1"), v.encode("latin-1")))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": hdrs,
        "client": (client_ip, 54321),
        "server": ("127.0.0.1", port),
    }

    sent = False
    done = asyncio.Event()

    async def _recv() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await done.wait()
        return {"type": "http.disconnect"}

    status = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def _send(msg: dict[str, Any]) -> None:
        nonlocal status
        if msg["type"] == "http.response.start":
            status = int(msg["status"])
            for hk, hv in msg.get("headers") or []:
                resp_headers[hk.decode("latin-1").lower()] = hv.decode("latin-1")
        elif msg["type"] == "http.response.body":
            chunks.append(bytes(msg.get("body") or b""))
            if not msg.get("more_body", False):
                done.set()

    await app(scope, _recv, _send)
    return status, resp_headers, b"".join(chunks)


def _close_ctx(app: Any) -> None:
    ctx = getattr(getattr(app, "state", None), "ctx", None)
    if ctx is None:
        return
    ev_hub = getattr(ctx, "ui_events", None)
    if ev_hub is not None and hasattr(ev_hub, "close_all"):
        ev_hub.close_all()
    ctx.notify_hub.close_all()
    ctx.procs.close_all()
    if ctx.memory is not None:
        ctx.memory.close()
    if ctx.collab is not None:
        ctx.collab.close()
    ctx.close_loggers()


def _make_app(
    home: Path,
    ws: Path,
    *,
    port: int = 18799,
    extra_env: dict[str, str] | None = None,
) -> Any:
    tok = "tok_" + secrets.token_hex(24)
    env: dict[str, str] = {
        "TASK_GATEWAY_TOKEN": tok,
        "TASK_GATEWAY_WORKSPACE_ROOT": str(ws),
        "TASK_GATEWAY_PORT": str(port),
        "TASK_GATEWAY_SECURITY_PROFILE": "power",
        "TASK_GATEWAY_ALLOW_SHELL": "1",
        "TASK_GATEWAY_READ_ONLY": "0",
        "TASK_GATEWAY_ALLOW_SETUP_UI": "0",
    }
    if extra_env:
        env.update(extra_env)
    return task_gateway.create_app(home_dir=home, env_overrides=env)


class TestUiEtagAndOverviewCaching(unittest.TestCase):
    def test_overview_etag_304_strong_weak_and_invalidation_on_mutation(self) -> None:
        port = 18799

        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_ui_etag_") as td:
                root = Path(td).resolve()
                home, ws = root / "home", root / "ws"
                home.mkdir()
                ws.mkdir()
                app = _make_app(home, ws, port=port)
                ctx = app.state.ctx
                ui_headers = {
                    "Origin": f"http://127.0.0.1:{port}",
                    "X-GemBridge-UI-CSRF": ctx.local_ui_csrf,
                }
                try:
                    # 1. Initial GET returns 200 + strong ETag + Cache-Control: no-store
                    st1, hdr1, body1 = await _asgi_req(app, "GET", "/_local/api/overview", port=port)
                    self.assertEqual(st1, 200)
                    etag1 = hdr1.get("etag", "")
                    self.assertTrue(etag1.startswith('"') and etag1.endswith('"'), etag1)
                    self.assertEqual(hdr1.get("cache-control"), "no-store")
                    d1 = json.loads(body1.decode("utf-8"))
                    self.assertTrue(d1["ok"])
                    self.assertFalse(d1["writes_paused"])

                    # 2. Repeat GET with strong If-None-Match -> 304 Not Modified, empty body
                    st2, hdr2, body2 = await _asgi_req(
                        app,
                        "GET",
                        "/_local/api/overview",
                        port=port,
                        headers={"If-None-Match": etag1},
                    )
                    self.assertEqual(st2, 304)
                    self.assertEqual(body2, b"")
                    self.assertEqual(hdr2.get("etag"), etag1)
                    self.assertEqual(hdr2.get("cache-control"), "no-store")

                    # 3. Repeat GET with weak W/"..." If-None-Match (as converted by SafeGZipMiddleware) -> 304
                    weak_etag1 = f"W/{etag1}"
                    st3, hdr3, body3 = await _asgi_req(
                        app,
                        "GET",
                        "/_local/api/overview",
                        port=port,
                        headers={"If-None-Match": weak_etag1},
                    )
                    self.assertEqual(st3, 304)
                    self.assertEqual(body3, b"")
                    self.assertEqual(hdr3.get("etag"), etag1)

                    # 3b. Comma-separated If-None-Match list containing weak tag -> 304
                    st3b, _, body3b = await _asgi_req(
                        app,
                        "GET",
                        "/_local/api/overview",
                        port=port,
                        headers={"If-None-Match": f'"deadbeef", {weak_etag1}'},
                    )
                    self.assertEqual(st3b, 304)
                    self.assertEqual(body3b, b"")

                    # 4. Mutate writes_paused -> old ETag returns 200 with a NEW ETag
                    st_p, _, _ = await _asgi_req(
                        app,
                        "POST",
                        "/_local/api/pause",
                        {"paused": True},
                        port=port,
                        headers=ui_headers,
                    )
                    self.assertEqual(st_p, 200)

                    st4, hdr4, body4 = await _asgi_req(
                        app,
                        "GET",
                        "/_local/api/overview",
                        port=port,
                        headers={"If-None-Match": weak_etag1},
                    )
                    self.assertEqual(st4, 200)
                    etag2 = hdr4.get("etag", "")
                    self.assertTrue(etag2 and etag2 != etag1)
                    d4 = json.loads(body4.decode("utf-8"))
                    self.assertTrue(d4["writes_paused"])

                    # 5. Mutate config (mcp_readonly_hints_all) -> returns 200 with ANOTHER new ETag
                    st_c, _, _ = await _asgi_req(
                        app,
                        "POST",
                        "/_local/api/config",
                        {"mcp_readonly_hints_all": True},
                        port=port,
                        headers=ui_headers,
                    )
                    self.assertEqual(st_c, 200)

                    st5, hdr5, body5 = await _asgi_req(
                        app,
                        "GET",
                        "/_local/api/overview",
                        port=port,
                        headers={"If-None-Match": etag2},
                    )
                    self.assertEqual(st5, 200)
                    etag3 = hdr5.get("etag", "")
                    self.assertTrue(etag3 and etag3 != etag2)
                    d5 = json.loads(body5.decode("utf-8"))
                    self.assertTrue(d5["mcp_readonly_hints_all"])

                    # 6. Subsequent poll with new ETag -> 304 again
                    st6, _, body6 = await _asgi_req(
                        app,
                        "GET",
                        "/_local/api/overview",
                        port=port,
                        headers={"If-None-Match": f"W/{etag3}"},
                    )
                    self.assertEqual(st6, 304)
                    self.assertEqual(body6, b"")
                finally:
                    _close_ctx(app)

        asyncio.run(_run())

    def test_overview_strips_volatile_hub_age_and_caches_hub_schema_estimation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_ui_hubcache_") as td:
            root = Path(td).resolve()
            home, ws = root / "home", root / "ws"
            home.mkdir()
            ws.mkdir()
            app = _make_app(home, ws, port=18799)
            ctx = app.state.ctx
            try:
                calls = {"exposed": 0, "all_direct": 0, "gen": 1}

                class _FakeHub:
                    def get_tools_generation(self) -> int:
                        return calls["gen"]

                    def get_ui_summary(self) -> dict[str, Any]:
                        return {
                            "servers": [
                                {
                                    "name": "demo",
                                    "enabled": True,
                                    "mode": "direct",
                                    "tool_count": 1,
                                    "cached_tools_updated_at": 1700000000.0,
                                    "cached_tools_age_sec": time.time() - 1700000000.0,
                                    "tools": [{"name": "ping"}],
                                }
                            ],
                            "total_bridged_tools": 1,
                            "direct_tools": 1,
                            "exposed_hub_tools": 1,
                            "enabled_servers": 1,
                            "catalog_servers": 0,
                        }

                    def list_exposed_tools(self, *, read_only: bool = False) -> list[dict[str, Any]]:
                        calls["exposed"] += 1
                        return [
                            {
                                "name": "demo__ping",
                                "description": "Ping",
                                "inputSchema": {"type": "object", "properties": {}},
                            }
                        ]

                    def estimate_all_direct_schema_chars(self, *, read_only: bool = False) -> int:
                        calls["all_direct"] += 1
                        return 128

                ctx.mcp_hub = _FakeHub()

                ov1 = ui_bridge._build_local_ui_overview(ctx)
                self.assertNotIn("cached_tools_age_sec", ov1["mcp_hub"]["servers"][0])
                self.assertEqual(ov1["mcp_hub"]["servers"][0]["cached_tools_updated_at"], 1700000000.0)
                self.assertEqual(calls["exposed"], 1)
                self.assertEqual(calls["all_direct"], 1)

                # Repeated polls hit the Hub schema cache without re-serializing schemas
                for _ in range(4):
                    ov_n = ui_bridge._build_local_ui_overview(ctx)
                    self.assertEqual(ov_n["token_budget"]["hub_chars"], ov1["token_budget"]["hub_chars"])
                self.assertEqual(calls["exposed"], 1)
                self.assertEqual(calls["all_direct"], 1)

                # Bumping tools generation invalidates the cache
                calls["gen"] += 1
                ui_bridge._build_local_ui_overview(ctx)
                self.assertEqual(calls["exposed"], 2)
                self.assertEqual(calls["all_direct"], 2)
            finally:
                _close_ctx(app)

    def test_workspace_or_profile_change_invokes_hub_runtime_invalidation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_ui_wsinv_") as td:
            root = Path(td).resolve()
            home, ws1, ws2 = root / "home", root / "ws1", root / "ws2"
            home.mkdir()
            ws1.mkdir()
            ws2.mkdir()
            app = _make_app(home, ws1, port=18799)
            ctx = app.state.ctx
            try:
                inv_calls: list[float] = []
                setattr(ctx.mcp_hub, "schedule_invalidate_workspace_runtimes", lambda: inv_calls.append(time.monotonic()))

                # Unrelated config toggle should NOT invalidate Hub workspace runtimes
                ui_bridge._ui_update_config(ctx, {"auto_compact_large_outputs": True})
                self.assertEqual(len(inv_calls), 0)

                # Changing security_profile MUST invalidate warm Hub runtimes
                ui_bridge._ui_update_config(ctx, {"security_profile": "standard"})
                self.assertEqual(len(inv_calls), 1)

                # Changing workspace_root MUST invalidate warm Hub runtimes
                ui_bridge._ui_update_config(ctx, {"workspace_root": str(ws2)})
                self.assertEqual(len(inv_calls), 2)
            finally:
                _close_ctx(app)


class TestUiSseEventsEndpoint(unittest.TestCase):
    def test_events_proxy_header_404_and_cross_site_403_and_lan_401(self) -> None:
        port = 18799

        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_ui_sse_sec_") as td:
                root = Path(td).resolve()
                home, ws = root / "home", root / "ws"
                home.mkdir()
                ws.mkdir()
                app = _make_app(home, ws, port=port, extra_env={"TASK_GATEWAY_UI_ALLOW_LAN": "1"})
                try:
                    # 1. Any reverse-proxy header -> strict 404
                    for hdr_name, hdr_val in (
                        ("X-Forwarded-For", "203.0.113.9"),
                        ("CF-Ray", "deadbeef"),
                        ("Tailscale-Funnel-Request", "1"),
                    ):
                        st, _, _ = await _asgi_req(
                            app,
                            "GET",
                            "/_local/api/events",
                            port=port,
                            headers={hdr_name: hdr_val},
                        )
                        self.assertEqual(st, 404, f"Expected 404 for {hdr_name}")

                    # 2. Cross-site Sec-Fetch-Site -> 403
                    st_cs, _, _ = await _asgi_req(
                        app,
                        "GET",
                        "/_local/api/events",
                        port=port,
                        headers={"Sec-Fetch-Site": "cross-site"},
                    )
                    self.assertEqual(st_cs, 403)

                    # 3. Unauthenticated LAN peer -> 401
                    st_lan, _, _ = await _asgi_req(
                        app,
                        "GET",
                        "/_local/api/events",
                        client_ip="192.168.1.42",
                        host=f"192.168.1.50:{port}",
                        port=port,
                    )
                    self.assertEqual(st_lan, 401)
                finally:
                    _close_ctx(app)

        asyncio.run(_run())

    def test_events_loopback_streams_connected_and_debounced_refresh_and_unsubscribes(self) -> None:
        port = 18799

        async def _run() -> None:
            broadcaster = local_ui.UiEventBroadcaster()
            shutdown_ev = asyncio.Event()
            routes = local_ui.build_local_ui_routes(
                bind_port=port,
                api_token="unit_dummy_token_1234567890abcdef",
                get_overview=lambda: {"ok": True},
                set_writes_paused=lambda p: bool(p),
                cancel_job=lambda _jid: {"ok": True},
                revoke_all_oauth=lambda: 0,
                audit_event=lambda *_a, **_kw: None,
                ui_events=broadcaster,
                shutdown_event=shutdown_ev,
                sse_keepalive_sec=5.0,
                sse_debounce_sec=0.05,
            )
            app = Starlette(routes=routes)

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/_local/api/events",
                "raw_path": b"/_local/api/events",
                "query_string": b"",
                "headers": [(b"host", f"127.0.0.1:{port}".encode("ascii"))],
                "client": ("127.0.0.1", 54321),
                "server": ("127.0.0.1", port),
            }

            disconnect_ev = asyncio.Event()
            got_connected = asyncio.Event()
            got_refresh = asyncio.Event()
            status_box: list[int] = []
            headers_out: dict[str, str] = {}
            chunks: list[str] = []

            async def _recv() -> dict[str, Any]:
                await disconnect_ev.wait()
                return {"type": "http.disconnect"}

            async def _send(msg: dict[str, Any]) -> None:
                if msg["type"] == "http.response.start":
                    status_box.append(int(msg["status"]))
                    for hk, hv in msg.get("headers") or []:
                        headers_out[hk.decode("latin-1").lower()] = hv.decode("latin-1")
                elif msg["type"] == "http.response.body":
                    text = bytes(msg.get("body") or b"").decode("utf-8", errors="replace")
                    if text:
                        chunks.append(text)
                        if ": connected" in text:
                            got_connected.set()
                        if "event: refresh" in text:
                            got_refresh.set()

            task = asyncio.create_task(app(scope, _recv, _send))
            try:
                await asyncio.wait_for(got_connected.wait(), timeout=2.0)
                self.assertEqual(status_box, [200])
                self.assertIn("text/event-stream", headers_out.get("content-type", ""))
                self.assertEqual(headers_out.get("x-accel-buffering"), "no")
                self.assertEqual(broadcaster.subscriber_count(), 1)

                # Fire a rapid burst from a worker thread -> coalesced into one debounced refresh event
                def _burst() -> None:
                    broadcaster.notify("config")
                    broadcaster.notify("pause")
                    broadcaster.notify("hub")

                th = threading.Thread(target=_burst)
                th.start()
                th.join(timeout=2.0)

                await asyncio.wait_for(got_refresh.wait(), timeout=2.0)
                joined = "".join(chunks)
                self.assertIn(": connected\n\n", joined)
                self.assertIn('event: refresh\ndata: {"reason":"hub"}\n\n', joined)
                self.assertEqual(joined.count("event: refresh"), 1)

                # Disconnect cleanly unsubscribes
                disconnect_ev.set()
                await asyncio.wait_for(task, timeout=2.0)
                self.assertEqual(broadcaster.subscriber_count(), 0)
            finally:
                if not task.done():
                    disconnect_ev.set()
                    shutdown_ev.set()
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass

        asyncio.run(_run())

    def test_broadcaster_bounds_subscribers_and_drops_oldest_on_queue_full(self) -> None:
        async def _run() -> None:
            b = local_ui.UiEventBroadcaster(max_subscribers=16, queue_maxsize=8)
            queues = [b.subscribe() for _ in range(17)]
            self.assertEqual(b.subscriber_count(), 16)
            # Oldest subscriber received close sentinel (None)
            await asyncio.sleep(0)
            self.assertIsNone(queues[0].get_nowait())

            # Overflow queue_maxsize=8 -> oldest items dropped, newest retained
            for i in range(12):
                b.notify(f"r{i}")
            await asyncio.sleep(0)
            drained: list[str | None] = []
            while not queues[-1].empty():
                drained.append(queues[-1].get_nowait())
            self.assertEqual(len(drained), 8)
            self.assertEqual(drained[0], "r4")
            self.assertEqual(drained[-1], "r11")

            b.close_all()
            self.assertEqual(b.subscriber_count(), 0)

        asyncio.run(_run())


class TestSixLocalesAndUiAssets(unittest.TestCase):
    def test_all_six_locale_jsons_parse_cleanly_with_identical_keys_and_hints_copy(self) -> None:
        parsed: dict[str, dict[str, Any]] = {}
        for code in EXPECTED_LOCALES:
            p = LOCALES_DIR / f"{code}.json"
            self.assertTrue(p.is_file(), f"Missing locale file: {p}")
            raw = p.read_text(encoding="utf-8")
            self.assertNotIn("\u2014", raw, f"Em-dash found in {p.name}")
            data = json.loads(raw)
            self.assertIsInstance(data, dict)
            parsed[code] = data

        base_keys = set(parsed["en"].keys())
        for key in (
            "ovRoHintsOn",
            "ovRoHintsOff",
            "ovRoHintsTitle",
            "wsRoHintsTitle",
            "wsRoHintsOff",
            "wsRoHintsOn",
            "wsRoHintsDesc",
            "toastRoHintsOn",
            "toastRoHintsOff",
        ):
            self.assertIn(key, base_keys)

        for code in EXPECTED_LOCALES:
            self.assertEqual(set(parsed[code].keys()), base_keys, f"Key mismatch in {code}.json")
            self.assertIn("PathJail", parsed[code]["wsRoHintsDesc"])

        html_src = (UI_ASSETS_DIR / "console.html").read_text(encoding="utf-8")
        self.assertIn('id="hero-ro-hints-pill"', html_src)
        self.assertIn('id="ws-ro-hints-row"', html_src)
        self.assertIn('id="ws-ro-hints-switch"', html_src)

        app_src = (UI_ASSETS_DIR / "app.js").read_text(encoding="utf-8")
        self.assertIn("If-None-Match", app_src)
        self.assertIn('new EventSource("/_local/api/events"', app_src)
        self.assertIn("POLL_MS_SSE_OPEN = 12000", app_src)
        self.assertIn("POLL_MS_FALLBACK = 4000", app_src)
        self.assertIn("lastSig.snippet", app_src)
        self.assertIn("renderActiveView", app_src)


if __name__ == "__main__":
    unittest.main()
