"""Security, isolation, and UX tests for opt-in LAN /ui & unified UiAccessGuard (Issue #32)."""

from __future__ import annotations

import asyncio
from http.cookies import SimpleCookie
import json
from pathlib import Path
import re
import secrets
import tempfile
import unittest
from typing import Any

from gateway import cli, config as cfg, doctor, task_gateway


_UI_CSRF_RE = re.compile(r'const\s+UI_CSRF\s*=\s*("[^"]*")')
_UI_AUTH_REQ_RE = re.compile(r"const\s+UI_AUTH_REQUIRED\s*=\s*(true|false)")
_UI_MODE_RE = re.compile(r'const\s+UI_ACCESS_MODE\s*=\s*("[^"]*")')


async def _asgi_req(
    app: Any,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    client_ip: str = "127.0.0.1",
    host: str = "127.0.0.1:18799",
    port: int = 18799,
    scheme: str = "http",
    headers: dict[str, str] | None = None,
    cookie: str = "",
) -> tuple[int, list[tuple[str, str]], bytes]:
    raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b""
    req_hdrs: list[tuple[bytes, bytes]] = [(b"host", host.encode("latin-1"))]
    if payload is not None:
        req_hdrs.append((b"content-type", b"application/json"))
        req_hdrs.append((b"content-length", str(len(raw_body)).encode("ascii")))
    if cookie:
        req_hdrs.append((b"cookie", cookie.encode("latin-1")))
    for k, v in (headers or {}).items():
        req_hdrs.append((k.lower().encode("latin-1"), v.encode("latin-1")))

    p_only = path
    qs = b""
    if "?" in path:
        p_only, qs_s = path.split("?", 1)
        qs = qs_s.encode("ascii")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": scheme,
        "path": p_only,
        "raw_path": p_only.encode("ascii"),
        "query_string": qs,
        "headers": req_hdrs,
        "client": (client_ip, 54321),
        "server": ("0.0.0.0", port),
    }
    sent = False
    resp_done = asyncio.Event()

    async def _receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": raw_body, "more_body": False}
        await resp_done.wait()
        return {"type": "http.disconnect"}

    status = 500
    resp_headers: list[tuple[str, str]] = []
    chunks: list[bytes] = []

    async def _send(msg: dict[str, Any]) -> None:
        nonlocal status
        if msg["type"] == "http.response.start":
            status = int(msg["status"])
            for hk, hv in msg.get("headers") or []:
                resp_headers.append((hk.decode("latin-1").lower(), hv.decode("latin-1")))
        elif msg["type"] == "http.response.body":
            chunks.append(bytes(msg.get("body") or b""))
            if not msg.get("more_body", False):
                resp_done.set()

    await app(scope, _receive, _send)
    return status, resp_headers, b"".join(chunks)


def _get_header(headers: list[tuple[str, str]], name: str) -> str:
    low = name.lower()
    for hk, hv in headers:
        if hk == low:
            return hv
    return ""


def _get_set_cookies(headers: list[tuple[str, str]]) -> list[str]:
    return [hv for hk, hv in headers if hk == "set-cookie"]


def _extract_cookie_pair(headers: list[tuple[str, str]], cookie_name: str = "gembridge_ui_sess") -> tuple[str, str]:
    for raw in _get_set_cookies(headers):
        sc: SimpleCookie = SimpleCookie()
        sc.load(raw)
        if cookie_name in sc:
            return f"{cookie_name}={sc[cookie_name].value}", raw
    return "", ""


def _make_app(
    home: Path,
    ws: Path,
    token: str,
    *,
    port: int = 18799,
    extra_env: dict[str, str] | None = None,
) -> Any:
    env: dict[str, str] = {
        "TASK_GATEWAY_WORKSPACE_ROOT": str(ws),
        "TASK_GATEWAY_PORT": str(port),
        "TASK_GATEWAY_SECURITY_PROFILE": "power",
        "TASK_GATEWAY_ALLOW_SETUP_UI": "0",
        "TASK_GATEWAY_TRUSTED_PROXY_HOPS": "1",
    }
    if token:
        env["TASK_GATEWAY_TOKEN"] = token
    if extra_env:
        env.update(extra_env)
    return task_gateway.create_app(home_dir=home, env_overrides=env)


