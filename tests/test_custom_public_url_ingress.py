"""Tests for Issue #39 custom public origin / BYO reverse proxy hardening:
- Canonical `normalize_public_url` & `is_custom_public_url`
- `_resolve_public_base_url` precedence (configured origin beats proxy headers; no loopback leak)
- Expanded `_PROXY_HEADERS` blocking `/ui` with 404
- CLI `--public-url` validation, tunnel conflict detection, and `--tunnel auto` non-hijack
- `doctor --live` 4-point ingress & `/ui` 404 anti-leak verification
- `/_local/api/config`, `/_local/api/overview`, `/_local/api/runtime-url` public_url round-trip
"""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import tempfile
import threading
import unittest
from unittest import mock

from starlette.requests import Request

from gateway import cli, config as cfg, doctor, local_ui, oauth_server
from tests.test_collab_structured_gate import _asgi_json, _asgi_lifespan, _make_app


def _make_starlette_request(
    *,
    path: str = "/.well-known/oauth-authorization-server",
    scheme: str = "http",
    client: tuple[str, int] = ("127.0.0.1", 54321),
    headers: dict[str, str] | None = None,
) -> Request:
    raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": scheme,
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "client": client,
        "server": ("127.0.0.1", 8787),
    }
    return Request(scope)


class TestNormalizePublicUrl(unittest.TestCase):
    def test_valid_origins_and_canonicalization(self) -> None:
        self.assertEqual(cfg.normalize_public_url(""), "")
        self.assertEqual(cfg.normalize_public_url("   "), "")
        self.assertEqual(cfg.normalize_public_url(None), "")
        self.assertEqual(cfg.normalize_public_url("HTTPS://MCP.Example.COM:443/"), "https://mcp.example.com")
        self.assertEqual(cfg.normalize_public_url("http://mcp.example.com:80"), "http://mcp.example.com")
        self.assertEqual(cfg.normalize_public_url("https://mcp.example.com:8443/"), "https://mcp.example.com:8443")
        self.assertEqual(cfg.normalize_public_url("https://box.tail123.ts.net/"), "https://box.tail123.ts.net")

    def test_rejects_mcp_suffix_subpaths_userinfo_query_placeholders(self) -> None:
        with self.assertRaisesRegex(ValueError, "origin only"):
            cfg.normalize_public_url("https://mcp.example.com/mcp")
        with self.assertRaisesRegex(ValueError, "origin only"):
            cfg.normalize_public_url("https://mcp.example.com/mcp/ro/")
        with self.assertRaisesRegex(ValueError, "subpath"):
            cfg.normalize_public_url("https://example.com/gembridge")
        with self.assertRaisesRegex(ValueError, "userinfo"):
            cfg.normalize_public_url("https://user:pass@mcp.example.com")
        with self.assertRaisesRegex(ValueError, "query"):
            cfg.normalize_public_url("https://mcp.example.com/?a=1")
        with self.assertRaisesRegex(ValueError, "query"):
            cfg.normalize_public_url("https://mcp.example.com/#frag")
        with self.assertRaisesRegex(ValueError, "placeholder"):
            cfg.normalize_public_url("https://YOUR-HOST.YOUR-TAILNET.ts.net")
        with self.assertRaisesRegex(ValueError, "control characters"):
            cfg.normalize_public_url("https://mcp.example.com\r\nX-Inject: 1")
        with self.assertRaisesRegex(ValueError, "https:// or http://"):
            cfg.normalize_public_url("mcp.example.com")

    def test_is_custom_public_url_classification(self) -> None:
        self.assertTrue(cfg.is_custom_public_url("https://mcp.example.com"))
        self.assertTrue(cfg.is_custom_public_url("https://mcp.example.com:8443/"))
        self.assertFalse(cfg.is_custom_public_url(""))
        self.assertFalse(cfg.is_custom_public_url("https://box.tail123.ts.net"))
        self.assertFalse(cfg.is_custom_public_url("https://abc-123.trycloudflare.com"))
        self.assertFalse(cfg.is_custom_public_url("http://127.0.0.1:8787"))
        self.assertFalse(cfg.is_custom_public_url("http://localhost:8787"))
        self.assertFalse(cfg.is_custom_public_url("https://YOUR-HOST.YOUR-TAILNET.ts.net"))
        self.assertFalse(cfg.is_custom_public_url("https://mcp.example.com/mcp"))


