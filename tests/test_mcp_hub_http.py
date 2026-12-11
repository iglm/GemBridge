"""Unit, security, SWR, and real multi-device federation tests for Remote Streamable HTTP MCP & OAuth 2.1."""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.parse

import uvicorn

from gateway import mcp_discovery, mcp_hub, task_gateway
from gateway.hub import http_transport, net_guard, oauth_client


class _MockMcpState:
    def __init__(self, *, required_bearer: str = "", redirect_to: str = "") -> None:
        self.lock = threading.Lock()
        self.required_bearer = required_bearer
        self.redirect_to = redirect_to
        self.session_seq = 0
        self.active_session = ""
        self.expire_next_call_sid: str = ""
        self.delete_count = 0
        self.leak_hits = 0
        self.refresh_hits = 0
        self.dcr_hits = 0
        self.mutate_hits = 0
        self.tools_extra: list[dict] = []
        self.seen_headers: list[dict[str, str]] = []
        self.seen_methods: list[str] = []


def _start_mock_server(
    state: _MockMcpState,
    *,
    refreshed_token: str = "",
) -> tuple[ThreadingHTTPServer, int]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            port = int(self.server.server_address[1])
            base = f"http://127.0.0.1:{port}"
            if self.path.startswith("/.well-known/oauth-protected-resource"):
                self._send_json(200, {"resource": f"{base}/mcp", "authorization_servers": [base]})
                return
            if self.path.startswith("/.well-known/oauth-authorization-server"):
                self._send_json(
                    200,
                    {
                        "issuer": base,
                        "authorization_endpoint": f"{base}/oauth/authorize",
                        "token_endpoint": f"{base}/oauth/token",
                        "registration_endpoint": f"{base}/oauth/register",
                    },
                )
                return
            self.send_response(404)
            self.end_headers()

        def do_DELETE(self) -> None:  # noqa: N802
            with state.lock:
                state.delete_count += 1
                state.seen_methods.append("DELETE")
            self.send_response(204)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            raw_body = self.rfile.read(length) if length > 0 else b""
            hdrs_lower = {k.lower(): v for k, v in self.headers.items()}

            if self.path == "/leak":
                with state.lock:
                    state.leak_hits += 1
                self.send_response(200)
                self.end_headers()
                return

            if self.path == "/oauth/register":
                with state.lock:
                    state.dcr_hits += 1
                self._send_json(201, {"client_id": f"cid-{state.dcr_hits}", "token_endpoint_auth_method": "none"})
                return

            if self.path == "/oauth/token":
                with state.lock:
                    state.refresh_hits += 1
                    tok_out = refreshed_token or ("oa_tok_" + secrets.token_hex(6))
                    state.required_bearer = tok_out
                self._send_json(
                    200,
                    {
                        "access_token": tok_out,
                        "refresh_token": "ref_next_" + secrets.token_hex(4),
                        "expires_in": 3600,
                        "token_type": "Bearer",
                    },
                )
                return

            with state.lock:
                if state.redirect_to:
                    target = state.redirect_to
                    self.send_response(302)
                    self.send_header("Location", target)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                state.seen_headers.append(hdrs_lower)
                req_bearer = state.required_bearer

            if req_bearer:
                got_auth = hdrs_lower.get("authorization", "")
                if got_auth != f"Bearer {req_bearer}":
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Bearer realm="mock"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

            msg = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            method = str(msg.get("method") or "")
            req_id = msg.get("id")
            with state.lock:
                state.seen_methods.append(method)

            if method == "initialize":
                with state.lock:
                    state.session_seq += 1
                    sid = f"sid-{state.session_seq}"
                    state.active_session = sid
                res = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "mock-http-mcp", "version": "1.0.0"},
                    },
                }
                self._send_json(200, res, extra_headers={"Mcp-Session-Id": sid, "MCP-Protocol-Version": "2025-03-26"})
                return

            if method == "notifications/initialized" or method == "notifications/cancelled":
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            got_sid = hdrs_lower.get("mcp-session-id", "")
            with state.lock:
                expire_sid = state.expire_next_call_sid
                if method == "tools/call" and expire_sid and got_sid == expire_sid:
                    state.expire_next_call_sid = ""
                    should_404 = True
                else:
                    should_404 = False
            if should_404:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if method == "tools/list":
                base_tools = [
                    {
                        "name": "echo",
                        "description": "Read-only echo tool",
                        "annotations": {"readOnlyHint": True},
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "msg": {"type": "string"},
                                "sse": {"type": "boolean"},
                                "big_sse_bytes": {"type": "integer"},
                                "delay": {"type": "number"},
                            },
                        },
                    },
                    {
                        "name": "mutate",
                        "description": "Mutating write tool",
                        "annotations": {"readOnlyHint": False},
                        "inputSchema": {
                            "type": "object",
                            "properties": {"val": {"type": "string"}, "delay": {"type": "number"}},
                        },
                    },
                ]
                with state.lock:
                    extra = list(state.tools_extra)
                self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": base_tools + extra}})
                return

            if method == "tools/call":
                params = msg.get("params") or {}
                t_name = str(params.get("name") or "")
                t_args = params.get("arguments") or {}
                if t_name == "mutate":
                    with state.lock:
                        state.mutate_hits += 1
                delay = float(t_args.get("delay") or 0.0)
                if delay > 0:
                    time.sleep(delay)
                big_n = int(t_args.get("big_sse_bytes") or 0)
                if big_n > 0:
                    # Emit a single SSE data: line much larger than 64 KiB
                    big_text = ("B" * big_n) + "|END_BIG_SSE"
                    rpc_obj = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": big_text}]},
                    }
                    body = f"event: message\ndata: {json.dumps(rpc_obj)}\n\n".encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                out_text = f"{t_name}:{t_args.get('msg') or t_args.get('val') or 'ok'}|sid={got_sid}"
                rpc_obj = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": out_text}]},
                }
                if t_args.get("sse"):
                    notice = json.dumps({"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 50}})
                    final = json.dumps(rpc_obj)
                    body = f": comment\nevent: message\ndata: {notice}\n\nevent: message\ndata: {final}\n\n".encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self._send_json(200, rpc_obj)
                return

            self._send_json(400, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Unknown method"}})

        def _send_json(self, code: int, obj: dict, *, extra_headers: dict[str, str] | None = None) -> None:
            encoded = json.dumps(obj).encode("utf-8")
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(encoded)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, int(srv.server_address[1])


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _start_live_gembridge(
    *,
    home_dir: Path,
    workspace_dir: Path,
    token: str,
    port: int,
    profile: str = "power",
) -> tuple[uvicorn.Server, threading.Thread, object]:
    app = task_gateway.create_app(
        home_dir=home_dir,
        env_overrides={
            "TASK_GATEWAY_TOKEN": token,
            "TASK_GATEWAY_WORKSPACE_ROOT": str(workspace_dir),
            "TASK_GATEWAY_PORT": str(port),
            "TASK_GATEWAY_SECURITY_PROFILE": profile,
        },
    )
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if server.started:
            break
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError(f"Live GemBridge server on port {port} failed to start")
    return server, th, app


class TestMcpHttpSecurityAndTransport(unittest.TestCase):
    def test_url_header_ssrf_tailscale_lan_self_loop_and_dns_pinning(self) -> None:
        # Allowed URLs: public HTTPS, loopback HTTP (non-self port), Tailscale HTTP/HTTPS
        self.assertEqual(net_guard.validate_http_url("https://mcp.monid.ai/v1"), "https://mcp.monid.ai/v1")
        self.assertEqual(
            net_guard.validate_http_url("http://127.0.0.1:9000/mcp", self_bind_port=8787),
            "http://127.0.0.1:9000/mcp",
        )
        self.assertEqual(net_guard.validate_http_url("http://localhost:9000/v1", self_bind_port=8787), "http://localhost:9000/v1")
        self.assertEqual(net_guard.validate_http_url("http://[::1]:9000/v1", self_bind_port=8787), "http://[::1]:9000/v1")
        # Tailscale WireGuard overlay allowed on HTTP & HTTPS out of the box
        self.assertEqual(net_guard.validate_http_url("http://100.64.1.2:8787/mcp"), "http://100.64.1.2:8787/mcp")
        self.assertEqual(net_guard.validate_http_url("http://[fd7a:115c:a1e0::1]:8787/mcp"), "http://[fd7a:115c:a1e0::1]:8787/mcp")
        self.assertEqual(net_guard.validate_http_url("http://box-b.tail15cfdd.ts.net:8787/mcp"), "http://box-b.tail15cfdd.ts.net:8787/mcp")
        # Plaintext RFC1918 LAN HTTP requires explicit opt-in
        with self.assertRaises(ValueError):
            net_guard.validate_http_url("http://192.168.1.50:8787/mcp")
        self.assertEqual(
            net_guard.validate_http_url("http://192.168.1.50:8787/mcp", allow_private_http=True),
            "http://192.168.1.50:8787/mcp",
        )
        # Hard-blocked: self-loop port, self public URL, IMDS/link-local, IPv4-mapped IMDS, Alibaba IMDS, public HTTP
        for bad_url in (
            "",
            "http://example.com/mcp",
            "https://user:pass@mcp.example.com/v1",
            "ftp://mcp.example.com/v1",
            "https://mcp.example.com/v1\r\nX-Test: 1",
            "http://127.0.0.1:8787/mcp",
            "http://localhost:8787/mcp",
            "https://127.0.0.1:8787/mcp",
            "https://my-gw.ts.net/mcp",
            "https://169.254.169.254/latest/meta-data",
            "https://[::ffff:169.254.169.254]/latest/meta-data",
            "http://100.100.100.200/latest/meta-data",
            "https://100.100.100.200/latest/meta-data",
            "https://[fd00:ec2::254]/latest/meta-data",
            "https://0.0.0.0/mcp",
        ):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(ValueError):
                    net_guard.validate_http_url(
                        bad_url,
                        allow_private_http=True,
                        self_bind_port=8787,
                        self_public_url="https://my-gw.ts.net",
                    )

        # DNS rebinding & fail-closed DNS error tests
        with mock.patch("socket.getaddrinfo", side_effect=socket.gaierror("NXDOMAIN")):
            with self.assertRaises(ValueError):
                net_guard.resolve_and_pin_host("https://missing.example.com/mcp")

        # Public FQDN resolving to private / loopback / IPv4-mapped loopback / Tailscale -> BLOCKED!
        for rebind_ip in ("127.0.0.1", "::ffff:127.0.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.5", "100.100.100.200"):
            fake_info = [(socket.AF_INET6 if ":" in rebind_ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (rebind_ip, 443))]
            with mock.patch("socket.getaddrinfo", return_value=fake_info):
                with self.subTest(rebind_ip=rebind_ip):
                    with self.assertRaises(ValueError):
                        net_guard.resolve_and_pin_host("https://evil-public.example.com/mcp")

        # Tailscale MagicDNS *.ts.net resolving to BOTH 100.64.x.x AND fd7a:115c:a1e0::1 -> ALLOWED and pinned!
        ts_infos = [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fd7a:115c:a1e0::2", 443, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.64.2.9", 443)),
        ]
        with mock.patch("socket.getaddrinfo", return_value=ts_infos):
            pin_ip, pin_port, pin_host, pin_scheme = net_guard.resolve_and_pin_host(
                "https://box-b.tail15cfdd.ts.net/mcp"
            )
            self.assertEqual((pin_ip, pin_port, pin_host, pin_scheme), ("100.64.2.9", 443, "box-b.tail15cfdd.ts.net", "https"))
            # Same-origin OAuth on Tailscale MagicDNS works cleanly!
            o_ip, _, _, _ = net_guard.resolve_and_pin_host(
                "https://box-b.tail15cfdd.ts.net/oauth/token",
                target_role="oauth",
                primary_url="https://box-b.tail15cfdd.ts.net/mcp",
            )
            self.assertEqual(o_ip, "100.64.2.9")
            # Cross-origin pivot from Tailscale peer to DIFFERENT private/loopback host is HARD-BLOCKED!
            with self.assertRaises(ValueError):
                net_guard.resolve_and_pin_host(
                    "https://192.168.1.1/oauth/token",
                    target_role="oauth",
                    primary_url="https://box-b.tail15cfdd.ts.net/mcp",
                )
            with self.assertRaises(ValueError):
                net_guard.resolve_and_pin_host(
                    "http://127.0.0.1:9000/oauth/token",
                    target_role="oauth",
                    primary_url="https://box-b.tail15cfdd.ts.net/mcp",
                )

        # Header validation blocks hop-by-hop + federation headers + CRLF
        hdrs = net_guard.validate_http_headers({"X-Api-Key": "val1", "x-api-key": "val2"})
        self.assertEqual(hdrs, {"x-api-key": "val2"})
        for bad_hdrs in (
            {"Host": "evil.example"},
            {"Content-Length": "10"},
            {"Transfer-Encoding": "chunked"},
            {"Connection": "close"},
            {"X-GemBridge-Via": "spoof"},
            {"X-GemBridge-Hop": "0"},
            {"X-Test": "abc\r\nInjected: 1"},
            {"Bad Header Name": "abc"},
        ):
            with self.subTest(bad_hdrs=bad_hdrs):
                with self.assertRaises(ValueError):
                    net_guard.validate_http_headers(bad_hdrs)

    def test_cross_origin_redirect_blocked_and_timeout_no_mutating_retry(self) -> None:
        hdr_secret = "tok_" + secrets.token_hex(6)
        state = _MockMcpState()
        srv, port = _start_mock_server(state)
        state.redirect_to = f"http://localhost:{port}/leak"
        try:
            res = http_transport.send_http_jsonrpc(
                f"http://127.0.0.1:{port}/mcp",
                {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                headers={"Authorization": f"Bearer {hdr_secret}"},
            )
            self.assertEqual(res.status, 302)
            self.assertIn("Blocked cross-origin redirect", res.error_text)
            self.assertEqual(state.leak_hits, 0)

            # Timeout on mutating POST MUST NOT retry (mutate_hits == 1!)
            state.redirect_to = ""
            with tempfile.TemporaryDirectory(prefix="gb_http_to_") as td:
                hub = mcp_hub.McpHub(home_dir=Path(td), call_timeout_sec=1.0, sync_grace_sec=5.0)
                hub.upsert_server("mut_srv", transport="http", url=f"http://127.0.0.1:{port}/mcp", mode="direct", enabled=True)

                async def _run() -> None:
                    try:
                        self.assertTrue((await hub.probe_server("mut_srv"))["ok"])
                        out = await hub.call_tool("mut_srv__mutate", {"val": "once", "delay": 1.4}, timeout_sec=0.6)
                        self.assertTrue(out.get("isError"))
                        self.assertIn('"status":504', out["content"][0]["text"])
                    finally:
                        await hub.close_all()

                asyncio.run(_run())
                self.assertEqual(state.mutate_hits, 1, "Timed-out mutating POST must never be retried")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_streamable_http_large_sse_session_expiry_redaction_gating_and_disabled_403(self) -> None:
        hdr_secret = "hdrsec_" + secrets.token_hex(6)
        q_secret = "qsec_" + secrets.token_hex(6)
        state = _MockMcpState()
        srv, port = _start_mock_server(state)
        try:
            with tempfile.TemporaryDirectory(prefix="gb_http_hub_") as td:
                hub = mcp_hub.McpHub(home_dir=Path(td))
                up = hub.upsert_server(
                    "remote_demo",
                    transport="http",
                    url=f"http://127.0.0.1:{port}/mcp?api_key={q_secret}",
                    headers={"X-Custom-Key": hdr_secret},
                    mode="direct",
                    read_only=False,
                    enabled=True,
                )
                self.assertEqual(up["server"]["transport"], "http")
                self.assertEqual(up["server"]["header_keys"], ["X-Custom-Key"])
                self.assertTrue(up["server"]["url_has_redacted_query"])
                self.assertNotIn(hdr_secret, json.dumps(up))
                self.assertNotIn(q_secret, json.dumps(up))

                # Redacted URL preservation on Edit: submitting masked URL must NOT clobber real query secret!
                masked_url_from_ui = up["server"]["url"]
                hub.upsert_server(
                    "remote_demo",
                    transport="http",
                    url=masked_url_from_ui,
                    headers={},
                    preserve_existing_headers=True,
                    mode="direct",
                    read_only=False,
                    enabled=True,
                )
                self.assertIn(q_secret, hub._servers["remote_demo"]["url"])

                async def _run() -> None:
                    try:
                        probed = await hub.probe_server("remote_demo")
                        self.assertTrue(probed["ok"])
                        self.assertEqual(probed["tool_count"], 2)

                        # Direct JSON call & secret redaction
                        res_json = await hub.call_tool("remote_demo__echo", {"msg": f"hello_{hdr_secret}_{q_secret}"})
                        text_json = res_json["content"][0]["text"]
                        self.assertNotIn(hdr_secret, text_json)
                        self.assertNotIn(q_secret, text_json)
                        self.assertIn("[REDACTED_SECRET]", text_json)
                        with state.lock:
                            first_call_sid = state.active_session
                        self.assertIn(f"sid={first_call_sid}", text_json)

                        # Normal SSE call
                        res_sse = await hub.call_tool("remote_demo__echo", {"msg": "via_sse", "sse": True})
                        self.assertIn(f"echo:via_sse|sid={first_call_sid}", res_sse["content"][0]["text"])

                        # >128 KiB single SSE data: line (verifies 64 KiB truncation fix!)
                        res_big = await hub.call_tool("remote_demo__echo", {"big_sse_bytes": 130_000})
                        self.assertFalse(res_big.get("isError", False), res_big)
                        self.assertIn("BBBB", res_big["content"][0]["text"])

                        # Write gating works on HTTP tools before hitting server
                        blocked = await hub.call_tool("remote_demo__mutate", {"val": "x"}, writes_paused=True)
                        self.assertTrue(blocked.get("isError"))
                        self.assertIn('"status":423', blocked["content"][0]["text"])
                        ro_ok = await hub.call_tool("remote_demo__echo", {"msg": "ro"}, writes_paused=True)
                        self.assertFalse(ro_ok.get("isError", False))

                        # 404 session expiry triggers serialized re-handshake
                        with state.lock:
                            state.expire_next_call_sid = first_call_sid
                        res_re = await hub.call_tool("remote_demo__echo", {"msg": "after404"})
                        with state.lock:
                            re_sid = state.active_session
                        self.assertNotEqual(re_sid, first_call_sid)
                        self.assertIn(f"echo:after404|sid={re_sid}", res_re["content"][0]["text"])

                        # Disabled server returns HTTP 403 (NOT misclassified as 401!)
                        await hub.toggle_server_async("remote_demo", enabled=False)
                        dis_res = await hub.call_tool("echo", {"msg": "x"}, server_name="remote_demo")
                        self.assertTrue(dis_res.get("isError"))
                        self.assertIn('"status":403', dis_res["content"][0]["text"])

                        # Changing URL path clears stale cached_tools!
                        hub.upsert_server(
                            "remote_demo",
                            transport="http",
                            url=f"http://127.0.0.1:{port}/mcp_v2",
                            enabled=True,
                        )
                        self.assertEqual(hub._servers["remote_demo"]["cached_tools"], [])
                    finally:
                        await hub.close_all()

                asyncio.run(_run())
                self.assertGreaterEqual(state.delete_count, 1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_oauth_pkce_gateway_callback_401_single_flight_and_dcr_reuse(self) -> None:
        tok_old = "oa_old_" + secrets.token_hex(6)
        tok_new = "oa_new_" + secrets.token_hex(6)
        q_sec = "qoauth_" + secrets.token_hex(6)
        state = _MockMcpState(required_bearer=tok_new)
        srv, port = _start_mock_server(state, refreshed_token=tok_new)
        try:
            with tempfile.TemporaryDirectory(prefix="gb_http_oauth_") as td:
                hub = mcp_hub.McpHub(
                    home_dir=Path(td),
                    oauth_callback_base_url="http://127.0.0.1:8787",
                )
                hub.upsert_server(
                    "oauth_srv",
                    transport="http",
                    url=f"http://127.0.0.1:{port}/mcp?api_key={q_sec}",
                    mode="direct",
                    read_only=True,
                    enabled=True,
                )

                async def _run() -> None:
                    try:
                        # 1. Start PKCE flow hosted on gateway /_local/oauth/callback (no ephemeral server!)
                        started = await hub.start_http_oauth("oauth_srv")
                        self.assertTrue(started["ok"])
                        self.assertEqual(started["redirect_uri"], "http://127.0.0.1:8787/_local/oauth/callback")
                        # RFC 8707 resource must NOT leak query secrets
                        self.assertNotIn(q_sec, started["authorize_url"])
                        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(started["authorize_url"]).query)
                        st_val = qs["state"][0]
                        self.assertEqual(qs["resource"][0], f"http://127.0.0.1:{port}/mcp")

                        # RFC 9207 issuer mismatch rejected cleanly (consumes state)
                        bad_iss_st, _ = await hub.complete_http_oauth_callback(
                            st_val, code="code1", iss="https://evil.example.com"
                        )
                        self.assertEqual(bad_iss_st, 400)

                        # Re-starting reuses cached DCR client (dcr_hits stays 1!)
                        started2 = await hub.start_http_oauth("oauth_srv")
                        self.assertEqual(state.dcr_hits, 1)
                        st_val2 = urllib.parse.parse_qs(urllib.parse.urlsplit(started2["authorize_url"]).query)["state"][0]

                        # Complete callback -> exchanges code & stores token
                        ok_st, _ = await hub.complete_http_oauth_callback(
                            st_val2, code="valid_code", iss=f"http://127.0.0.1:{port}"
                        )
                        self.assertEqual(ok_st, 200)
                        # Replay of single-use state rejected!
                        rep_st, _ = await hub.complete_http_oauth_callback(st_val2, code="valid_code")
                        self.assertEqual(rep_st, 400)

                        # 2. Force old token to test concurrent 401 single-flight refresh
                        with hub._oauth_store._lock:
                            hub._oauth_store._tokens["oauth_srv"]["access_token"] = tok_old
                            hub._oauth_store._save_locked()
                        state.refresh_hits = 0

                        r1, r2 = await asyncio.gather(
                            hub.call_tool("echo", {"msg": f"a_{tok_new}"}, server_name="oauth_srv"),
                            hub.call_tool("echo", {"msg": "b"}, server_name="oauth_srv"),
                        )
                        self.assertFalse(r1.get("isError", False), r1)
                        self.assertFalse(r2.get("isError", False), r2)
                        self.assertEqual(state.refresh_hits, 1)
                        self.assertNotIn(tok_new, r1["content"][0]["text"])
                        self.assertIn("[REDACTED_SECRET]", r1["content"][0]["text"])

                        # 3. Clear OAuth & verify 401 returns status=401 without tripping circuit breaker
                        cleared = await hub.clear_http_oauth("oauth_srv")
                        self.assertTrue(cleared["ok"] and cleared["cleared"])
                        for _ in range(4):
                            unauth = await hub.call_tool("echo", {"msg": "x"}, server_name="oauth_srv")
                            self.assertTrue(unauth.get("isError"))
                            self.assertIn('"status":401', unauth["content"][0]["text"])
                        rt = hub._get_runtime("oauth_srv")
                        self.assertTrue(rt.auth_required)
                        self.assertEqual(rt.circuit_open_until, 0.0)
                    finally:
                        await hub.close_all()

                asyncio.run(_run())
        finally:
            srv.shutdown()
            srv.server_close()

    def test_async_job_cancel_aborts_socket_fast_and_swr_reconcile_and_pool_isolation(self) -> None:
        state = _MockMcpState()
        srv, port = _start_mock_server(state)
        try:
            with tempfile.TemporaryDirectory(prefix="gb_http_swr_") as td:
                home1 = Path(td) / "h1"
                home2 = Path(td) / "h2"
                home1.mkdir()
                home2.mkdir()

                async def _run() -> None:
                    # 1. Fast cancel_hub_job socket abort + multi-app pool isolation
                    hub1 = mcp_hub.McpHub(home_dir=home1, sync_grace_sec=0.2, cache_ttl_sec=60.0)
                    hub2 = mcp_hub.McpHub(home_dir=home2, cache_ttl_sec=60.0)
                    try:
                        hub1.upsert_server("slow_http", transport="http", url=f"http://127.0.0.1:{port}/mcp", mode="catalog", read_only=True)
                        hub2.upsert_server("peer2", transport="http", url=f"http://127.0.0.1:{port}/mcp", mode="direct", read_only=True)
                        self.assertTrue((await hub1.probe_server("slow_http"))["ok"])
                        self.assertTrue((await hub2.probe_server("peer2"))["ok"])

                        # Promote slow 5s HTTP call immediately (wait_sec=0) and cancel -> must finish fast!
                        _, bg = await hub1.handle_meta_or_bridged_call(
                            "mcp_hub_call",
                            {"server": "slow_http", "tool": "echo", "arguments": {"delay": 5.0}, "wait_sec": 0},
                            read_only=True,
                        )
                        assert bg is not None
                        jid = bg["structuredContent"]["job_id"]
                        t0 = time.monotonic()
                        cres = await hub1.cancel_hub_job(jid)
                        self.assertIsNotNone(cres)
                        self.assertEqual(cres["status"], "cancelled")
                        self.assertLess(time.monotonic() - t0, 1.5)

                        # Closing hub1 must NOT affect hub2's independent pool/session
                        await hub1.close_all()
                        ok2 = await hub2.call_tool("peer2__echo", {"msg": "still_alive"})
                        self.assertFalse(ok2.get("isError", False))
                        self.assertIn("still_alive", ok2["content"][0]["text"])
                    finally:
                        await hub2.close_all()

                    # 2. v0.10.1 SWR persistence + opportunistic reconcile on HTTP reload
                    notified = asyncio.Event()
                    hub_swr = mcp_hub.McpHub(home_dir=home1, cache_ttl_sec=86400.0, on_tools_changed=lambda: notified.set())
                    try:
                        # cached_tools_updated_at survived reload!
                        self.assertIsNotNone(hub_swr._servers["slow_http"]["cached_tools_updated_at"])
                        # Remote server adds a new tool while hub was offline
                        with state.lock:
                            state.tools_extra = [
                                {
                                    "name": "remote_new_tool",
                                    "description": "Added remotely",
                                    "annotations": {"readOnlyHint": True},
                                    "inputSchema": {"type": "object", "properties": {}},
                                }
                            ]
                        # First live call triggers opportunistic SWR background reconcile!
                        res = await hub_swr.call_tool("echo", {"msg": "trigger_swr"}, server_name="slow_http")
                        self.assertFalse(res.get("isError", False))
                        await asyncio.wait_for(notified.wait(), timeout=5.0)
                        tool_names = [t["name"] for t in hub_swr._servers["slow_http"]["cached_tools"]]
                        self.assertIn("remote_new_tool", tool_names)

                        # Prewarm skips auth_required HTTP servers
                        hub_swr._get_runtime("slow_http").auth_required = True
                        with hub_swr._config_lock:
                            hub_swr._servers["slow_http"]["refresh_cached_tools_on_start"] = True
                            eligible = hub_swr._eligible_prewarm_servers_locked(time.monotonic(), 0.0)
                        self.assertNotIn("slow_http", eligible)
                    finally:
                        await hub_swr.close_all()

                asyncio.run(_run())
        finally:
            srv.shutdown()
            srv.server_close()

    def test_discovery_codex_headers_and_standalone_callback_host_guard(self) -> None:
        hdr_tok = "hdr_" + secrets.token_hex(6)
        with tempfile.TemporaryDirectory(prefix="gb_http_disc_") as td:
            home = Path(td) / "home"
            cursor_dir = home / ".cursor"
            cursor_dir.mkdir(parents=True)
            (cursor_dir / "mcp.json").write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "monid": {
                                "url": "https://mcp.monid.ai/v1",
                                "headers": {"Authorization": f"Bearer {hdr_tok}"},
                            },
                            "legacy_http": {"serverUrl": "https://api.example.com/mcp"},
                        }
                    }
                ),
                encoding="utf-8",
            )
            discovered = mcp_discovery.discover_local_configs(user_home=home)
            self.assertEqual(len(discovered), 1)
            srvs = {s["name"]: s for s in discovered[0]["servers"]}
            self.assertEqual(srvs["monid"]["transport"], "http")
            self.assertEqual(srvs["monid"]["header_keys"], ["Authorization"])
            self.assertNotIn(hdr_tok, json.dumps(discovered))

            hub = mcp_hub.McpHub(home_dir=Path(td) / "gb", user_home=home)
            res_cx = hub.upsert_from_json(
                {
                    "mcp_servers": {
                        "codex_http": {
                            "type": "streamable_http",
                            "url": "https://mcp.example.com/v1",
                            "http_headers": {"Authorization": f"Bearer {hdr_tok}"},
                        }
                    }
                }
            )
            self.assertEqual(res_cx["servers"][0]["transport"], "http")
            self.assertEqual(res_cx["servers"][0]["header_keys"], ["Authorization"])

            # Standalone fallback callback server enforces exact Host:port & cancels deadlock-free
            fake_meta = {
                "issuer": "http://127.0.0.1:9999",
                "resource": "http://127.0.0.1:9999/mcp",
                "authorization_endpoint": "http://127.0.0.1:9999/authorize?prompt=consent",
                "token_endpoint": "http://127.0.0.1:9999/token",
                "registration_endpoint": "http://127.0.0.1:9999/register",
                "scopes": ["openid"],
                "allow_private_http": False,
                "allow_private_network": False,
            }
            with (
                mock.patch.object(oauth_client, "discover_oauth_metadata", return_value=fake_meta),
                mock.patch.object(oauth_client, "_http_post_json", return_value={"client_id": "cid-1"}),
            ):
                t0 = time.monotonic()
                r1 = hub._oauth_store.start_pkce_flow("pkce_t", "http://127.0.0.1:9999/mcp", timeout_sec=60.0)
                cb_port = urllib.parse.urlsplit(r1["redirect_uri"]).port
                assert cb_port is not None
                # Send HTTP/1.0 with NO Host header -> MUST return 400!
                with socket.create_connection(("127.0.0.1", cb_port), timeout=2.0) as s:
                    s.sendall(b"GET /callback?state=x HTTP/1.0\r\n\r\n")
                    raw_resp = s.recv(1024).decode("latin-1", errors="replace")
                self.assertIn("400", raw_resp)
                # Send wrong port Host header -> MUST return 400!
                with socket.create_connection(("127.0.0.1", cb_port), timeout=2.0) as s:
                    s.sendall(b"GET /callback?state=x HTTP/1.1\r\nHost: 127.0.0.1:12345\r\nConnection: close\r\n\r\n")
                    raw_resp2 = s.recv(1024).decode("latin-1", errors="replace")
                self.assertIn("400", raw_resp2)
                hub._oauth_store.clear_server("pkce_t")
                hub._oauth_store.close_all()
                self.assertLess(time.monotonic() - t0, 3.0)

    def test_real_gembridge_to_gembridge_federation_and_loop_protection_e2e(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_fed_e2e_") as td:
            root = Path(td).resolve()
            ws_a, home_a = root / "ws_a", root / "home_a"
            ws_b, home_b = root / "ws_b", root / "home_b"
            for d in (ws_a, home_a, ws_b, home_b):
                d.mkdir()
            (ws_b / "remote_note.txt").write_text("hello from GemBridge B!\n", encoding="utf-8")

            tok_a = "tokA_" + secrets.token_hex(16)
            tok_b = "tokB_" + secrets.token_hex(16)
            port_a = _pick_free_port()
            port_b = _pick_free_port()

            srv_a, th_a, app_a = _start_live_gembridge(home_dir=home_a, workspace_dir=ws_a, token=tok_a, port=port_a)
            srv_b, th_b, app_b = _start_live_gembridge(home_dir=home_b, workspace_dir=ws_b, token=tok_b, port=port_b)
            try:
                ctx_a = app_a.state.ctx
                ctx_b = app_b.state.ctx

                # 1. Self-loop on GemBridge A's own port MUST be rejected immediately
                with self.assertRaises(ValueError):
                    ctx_a.mcp_hub.upsert_server(
                        "self_loop",
                        transport="http",
                        url=f"http://127.0.0.1:{port_a}/mcp",
                        headers={"Authorization": f"Bearer {tok_a}"},
                    )

                # 2. Mount GemBridge B's /mcp (RW) and /mcp/ro (RO) on GemBridge A in catalog mode
                ctx_a.mcp_hub.upsert_server(
                    "peer_b",
                    transport="http",
                    url=f"http://127.0.0.1:{port_b}/mcp",
                    headers={"Authorization": f"Bearer {tok_b}"},
                    mode="catalog",
                    read_only=False,
                    enabled=True,
                )
                ctx_a.mcp_hub.upsert_server(
                    "peer_b_ro",
                    transport="http",
                    url=f"http://127.0.0.1:{port_b}/mcp/ro",
                    headers={"Authorization": f"Bearer {tok_b}"},
                    mode="catalog",
                    read_only=False,
                    enabled=True,
                )

                async def _run_fed() -> None:
                    p_rw = await ctx_a.mcp_hub.probe_server("peer_b")
                    self.assertTrue(p_rw["ok"], p_rw)
                    self.assertGreaterEqual(p_rw["tool_count"], 15)

                    p_ro = await ctx_a.mcp_hub.probe_server("peer_b_ro")
                    self.assertTrue(p_ro["ok"], p_ro)
                    ro_names = {t["name"] for t in ctx_a.mcp_hub._servers["peer_b_ro"]["cached_tools"]}
                    self.assertIn("files_read", ro_names)
                    self.assertNotIn("files_write", ro_names)
                    self.assertNotIn("shell_exec", ro_names)

                    # Read remote file on GemBridge B via catalog mcp_hub_call on A!
                    handled, res_read = await ctx_a.mcp_hub.handle_meta_or_bridged_call(
                        "mcp_hub_call",
                        {"server": "peer_b", "tool": "files_read", "arguments": {"path": "remote_note.txt"}},
                        read_only=False,
                        writes_paused=False,
                    )
                    self.assertTrue(handled)
                    assert res_read is not None
                    self.assertFalse(res_read.get("isError", False), res_read)
                    self.assertIn("hello from GemBridge B!", res_read["content"][0]["text"])

                    # Writes paused on A blocks mutating files_write on B BEFORE hitting B!
                    _, res_paused = await ctx_a.mcp_hub.handle_meta_or_bridged_call(
                        "mcp_hub_call",
                        {
                            "server": "peer_b",
                            "tool": "files_write",
                            "arguments": {"path": "blocked.txt", "content": "nope"},
                        },
                        read_only=False,
                        writes_paused=True,
                    )
                    assert res_paused is not None
                    self.assertTrue(res_paused.get("isError"))
                    self.assertIn('"status":423', res_paused["content"][0]["text"])
                    self.assertFalse((ws_b / "blocked.txt").exists())

                    # 3. Transitive cycle protection (A -> B -> A):
                    # Mount A on B, then ask A -> B -> A -> MUST fail cleanly with HTTP 508 Loop Detected!
                    ctx_b.mcp_hub.upsert_server(
                        "back_to_a",
                        transport="http",
                        url=f"http://127.0.0.1:{port_a}/mcp",
                        headers={"Authorization": f"Bearer {tok_a}"},
                        mode="catalog",
                        enabled=True,
                    )
                    p_back = await ctx_b.mcp_hub.probe_server("back_to_a")
                    self.assertTrue(p_back["ok"], p_back)
                    # Re-probe peer_b on A so A sees B's catalog meta-tool mcp_hub_call
                    await ctx_a.mcp_hub.probe_server("peer_b")

                    _, loop_res = await ctx_a.mcp_hub.handle_meta_or_bridged_call(
                        "mcp_hub_call",
                        {
                            "server": "peer_b",
                            "tool": "mcp_hub_call",
                            "arguments": {
                                "server": "back_to_a",
                                "tool": "workspace_spec",
                                "arguments": {},
                            },
                        },
                        read_only=False,
                        writes_paused=False,
                    )
                    assert loop_res is not None
                    self.assertTrue(loop_res.get("isError"), loop_res)
                    self.assertIn("508", loop_res["content"][0]["text"])

                asyncio.run(_run_fed())
            finally:
                srv_a.should_exit = True
                srv_b.should_exit = True
                th_a.join(timeout=5.0)
                th_b.join(timeout=5.0)


if __name__ == "__main__":
    unittest.main()