class TestLanUiSecurity(unittest.TestCase):
    def test_01_default_loopback_only_zero_login_and_lan_404(self) -> None:
        port = 18799

        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_lan_def_") as td:
                root = Path(td)
                home, ws = root / "home", root / "ws"
                home.mkdir()
                ws.mkdir()
                tok = secrets.token_hex(32)
                app = _make_app(home, ws, tok, port=port)
                ctx = app.state.ctx
                try:
                    self.assertEqual(ctx.bind_host, "127.0.0.1")
                    self.assertFalse(ctx.ui_allow_lan)

                    # Loopback IPv4, IPv6, and IPv4-mapped IPv6 stay zero-login
                    for peer, host in (
                        ("127.0.0.1", f"127.0.0.1:{port}"),
                        ("::1", f"[::1]:{port}"),
                        ("::ffff:127.0.0.1", f"127.0.0.1:{port}"),
                    ):
                        st, _, body = await _asgi_req(app, "GET", "/ui", client_ip=peer, host=host, port=port)
                        self.assertEqual(st, 200, f"loopback failed for {peer}")
                        html = body.decode("utf-8")
                        self.assertNotIn(tok, html)
                        m_csrf = _UI_CSRF_RE.search(html)
                        m_req = _UI_AUTH_REQ_RE.search(html)
                        m_mode = _UI_MODE_RE.search(html)
                        self.assertIsNotNone(m_csrf)
                        self.assertIsNotNone(m_req)
                        self.assertIsNotNone(m_mode)
                        assert m_csrf and m_req and m_mode
                        self.assertEqual(json.loads(m_csrf.group(1)), ctx.local_ui_csrf)
                        self.assertEqual(m_req.group(1), "false")
                        self.assertEqual(json.loads(m_mode.group(1)), "loopback")

                        st_ov, _, _ = await _asgi_req(app, "GET", "/_local/api/overview", client_ip=peer, host=host, port=port)
                        self.assertEqual(st_ov, 200)

                    # LAN peer gets strict 404 everywhere when default (ui_allow_lan=0)
                    lan_host = f"192.168.1.50:{port}"
                    for meth, ep in (
                        ("GET", "/ui"),
                        ("GET", "/_local/api/overview"),
                        ("GET", "/_local/api/memory"),
                        ("GET", "/_local/api/memory/export"),
                        ("GET", "/_local/api/collab"),
                        ("GET", "/_local/api/hub/presets"),
                        ("POST", "/_local/api/auth/login"),
                        ("POST", "/_local/api/pause"),
                    ):
                        st, _, _ = await _asgi_req(app, meth, ep, {} if meth == "POST" else None, client_ip="192.168.1.25", host=lan_host, port=port)
                        self.assertEqual(st, 404, f"Expected 404 on {meth} {ep}, got {st}")
                finally:
                    ctx.close_loggers()

        asyncio.run(_run())

    def test_02_lan_ui_auth_gate_cookie_flags_unified_routes_and_real_peer_audit(self) -> None:
        port = 18799
        lan_host = f"192.168.1.50:{port}"
        lan_origin = f"http://{lan_host}"

        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_lan_auth_") as td:
                root = Path(td)
                home, ws = root / "home", root / "ws"
                home.mkdir()
                ws.mkdir()
                tok = secrets.token_hex(32)
                app = _make_app(home, ws, tok, port=port, extra_env={"TASK_GATEWAY_UI_ALLOW_LAN": "1"})
                ctx = app.state.ctx
                try:
                    self.assertEqual(ctx.bind_host, "0.0.0.0")
                    self.assertTrue(ctx.ui_allow_lan)

                    # Unauthenticated LAN GET /ui: 200 login gate, empty UI_CSRF, UI_AUTH_REQUIRED=true, CSP form-action 'self'
                    for peer in ("192.168.1.42", "100.80.1.5", "::ffff:192.168.1.42"):
                        st_ui, hdrs_ui, body_ui = await _asgi_req(app, "GET", "/ui", client_ip=peer, host=lan_host, port=port)
                        self.assertEqual(st_ui, 200, f"LAN /ui failed for {peer}")
                        html = body_ui.decode("utf-8")
                        self.assertNotIn(tok, html)
                        self.assertNotIn(ctx.local_ui_csrf, html)
                        self.assertEqual(json.loads(_UI_CSRF_RE.search(html).group(1)), "")  # type: ignore[union-attr]
                        self.assertEqual(_UI_AUTH_REQ_RE.search(html).group(1), "true")  # type: ignore[union-attr]
                        self.assertEqual(json.loads(_UI_MODE_RE.search(html).group(1)), "lan")  # type: ignore[union-attr]
                        self.assertIn("form-action 'self'", _get_header(hdrs_ui, "content-security-policy"))

                    # ALL /_local/api/* GET and POST endpoints (both local_ui.py AND ui_bridge.py) return 401 before login
                    for meth, ep in (
                        ("GET", "/_local/api/overview"),
                        ("GET", "/_local/api/jobs/nonexistent/output"),
                        ("GET", "/_local/api/hub/presets"),
                        ("GET", "/_local/api/memory"),
                        ("GET", "/_local/api/memory/export"),
                        ("GET", "/_local/api/collab"),
                        ("POST", "/_local/api/pause"),
                        ("POST", "/_local/api/token"),
                        ("POST", "/_local/api/config"),
                        ("POST", "/_local/api/oauth/pairing-code"),
                        ("POST", "/_local/api/runtime-url"),
                        ("POST", "/_local/api/memory"),
                        ("POST", "/_local/api/collab/post"),
                    ):
                        st, _, raw = await _asgi_req(
                            app,
                            meth,
                            ep,
                            {} if meth == "POST" else None,
                            client_ip="192.168.1.42",
                            host=lan_host,
                            port=port,
                            headers={"Origin": lan_origin, "Authorization": f"Bearer {tok}"},
                        )
                        self.assertEqual(st, 401, f"Expected 401 unauthenticated LAN on {meth} {ep}, got {st}: {raw!r}")
                        self.assertTrue(json.loads(raw.decode("utf-8")).get("auth_required"))

                    # Plain HTTP LAN login -> HttpOnly, SameSite=Strict, Path=/, NO Secure flag!
                    st_l, hdrs_l, raw_l = await _asgi_req(
                        app,
                        "POST",
                        "/_local/api/auth/login",
                        {"token": tok},
                        client_ip="192.168.1.42",
                        host=lan_host,
                        port=port,
                        scheme="http",
                        headers={"Origin": lan_origin},
                    )
                    self.assertEqual(st_l, 200, raw_l)
                    login_data = json.loads(raw_l.decode("utf-8"))
                    sess_csrf = login_data["csrf"]
                    self.assertTrue(sess_csrf)
                    self.assertNotEqual(sess_csrf, ctx.local_ui_csrf)
                    cookie_pair, raw_set_cookie = _extract_cookie_pair(hdrs_l)
                    self.assertTrue(cookie_pair)
                    sc_low = raw_set_cookie.lower()
                    self.assertIn("httponly", sc_low)
                    self.assertIn("samesite=strict", sc_low)
                    self.assertIn("path=/", sc_low)
                    self.assertNotIn("; secure", sc_low)

                    # HTTPS login -> DOES include Secure flag
                    st_ls, hdrs_ls, _ = await _asgi_req(
                        app,
                        "POST",
                        "/_local/api/auth/login",
                        {"token": tok},
                        client_ip="192.168.1.42",
                        host=lan_host,
                        port=port,
                        scheme="https",
                        headers={"Origin": f"https://{lan_host}"},
                    )
                    self.assertEqual(st_ls, 200)
                    _, raw_set_cookie_https = _extract_cookie_pair(hdrs_ls)
                    self.assertIn("secure", raw_set_cookie_https.lower())

                    # Authenticated GET /ui embeds session CSRF and UI_AUTH_REQUIRED=false
                    st_ui2, _, body_ui2 = await _asgi_req(
                        app, "GET", "/ui", client_ip="192.168.1.42", host=lan_host, port=port, cookie=cookie_pair
                    )
                    self.assertEqual(st_ui2, 200)
                    html2 = body_ui2.decode("utf-8")
                    self.assertEqual(json.loads(_UI_CSRF_RE.search(html2).group(1)), sess_csrf)  # type: ignore[union-attr]
                    self.assertEqual(_UI_AUTH_REQ_RE.search(html2).group(1), "false")  # type: ignore[union-attr]

                    # Authenticated GETs across both local_ui.py and ui_bridge.py return 200
                    for ep in (
                        "/_local/api/overview",
                        "/_local/api/hub/presets",
                        "/_local/api/memory",
                        "/_local/api/memory/export",
                        "/_local/api/collab",
                    ):
                        st_g, _, _ = await _asgi_req(
                            app, "GET", ep, client_ip="192.168.1.42", host=lan_host, port=port, cookie=cookie_pair
                        )
                        self.assertEqual(st_g, 200, f"Authenticated LAN GET {ep} failed: {st_g}")

                    # Authenticated POST with loopback process_csrf is rejected (403); per-session CSRF succeeds (200)
                    st_bad_csrf, _, _ = await _asgi_req(
                        app,
                        "POST",
                        "/_local/api/pause",
                        {"paused": True},
                        client_ip="192.168.1.42",
                        host=lan_host,
                        port=port,
                        cookie=cookie_pair,
                        headers={"Origin": lan_origin, "X-GemBridge-UI-CSRF": ctx.local_ui_csrf},
                    )
                    self.assertEqual(st_bad_csrf, 403)

                    lan_mut_hdrs = {"Origin": lan_origin, "X-GemBridge-UI-CSRF": sess_csrf}
                    st_p, _, _ = await _asgi_req(
                        app, "POST", "/_local/api/pause", {"paused": True},
                        client_ip="192.168.1.42", host=lan_host, port=port, cookie=cookie_pair, headers=lan_mut_hdrs,
                    )
                    self.assertEqual(st_p, 200)
                    st_m, _, _ = await _asgi_req(
                        app, "POST", "/_local/api/memory", {"title": "LAN note", "content": "saved over lan"},
                        client_ip="192.168.1.42", host=lan_host, port=port, cookie=cookie_pair, headers=lan_mut_hdrs,
                    )
                    self.assertEqual(st_m, 200)
                    st_pc, _, _ = await _asgi_req(
                        app, "POST", "/_local/api/oauth/pairing-code", {},
                        client_ip="192.168.1.42", host=lan_host, port=port, cookie=cookie_pair, headers=lan_mut_hdrs,
                    )
                    self.assertEqual(st_pc, 200)

                    # Audit log must record real LAN peer IP ("192.168.1.42"), NOT fake "127.0.0.1"
                    ctx.flush_audit_log()
                    audit_lines = [
                        json.loads(ln)
                        for ln in ctx.audit_log.read_text(encoding="utf-8").splitlines()
                        if ln.strip()
                    ]
                    by_path = {ev["path"]: ev for ev in audit_lines}
                    for ep in ("/_local/api/auth/login", "/_local/api/pause", "/_local/api/memory", "/_local/api/oauth/pairing-code"):
                        self.assertIn(ep, by_path, f"Missing audit event for {ep}")
                        self.assertEqual(by_path[ep]["ip"], "192.168.1.42", f"Audit IP mismatch for {ep}: {by_path[ep]}")
                finally:
                    ctx.close_loggers()

        asyncio.run(_run())

    def test_03_proxy_and_tunnel_headers_always_404_even_when_lan_enabled(self) -> None:
        port = 18799
        lan_host = f"192.168.1.50:{port}"
        lan_origin = f"http://{lan_host}"

        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_lan_proxy_") as td:
                root = Path(td)
                home, ws = root / "home", root / "ws"
                home.mkdir()
                ws.mkdir()
                tok = secrets.token_hex(32)
                app = _make_app(home, ws, tok, port=port, extra_env={"TASK_GATEWAY_UI_ALLOW_LAN": "1"})
                ctx = app.state.ctx
                try:
                    st_l, hdrs_l, _ = await _asgi_req(
                        app, "POST", "/_local/api/auth/login", {"token": tok},
                        client_ip="192.168.1.42", host=lan_host, port=port, headers={"Origin": lan_origin},
                    )
                    self.assertEqual(st_l, 200)
                    cookie_pair, _ = _extract_cookie_pair(hdrs_l)

                    proxy_headers = (
                        {"X-Forwarded-For": "203.0.113.5"},
                        {"X-Forwarded-Host": "demo.ts.net"},
                        {"X-Forwarded-Proto": "https"},
                        {"X-Forwarded-Port": "443"},
                        {"Forwarded": "for=203.0.113.5"},
                        {"CF-Connecting-IP": "198.51.100.7"},
                        {"CF-Ray": "8ab1234567890-SJC"},
                        {"CF-Visitor": '{"scheme":"https"}'},
                        {"Tailscale-User-Login": "alice@example.com"},
                        {"Tailscale-Funnel-Request": "?1"},
                        {"Via": "1.1 cloudflare"},
                        {"X-Real-IP": "203.0.113.9"},
                        {"True-Client-IP": "203.0.113.9"},
                        {"CDN-Loop": "cloudflare"},
                    )
                    for ph in proxy_headers:
                        # Loopback peer (Tailscale Funnel / cloudflared) -> 404
                        st_lb, _, _ = await _asgi_req(app, "GET", "/ui", client_ip="127.0.0.1", host=f"127.0.0.1:{port}", port=port, headers=ph)
                        self.assertEqual(st_lb, 404, f"Loopback /ui leaked with {ph}")
                        # Authenticated LAN peer with proxy header -> 404
                        st_ln, _, _ = await _asgi_req(app, "GET", "/_local/api/overview", client_ip="192.168.1.42", host=lan_host, port=port, cookie=cookie_pair, headers=ph)
                        self.assertEqual(st_ln, 404, f"LAN overview leaked with {ph}")
                        st_mem, _, _ = await _asgi_req(app, "GET", "/_local/api/memory", client_ip="192.168.1.42", host=lan_host, port=port, cookie=cookie_pair, headers=ph)
                        self.assertEqual(st_mem, 404, f"LAN memory leaked with {ph}")
                finally:
                    ctx.close_loggers()

        asyncio.run(_run())

    def test_04_dns_rebinding_host_origin_and_sec_fetch_site_defenses(self) -> None:
        port = 18799
        lan_host = f"192.168.1.50:{port}"
        lan_origin = f"http://{lan_host}"

        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_lan_dns_") as td:
                root = Path(td)
                home, ws = root / "home", root / "ws"
                home.mkdir()
                ws.mkdir()
                tok = secrets.token_hex(32)
                app = _make_app(
                    home, ws, tok, port=port,
                    extra_env={
                        "TASK_GATEWAY_UI_ALLOW_LAN": "1",
                        "TASK_GATEWAY_UI_ALLOWED_HOSTS": "devbox.internal",
                    },
                )
                ctx = app.state.ctx
                try:
                    # DNS rebinding / spoofing Hosts rejected with 404
                    for bad_host in (
                        f"evil.com:{port}",
                        f"8.8.8.8:{port}",
                        f"0.0.0.0:{port}",
                        f"127.0.0.1:{port}",
                        f"localhost:{port}",
                        "192.168.1.50:9999",
                        f"192.168.1.50@evil.com:{port}",
                        f"other.internal:{port}",
                    ):
                        st, _, _ = await _asgi_req(app, "GET", "/ui", client_ip="192.168.1.42", host=bad_host, port=port)
                        self.assertEqual(st, 404, f"Expected 404 for Host={bad_host!r}, got {st}")

                    # Explicit TASK_GATEWAY_UI_ALLOWED_HOSTS and IPv6 ULA literal allowed
                    st_ah, _, _ = await _asgi_req(app, "GET", "/ui", client_ip="192.168.1.42", host=f"devbox.internal:{port}", port=port)
                    self.assertEqual(st_ah, 200)
                    st_v6, _, _ = await _asgi_req(app, "GET", "/ui", client_ip="fd7a:115c:a1e0::2", host=f"[fd7a:115c:a1e0::1]:{port}", port=port)
                    self.assertEqual(st_v6, 200)

                    # Origin & Sec-Fetch-Site checks on login (403)
                    for bad_hdrs in (
                        {"Origin": f"http://evil.com:{port}"},
                        {"Origin": "null"},
                        {"Origin": f"https://{lan_host}"},  # scheme mismatch on plain http
                        {},  # missing Origin & Referer
                        {"Origin": lan_origin, "Sec-Fetch-Site": "cross-site"},
                    ):
                        st, _, _ = await _asgi_req(
                            app, "POST", "/_local/api/auth/login", {"token": tok},
                            client_ip="192.168.1.42", host=lan_host, port=port, headers=bad_hdrs,
                        )
                        self.assertEqual(st, 403, f"Expected 403 login with headers={bad_hdrs!r}, got {st}")

                    # Login validly, then verify Sec-Fetch-Site: cross-site and bad Origin blocked on mutating route
                    st_l, hdrs_l, raw_l = await _asgi_req(
                        app, "POST", "/_local/api/auth/login", {"token": tok},
                        client_ip="192.168.1.42", host=lan_host, port=port, headers={"Origin": lan_origin},
                    )
                    self.assertEqual(st_l, 200)
                    cookie_pair, _ = _extract_cookie_pair(hdrs_l)
                    sess_csrf = json.loads(raw_l.decode("utf-8"))["csrf"]

                    st_cs, _, _ = await _asgi_req(
                        app, "POST", "/_local/api/pause", {"paused": True},
                        client_ip="192.168.1.42", host=lan_host, port=port, cookie=cookie_pair,
                        headers={"Origin": lan_origin, "Sec-Fetch-Site": "cross-site", "X-GemBridge-UI-CSRF": sess_csrf},
                    )
                    self.assertEqual(st_cs, 403)
                finally:
                    ctx.close_loggers()

        asyncio.run(_run())

    def test_05_token_rotation_instant_invalidation_logout_and_oauth_rejection(self) -> None:
        port = 18799
        lan_host = f"192.168.1.50:{port}"
        lan_origin = f"http://{lan_host}"

        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_lan_rot_") as td:
                root = Path(td)
                home, ws = root / "home", root / "ws"
                home.mkdir()
                ws.mkdir()
                tok1 = secrets.token_hex(32)
                tok2 = secrets.token_hex(32)
                app = _make_app(home, ws, tok1, port=port, extra_env={"TASK_GATEWAY_UI_ALLOW_LAN": "1"})
                ctx = app.state.ctx
                try:
                    # Pairing code must NEVER be accepted for LAN /ui login
                    pair = ctx.oauth_store.create_pairing_code(ttl_sec=120, max_profile="readonly")
                    st_pair_login, _, _ = await _asgi_req(
                        app, "POST", "/_local/api/auth/login", {"token": pair["code"]},
                        client_ip="192.168.1.42", host=lan_host, port=port, headers={"Origin": lan_origin},
                    )
                    self.assertEqual(st_pair_login, 401)

                    # Login with master token 1
                    st_l1, hdrs_l1, raw_l1 = await _asgi_req(
                        app, "POST", "/_local/api/auth/login", {"token": tok1},
                        client_ip="192.168.1.42", host=lan_host, port=port, headers={"Origin": lan_origin},
                    )
                    self.assertEqual(st_l1, 200)
                    cookie1, _ = _extract_cookie_pair(hdrs_l1)
                    csrf1 = json.loads(raw_l1.decode("utf-8"))["csrf"]

                    st_ok, _, _ = await _asgi_req(
                        app, "GET", "/_local/api/overview", client_ip="192.168.1.42", host=lan_host, port=port, cookie=cookie1,
                    )
                    self.assertEqual(st_ok, 200)

                    # Rotate master token -> existing cookie immediately invalidated (401 + Max-Age=0)
                    ctx.runtime.apply_update(api_token=tok2)
                    st_rot, hdrs_rot, _ = await _asgi_req(
                        app, "GET", "/_local/api/overview", client_ip="192.168.1.42", host=lan_host, port=port, cookie=cookie1,
                    )
                    self.assertEqual(st_rot, 401)
                    _, cleared_hdr = _extract_cookie_pair(hdrs_rot)
                    self.assertIn("max-age=0", cleared_hdr.lower())

                    st_rot_post, _, _ = await _asgi_req(
                        app, "POST", "/_local/api/pause", {"paused": True},
                        client_ip="192.168.1.42", host=lan_host, port=port, cookie=cookie1,
                        headers={"Origin": lan_origin, "X-GemBridge-UI-CSRF": csrf1},
                    )
                    self.assertEqual(st_rot_post, 401)

                    # Login with new token -> logout -> replay cookie returns 401
                    st_l2, hdrs_l2, raw_l2 = await _asgi_req(
                        app, "POST", "/_local/api/auth/login", {"token": tok2},
                        client_ip="192.168.1.42", host=lan_host, port=port, headers={"Origin": lan_origin},
                    )
                    self.assertEqual(st_l2, 200)
                    cookie2, _ = _extract_cookie_pair(hdrs_l2)
                    csrf2 = json.loads(raw_l2.decode("utf-8"))["csrf"]

                    # Logout without CSRF rejected (403)
                    st_lo_bad, _, _ = await _asgi_req(
                        app, "POST", "/_local/api/auth/logout", {},
                        client_ip="192.168.1.42", host=lan_host, port=port, cookie=cookie2,
                        headers={"Origin": lan_origin},
                    )
                    self.assertEqual(st_lo_bad, 403)

                    st_lo, hdrs_lo, _ = await _asgi_req(
                        app, "POST", "/_local/api/auth/logout", {},
                        client_ip="192.168.1.42", host=lan_host, port=port, cookie=cookie2,
                        headers={"Origin": lan_origin, "X-GemBridge-UI-CSRF": csrf2},
                    )
                    self.assertEqual(st_lo, 200)
                    _, lo_cookie = _extract_cookie_pair(hdrs_lo)
                    self.assertIn("max-age=0", lo_cookie.lower())

                    st_replay, _, _ = await _asgi_req(
                        app, "GET", "/_local/api/overview", client_ip="192.168.1.42", host=lan_host, port=port, cookie=cookie2,
                    )
                    self.assertEqual(st_replay, 401)
                finally:
                    ctx.close_loggers()

        asyncio.run(_run())

    def test_06_dedicated_login_rate_limiter_and_multi_app_session_isolation(self) -> None:
        port = 18799
        lan_host = f"192.168.1.50:{port}"
        lan_origin = f"http://{lan_host}"

        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_lan_rl_") as td:
                root = Path(td)
                h1, w1 = root / "h1", root / "w1"
                h2, w2 = root / "h2", root / "w2"
                for d in (h1, w1, h2, w2):
                    d.mkdir()
                tok1 = secrets.token_hex(32)
                tok2 = secrets.token_hex(32)
                app1 = _make_app(h1, w1, tok1, port=port, extra_env={"TASK_GATEWAY_UI_ALLOW_LAN": "1"})
                app2 = _make_app(h2, w2, tok2, port=port, extra_env={"TASK_GATEWAY_UI_ALLOW_LAN": "1"})
                try:
                    # 8 bad login attempts from 192.168.1.77 -> 9th is 429 with Retry-After
                    for _ in range(8):
                        st, _, _ = await _asgi_req(
                            app1, "POST", "/_local/api/auth/login", {"token": "wrong_token_value"},
                            client_ip="192.168.1.77", host=lan_host, port=port, headers={"Origin": lan_origin},
                        )
                        self.assertEqual(st, 401)
                    st_429, hdrs_429, _ = await _asgi_req(
                        app1, "POST", "/_local/api/auth/login", {"token": tok1},
                        client_ip="192.168.1.77", host=lan_host, port=port, headers={"Origin": lan_origin},
                    )
                    self.assertEqual(st_429, 429)
                    self.assertTrue(_get_header(hdrs_429, "retry-after").isdigit())

                    # Dedicated UI bucket must NOT rate-limit /v1/spec Bearer API auth from same IP
                    st_spec, _, _ = await _asgi_req(
                        app1, "GET", "/v1/spec",
                        client_ip="192.168.1.77", host=lan_host, port=port,
                        headers={"Authorization": f"Bearer {tok1}"},
                    )
                    self.assertEqual(st_spec, 200)

                    # Another LAN IP logs into app1 cleanly; cookie must NOT work on app2
                    st_l1, hdrs_l1, _ = await _asgi_req(
                        app1, "POST", "/_local/api/auth/login", {"token": tok1},
                        client_ip="192.168.1.78", host=lan_host, port=port, headers={"Origin": lan_origin},
                    )
                    self.assertEqual(st_l1, 200)
                    cookie1, _ = _extract_cookie_pair(hdrs_l1)

                    st_cross, _, _ = await _asgi_req(
                        app2, "GET", "/_local/api/overview",
                        client_ip="192.168.1.78", host=lan_host, port=port, cookie=cookie1,
                    )
                    self.assertEqual(st_cross, 401)
                finally:
                    app1.state.ctx.close_loggers()
                    app2.state.ctx.close_loggers()

        asyncio.run(_run())

    def test_07_empty_token_setup_fail_closed_cidr_validators_cli_and_doctor(self) -> None:
        port = 18799
        lan_host = f"192.168.50.5:{port}"
        lan_origin = f"http://{lan_host}"

        # 1. Config validator fail-closed checks
        for bad_cidr in ("0.0.0.0/0", "::/0", "8.8.8.8/32", "192.0.0.0/8", "not-a-cidr", "192.168.1.0/24\nX=1"):
            with self.assertRaises(ValueError, msg=f"Should reject CIDR {bad_cidr!r}"):
                cfg.parse_ui_allowed_cidrs(bad_cidr)
        for bad_bind in ("8.8.8.8", "evil.com", "127.0.0.1\nX=1"):
            with self.assertRaises(ValueError, msg=f"Should reject bind_host {bad_bind!r}"):
                cfg.validate_bind_host(bad_bind)
        for bad_host in ("*.lan", "devbox:8787", "8.8.8.8", "http://devbox"):
            with self.assertRaises(ValueError, msg=f"Should reject allowed_host {bad_host!r}"):
                cfg.parse_ui_allowed_hosts(bad_host)

        # Network/LAN bootstrap keys must NEVER be self-editable via ENV_UPSERT_ALLOWED_KEYS
        for forbidden_key in (
            "TASK_GATEWAY_BIND_HOST",
            "TASK_GATEWAY_UI_ALLOW_LAN",
            "TASK_GATEWAY_UI_ALLOWED_CIDRS",
            "TASK_GATEWAY_UI_ALLOWED_HOSTS",
        ):
            self.assertNotIn(forbidden_key, cfg.ENV_UPSERT_ALLOWED_KEYS)

        # 2. Empty-token setup_required fails closed on LAN while staying usable on loopback; custom CIDR isolates peers
        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_lan_setup_") as td:
                root = Path(td)
                home, ws = root / "home", root / "ws"
                home.mkdir()
                ws.mkdir()
                app = task_gateway.create_app(
                    home_dir=home,
                    env_overrides={
                        "TASK_GATEWAY_TOKEN": "",
                        "TASK_GATEWAY_WORKSPACE_ROOT": str(ws),
                        "TASK_GATEWAY_PORT": str(port),
                        "TASK_GATEWAY_ALLOW_SETUP_UI": "1",
                        "TASK_GATEWAY_UI_ALLOW_LAN": "1",
                        "TASK_GATEWAY_UI_ALLOWED_CIDRS": "192.168.50.0/24",
                    },
                )
                ctx = app.state.ctx
                try:
                    # Peer outside custom CIDR gets 404
                    st_out, _, _ = await _asgi_req(app, "GET", "/ui", client_ip="192.168.1.10", host=lan_host, port=port)
                    self.assertEqual(st_out, 404)

                    # Peer inside custom CIDR cannot log in (503) or bypass auth on config (401)
                    st_login_503, _, _ = await _asgi_req(
                        app, "POST", "/_local/api/auth/login", {"token": ""},
                        client_ip="192.168.50.10", host=lan_host, port=port, headers={"Origin": lan_origin},
                    )
                    self.assertEqual(st_login_503, 503)
                    st_cfg_401, _, _ = await _asgi_req(
                        app, "POST", "/_local/api/config", {"workspace_root": str(ws), "complete_setup": True},
                        client_ip="192.168.50.10", host=lan_host, port=port, headers={"Origin": lan_origin},
                    )
                    self.assertEqual(st_cfg_401, 401)

                    # Loopback setup still succeeds
                    st_lb_ui, _, _ = await _asgi_req(app, "GET", "/ui", client_ip="127.0.0.1", host=f"127.0.0.1:{port}", port=port)
                    self.assertEqual(st_lb_ui, 200)
                finally:
                    ctx.close_loggers()

        asyncio.run(_run())

        # 3. CLI fail-closed on --ui-lan without workspace/env + doctor conflict warning
        with tempfile.TemporaryDirectory(prefix="gb_lan_cli_") as td:
            root = Path(td)
            empty_home = root / "empty_home"
            args = cli._build_parser().parse_args(["up", "--home", str(empty_home), "--ui-lan", "--tunnel", "none"])
            rc = cli._run_up(args)
            self.assertEqual(rc, 2)

            doc_home = root / "doc_home"
            doc_ws = root / "doc_ws"
            (doc_home / "state").mkdir(parents=True)
            (doc_home / "logs").mkdir(parents=True)
            doc_ws.mkdir()
            tok = secrets.token_hex(32)
            (doc_home / "gateway.env").write_text(
                f"TASK_GATEWAY_TOKEN={tok}\n"
                f"TASK_GATEWAY_PORT=19799\n"
                f"TASK_GATEWAY_WORKSPACE_ROOT={doc_ws}\n"
                f"TASK_GATEWAY_UI_ALLOW_LAN=1\n"
                f"TASK_GATEWAY_BIND_HOST=127.0.0.1\n",
                encoding="utf-8",
            )
            rep = doctor.collect_doctor_report(home_dir=doc_home, live=False)
            ui_chk = next((c for c in rep["checks"] if c["id"] == "network.ui_access"), None)
            self.assertIsNotNone(ui_chk)
            assert ui_chk is not None
            self.assertEqual(ui_chk["status"], "warn")

        # 4. _is_usable_lan_ip rejects Clash/TUN fake-ip 198.18.0.0/15, loopback, and link-local
        self.assertFalse(cli._is_usable_lan_ip("198.18.0.1"))
        self.assertFalse(cli._is_usable_lan_ip("198.19.255.254"))
        self.assertFalse(cli._is_usable_lan_ip("127.0.0.1"))
        self.assertFalse(cli._is_usable_lan_ip("169.254.1.10"))
        self.assertTrue(cli._is_usable_lan_ip("10.25.252.134"))
        self.assertTrue(cli._is_usable_lan_ip("192.168.1.50"))
        self.assertTrue(cli._is_usable_lan_ip("100.64.0.12"))


if __name__ == "__main__":
    unittest.main()