class TestOAuthPublicBaseUrlPrecedence(unittest.TestCase):
    def test_configured_public_url_beats_proxy_headers_and_loopback_host(self) -> None:
        req = _make_starlette_request(
            client=("127.0.0.1", 55000),
            headers={
                "host": "127.0.0.1:8787",
                "x-forwarded-proto": "https",
                "x-forwarded-host": "evil-or-wrong.internal",
            },
        )
        got = oauth_server._resolve_public_base_url(
            req,
            public_url="https://mcp.example.com/",
            bind_port=8787,
            trusted_proxy_hops=1,
        )
        self.assertEqual(got, "https://mcp.example.com")

    def test_unset_public_url_accepts_non_loopback_forwarded_host_but_rejects_loopback(self) -> None:
        req_ok = _make_starlette_request(
            client=("127.0.0.1", 55000),
            headers={
                "host": "127.0.0.1:8787",
                "x-forwarded-proto": "https",
                "x-forwarded-host": "mcp.example.com",
            },
        )
        self.assertEqual(
            oauth_server._resolve_public_base_url(req_ok, public_url="", bind_port=8787, trusted_proxy_hops=1),
            "https://mcp.example.com",
        )

        # Proxy sends X-Forwarded-Proto: https but leaves Nginx default Host: 127.0.0.1:8787 -> must NOT emit https://127.0.0.1:8787
        req_loop = _make_starlette_request(
            client=("127.0.0.1", 55000),
            headers={
                "host": "127.0.0.1:8787",
                "x-forwarded-proto": "https",
            },
        )
        self.assertEqual(
            oauth_server._resolve_public_base_url(req_loop, public_url="", bind_port=8787, trusted_proxy_hops=1),
            "http://127.0.0.1:8787",
        )


class TestExpandedProxyHeadersBlockUi(unittest.TestCase):
    def test_additional_proxy_headers_detected_as_proxied(self) -> None:
        for hdr in (
            "x-nginx-proxy",
            "x-original-forwarded-for",
            "fly-client-ip",
            "fastly-client-ip",
            "x-envoy-external-address",
        ):
            req = _make_starlette_request(
                path="/ui",
                client=("127.0.0.1", 55001),
                headers={"host": "127.0.0.1:8787", hdr: "203.0.113.10"},
            )
            self.assertTrue(local_ui.has_proxy_headers(req), f"Expected proxy header {hdr!r} to be detected")


class TestCliPublicUrlAndTunnelResolution(unittest.TestCase):
    def test_resolve_tunnel_mode_respects_custom_public_url_without_breaking_ts_net(self) -> None:
        with (
            mock.patch.object(cli, "_is_tailscale_funnel_available", return_value=True),
            mock.patch.object(cli.shutil, "which", return_value="/usr/bin/cloudflared"),
        ):
            # Custom domain -> auto resolves to "none" (no tunnel hijack)
            self.assertEqual(
                cli._resolve_tunnel_mode("auto", configured_public_url="https://mcp.example.com"),
                "none",
            )
            # Tailscale DNS URL -> still auto-activates Funnel for backward compat
            self.assertEqual(
                cli._resolve_tunnel_mode("auto", configured_public_url="https://box.tail123.ts.net"),
                "funnel",
            )
            # Explicit --tunnel quick still honors explicit override
            self.assertEqual(
                cli._resolve_tunnel_mode("quick", configured_public_url="https://mcp.example.com"),
                "quick",
            )

    def test_cli_up_rejects_invalid_public_url_and_conflicting_tunnel_flags(self) -> None:
        parser = cli._build_parser()
        with tempfile.TemporaryDirectory(prefix="gb_cli_pub_") as td:
            home = Path(td) / "home"
            ws = Path(td) / "ws"
            ws.mkdir()

            args_bad = parser.parse_args(
                ["up", "--home", str(home), "--workspace", str(ws), "--public-url", "https://mcp.example.com/mcp"]
            )
            self.assertEqual(cli._run_up(args_bad), 2)

            args_conflict = parser.parse_args(
                [
                    "up",
                    "--home",
                    str(home),
                    "--workspace",
                    str(ws),
                    "--public-url",
                    "https://mcp.example.com",
                    "--tunnel",
                    "funnel",
                ]
            )
            self.assertEqual(cli._run_up(args_conflict), 2)


class TestDoctorCustomOriginAndLiveUiIsolation(unittest.TestCase):
    def test_check_tunnels_passes_for_custom_public_url_without_tunnel_binaries(self) -> None:
        with mock.patch.object(doctor.shutil, "which", return_value=None):
            chk = doctor._check_tunnels("https://mcp.example.com/")
        self.assertEqual(chk["status"], "pass")
        self.assertIn("https://mcp.example.com", chk["summary"])
        self.assertEqual(chk["meta"]["custom_public_url"], "https://mcp.example.com")

    def test_live_probe_passes_hardened_proxy_and_fails_leaked_ui(self) -> None:
        mode = {"leak_ui": False}

        class _MockProxyHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args) -> None:
                return

            def do_GET(self) -> None:
                origin = f"http://127.0.0.1:{self.server.server_port}"
                if self.path == "/health":
                    self._send_json(200, {"ok": True, "service": "task-gateway"})
                elif self.path == "/mcp":
                    self.send_response(401)
                    self.send_header(
                        "WWW-Authenticate",
                        f'Bearer resource_metadata="{origin}/.well-known/oauth-protected-resource"',
                    )
                    self.end_headers()
                elif self.path == "/.well-known/oauth-protected-resource":
                    self._send_json(200, {"resource": f"{origin}/mcp", "authorization_servers": [origin]})
                elif self.path == "/.well-known/oauth-authorization-server":
                    self._send_json(200, {"issuer": origin, "authorization_endpoint": f"{origin}/oauth/authorize"})
                elif self.path in ("/ui", "/_local/api/overview"):
                    if mode["leak_ui"]:
                        self._send_json(200, {"ok": True, "leaked": True})
                    else:
                        self.send_response(404)
                        self.end_headers()
                else:
                    self.send_response(404)
                    self.end_headers()

            def _send_json(self, code: int, payload: dict) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockProxyHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            pub = f"http://127.0.0.1:{srv.server_port}"
            # 1) Hardened proxy: all 3 live checks pass
            res_ok = {c["id"]: c for c in doctor._probe_live_public_url(pub)}
            self.assertEqual(res_ok["tunnel.live_probe"]["status"], "pass", res_ok)
            self.assertEqual(res_ok["tunnel.live_oauth_metadata"]["status"], "pass", res_ok)
            self.assertEqual(res_ok["security.public_ui_isolation"]["status"], "pass", res_ok)

            # 2) Naive proxy leaking /ui and /_local/api/overview -> security.public_ui_isolation MUST FAIL
            mode["leak_ui"] = True
            res_leak = {c["id"]: c for c in doctor._probe_live_public_url(pub)}
            self.assertEqual(res_leak["tunnel.live_probe"]["status"], "pass", res_leak)
            self.assertEqual(res_leak["security.public_ui_isolation"]["status"], "fail", res_leak)
            self.assertIn("CRITICAL", res_leak["security.public_ui_isolation"]["summary"])
        finally:
            srv.shutdown()
            srv.server_close()


class TestUiBridgePublicUrlRoundTrip(unittest.TestCase):
    def test_local_config_and_overview_expose_normalized_public_url(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_ui_pub_") as td:
                root = Path(td)
                home = root / "home"
                ws = root / "ws"
                ws.mkdir()
                token = secrets.token_hex(32)
                port = 18953
                app = _make_app(home, ws, token, profile="power", port=port)

                async with _asgi_lifespan(app):
                    csrf = app.state.ctx.local_ui_csrf
                    hdrs = {
                        "X-GemBridge-UI-CSRF": csrf,
                        "Origin": f"http://127.0.0.1:{port}",
                    }

                    # Reject trailing /mcp with clear 400 error
                    st_bad, _, bad = await _asgi_json(
                        app,
                        "POST",
                        "/_local/api/config",
                        {"public_url": "https://mcp.example.com/mcp"},
                        headers=hdrs,
                        port=port,
                    )
                    self.assertEqual(st_bad, 400, bad)
                    self.assertIn("origin only", str(bad))

                    # Save valid custom origin -> persisted & returned cleanly
                    st_ok, _, saved = await _asgi_json(
                        app,
                        "POST",
                        "/_local/api/config",
                        {"public_url": "HTTPS://MCP.Example.COM:443/"},
                        headers=hdrs,
                        port=port,
                    )
                    self.assertEqual(st_ok, 200, saved)
                    self.assertEqual(saved["public_url"], "https://mcp.example.com")
                    self.assertEqual(saved["mcp_url"], "https://mcp.example.com/mcp")

                    # Overview exposes both public_url and mcp_url
                    st_ov, _, ov = await _asgi_json(app, "GET", "/_local/api/overview", port=port)
                    self.assertEqual(st_ov, 200, ov)
                    self.assertEqual(ov["public_url"], "https://mcp.example.com")
                    self.assertEqual(ov["mcp_url"], "https://mcp.example.com/mcp")

                    # OAuth discovery metadata uses configured custom origin unconditionally
                    st_oas, _, oas = await _asgi_json(
                        app,
                        "GET",
                        "/.well-known/oauth-authorization-server",
                        port=port,
                    )
                    self.assertEqual(st_oas, 200, oas)
                    self.assertEqual(oas["issuer"], "https://mcp.example.com")

                    # Clear custom origin -> falls back to loopback mcp_url
                    st_clr, _, cleared = await _asgi_json(
                        app,
                        "POST",
                        "/_local/api/config",
                        {"public_url": ""},
                        headers=hdrs,
                        port=port,
                    )
                    self.assertEqual(st_clr, 200, cleared)
                    self.assertEqual(cleared["public_url"], "")
                    self.assertEqual(cleared["mcp_url"], f"http://127.0.0.1:{port}/mcp")

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
