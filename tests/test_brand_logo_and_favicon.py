"""Regression tests for GemBridge single-source brand marks, favicon routes, and MCP serverInfo."""

from __future__ import annotations

import ast
import asyncio
import base64
import gzip
import hashlib
import json
from pathlib import Path
import secrets
import struct
import sys
import tempfile
import unittest
from typing import Any
from urllib.parse import urlencode

import gateway
from gateway import brand, oauth_i18n, task_gateway
from gateway.routes import build_rest_routes

REPO_ROOT = Path(__file__).resolve().parent.parent


async def _asgi_request(
    app: Any,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    client: tuple[str, int] = ("127.0.0.1", 54321),
    scheme: str = "http",
) -> tuple[int, dict[str, str], bytes]:
    path_only, _, qs = path.partition("?")
    raw_headers: list[tuple[bytes, bytes]] = []
    has_host = False
    for k, v in (headers or {}).items():
        if k.lower() == "host":
            has_host = True
        raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    if not has_host:
        raw_headers.append((b"host", b"127.0.0.1:8787"))
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": scheme,
        "path": path_only,
        "raw_path": path_only.encode("ascii"),
        "query_string": qs.encode("ascii"),
        "headers": raw_headers,
        "client": client,
        "server": ("127.0.0.1", 8787),
    }
    sent_body = False
    response_done = asyncio.Event()

    async def receive() -> dict[str, Any]:
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body, "more_body": False}
        await response_done.wait()
        return {"type": "http.disconnect"}

    status_code = 0
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code
        mtype = message.get("type")
        if mtype == "http.response.start":
            status_code = int(message["status"])
            for hk, hv in message.get("headers", ()):
                resp_headers[hk.decode("latin-1").lower()] = hv.decode("latin-1")
        elif mtype == "http.response.body":
            chunk = message.get("body", b"")
            if chunk:
                chunks.append(chunk)
            if not message.get("more_body", False):
                response_done.set()

    await app(scope, receive, send)
    return status_code, resp_headers, b"".join(chunks)


def _close_ctx(app: Any) -> None:
    ctx = getattr(app.state, "ctx", None)
    if ctx is None:
        return
    try:
        ctx.notify_hub.close_all()
    except Exception:
        pass
    for attr in ("procs", "memory", "collab", "oauth_store"):
        obj = getattr(ctx, attr, None)
        close_fn = getattr(obj, "close_all", None) or getattr(obj, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass
    try:
        ctx.flush_and_close_log_handles()
    except Exception:
        pass


class TestBrandLogoAndFavicon(unittest.TestCase):
    def _make_app(
        self,
        tmp_dir: Path,
        *,
        public_url: str = "",
        trusted_proxy_hops: int = 0,
        setup_required: bool = False,
    ) -> tuple[Any, str]:
        ws = tmp_dir / "ws"
        ws.mkdir(parents=True, exist_ok=True)
        home = tmp_dir / "home"
        home.mkdir(parents=True, exist_ok=True)
        token = "gb_test_tok_" + secrets.token_hex(16)
        env = {
            "TASK_GATEWAY_TOKEN": token,
            "TASK_GATEWAY_WORKSPACE_ROOT": "" if setup_required else str(ws),
            "TASK_GATEWAY_PUBLIC_URL": public_url,
            "TASK_GATEWAY_TRUSTED_PROXY_HOPS": str(trusted_proxy_hops),
            "TASK_GATEWAY_SETUP_REQUIRED": "1" if setup_required else "0",
            "TASK_GATEWAY_ENABLE_LOCAL_UI": "1",
            "TASK_GATEWAY_UI_ALLOW_LAN": "0",
            "TASK_GATEWAY_SECURITY_PROFILE": "standard",
        }
        app = task_gateway.create_app(home_dir=home, env_overrides=env)
        return app, token

    def test_01_brand_module_is_pure_stdlib_leaf_and_deterministic_assets(self) -> None:
        brand_path = REPO_ROOT / "gateway" / "brand.py"
        tree = ast.parse(brand_path.read_text(encoding="utf-8"), filename=str(brand_path))
        stdlib = sys.stdlib_module_names
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    self.assertIn(top, stdlib, f"Non-stdlib import in gateway/brand.py: {alias.name}")
                    self.assertNotEqual(top, "gateway")
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "gateway/brand.py must not perform relative gateway.* imports")
                top = (node.module or "").split(".", 1)[0]
                self.assertIn(top, stdlib, f"Non-stdlib from-import in gateway/brand.py: {node.module}")

        # Deterministic PNG & PNG-in-ICO parity
        png64 = brand.get_favicon_png_bytes()
        png180 = brand.get_apple_touch_icon_png_bytes()
        ico = brand.get_favicon_ico_bytes()

        self.assertTrue(png64.startswith(b"\x89PNG\r\n\x1a\n"))
        w64, h64, bd64, ct64 = struct.unpack(">IIBB", png64[16:26])
        self.assertEqual((w64, h64, bd64, ct64), (64, 64, 8, 6))

        self.assertTrue(png180.startswith(b"\x89PNG\r\n\x1a\n"))
        w180, h180, bd180, ct180 = struct.unpack(">IIBB", png180[16:26])
        self.assertEqual((w180, h180, bd180, ct180), (180, 180, 8, 6))

        # 22-byte ICO wrapper around exact png64 bytes
        self.assertEqual(len(ico), 22 + len(png64))
        reserved, img_type, count = struct.unpack("<HHH", ico[:6])
        self.assertEqual((reserved, img_type, count), (0, 1, 1))
        ico_w, ico_h, _pal, _res, planes, bpp, sz, off = struct.unpack("<BBBBHHII", ico[6:22])
        self.assertEqual((ico_w, ico_h, planes, bpp, sz, off), (64, 64, 1, 32, len(png64), 22))
        self.assertEqual(ico[22:], png64)

        # No em-dashes in brand HTML/SVG constants
        for txt in (brand.BRAND_MARK_SVG, brand.FAVICON_SVG, brand.FAVICON_HTML_HEAD_TAGS):
            self.assertNotIn("\u2014", txt)

    def test_02_favicon_routes_security_headers_etag_head_and_setup_mode(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_brand_routes_") as td:
            app, _ = self._make_app(Path(td), setup_required=True)
            try:
                # build_rest_routes invariant untouched
                rest_routes, _ = build_rest_routes(app.state.ctx)
                self.assertEqual(len(rest_routes), 46)

                async def _run() -> None:
                    cases = [
                        ("/favicon.svg", "image/svg+xml; charset=utf-8", brand.FAVICON_SVG_BYTES, True),
                        ("/favicon.png", "image/png", brand.get_favicon_png_bytes(), False),
                        ("/favicon.ico", "image/x-icon", brand.get_favicon_ico_bytes(), False),
                        ("/apple-touch-icon.png", "image/png", brand.get_apple_touch_icon_png_bytes(), False),
                    ]
                    for path, exp_ct, exp_bytes, is_svg in cases:
                        # Unauthenticated GET works even while setup_required=True and never gets gzipped
                        st, hdrs, body = await _asgi_request(
                            app,
                            "GET",
                            path,
                            headers={"Accept-Encoding": "gzip"},
                        )
                        self.assertEqual(st, 200, f"GET {path} failed with {st}")
                        self.assertEqual(body, exp_bytes)
                        self.assertEqual(hdrs.get("content-type"), exp_ct)
                        self.assertIsNone(hdrs.get("content-encoding"))
                        self.assertEqual(hdrs.get("content-length"), str(len(exp_bytes)))
                        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
                        self.assertEqual(hdrs.get("x-frame-options"), "DENY")
                        self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")
                        self.assertEqual(hdrs.get("access-control-allow-origin"), "*")
                        self.assertEqual(hdrs.get("cross-origin-resource-policy"), "cross-origin")
                        self.assertEqual(hdrs.get("cache-control"), brand.FAVICON_CACHE_CONTROL)
                        etag = hdrs.get("etag", "")
                        self.assertTrue(etag.startswith('"') and etag.endswith('"'))
                        if is_svg:
                            self.assertEqual(hdrs.get("content-security-policy"), "default-src 'none'; sandbox")
                        else:
                            self.assertIsNone(hdrs.get("content-security-policy"))

                        # HEAD returns identical metadata with empty body
                        st_h, hdrs_h, body_h = await _asgi_request(app, "HEAD", path)
                        self.assertEqual(st_h, 200)
                        self.assertEqual(body_h, b"")
                        self.assertEqual(hdrs_h.get("etag"), etag)
                        self.assertEqual(hdrs_h.get("content-type"), exp_ct)
                        self.assertEqual(hdrs_h.get("content-length"), str(len(exp_bytes)))

                        # If-None-Match (exact, weak, multi-tag, wildcard) -> 304 Not Modified
                        for inm in (etag, f"W/{etag}", f'"other", {etag}', "*"):
                            st_304, hdrs_304, body_304 = await _asgi_request(
                                app,
                                "GET",
                                path,
                                headers={"If-None-Match": inm},
                            )
                            self.assertEqual(st_304, 304, f"{path} INM={inm}")
                            self.assertEqual(body_304, b"")
                            self.assertEqual(hdrs_304.get("etag"), etag)
                            self.assertEqual(hdrs_304.get("x-content-type-options"), "nosniff")

                        # Mismatched ETag -> 200 with full payload
                        st_miss, _, body_miss = await _asgi_request(
                            app,
                            "GET",
                            path,
                            headers={"If-None-Match": '"0000000000000000"'},
                        )
                        self.assertEqual(st_miss, 200)
                        self.assertEqual(body_miss, exp_bytes)

                asyncio.run(_run())
            finally:
                _close_ctx(app)

    def test_03_public_https_origin_validation_matrix(self) -> None:
        valid_cases = [
            ("https://demo.tail15cfdd.ts.net", "https://demo.tail15cfdd.ts.net"),
            ("https://demo.tail15cfdd.ts.net:443/", "https://demo.tail15cfdd.ts.net"),
            ("https://abc.trycloudflare.com", "https://abc.trycloudflare.com"),
            ("https://gw.example.com:8443", "https://gw.example.com:8443"),
        ]
        for raw, expected in valid_cases:
            self.assertEqual(brand.validate_public_https_origin(raw), expected, raw)

        rejected_cases = [
            "",
            "http://demo.tail15cfdd.ts.net",
            "https://127.0.0.1:8787",
            "https://[::1]:8787",
            "https://localhost:8787",
            "https://sub.localhost",
            "https://macbook.local",
            "https://intranet",
            "https://192.168.1.50",
            "https://10.0.0.2",
            "https://172.16.0.10",
            "https://100.64.0.1",
            "https://198.18.0.1",
            "https://your-tailnet.ts.net",
            "https://your-host.example.com",
            "https://demo.ts.net/mcp",
            "https://user:pass@demo.ts.net",
            "https://demo.ts.net?x=1",
            "https://demo.ts.net#frag",
            "https://demo.ts.net\r\nX-Injected: 1",
        ]
        for raw in rejected_cases:
            self.assertEqual(brand.validate_public_https_origin(raw), "", f"Should reject: {raw!r}")

    def test_04_mcp_initialize_version_gating_4mode_origin_and_hot_clear(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_brand_mcp_") as td:
            app, token = self._make_app(
                Path(td),
                public_url="https://initial.tailnet.ts.net",
                trusted_proxy_hops=1,
            )
            try:
                async def _init(
                    proto_ver: str,
                    *,
                    extra_headers: dict[str, str] | None = None,
                    client: tuple[str, int] = ("127.0.0.1", 51234),
                ) -> dict[str, Any]:
                    hdrs = {
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        **(extra_headers or {}),
                    }
                    payload = json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {"protocolVersion": proto_ver},
                        }
                    ).encode("utf-8")
                    st, _, raw = await _asgi_request(app, "POST", "/mcp", headers=hdrs, body=payload, client=client)
                    self.assertEqual(st, 200, raw.decode("utf-8", errors="replace"))
                    return json.loads(raw.decode("utf-8"))["result"]

                async def _run() -> None:
                    # 1. Legacy protocol versions omit title / websiteUrl / icons
                    for legacy in ("2024-11-05", "2025-03-26"):
                        r = await _init(legacy)
                        si = r["serverInfo"]
                        self.assertEqual(si, {"name": "gembridge", "version": gateway.__version__})

                    # 2. 2025-06-18 includes title only
                    r_0618 = await _init("2025-06-18")
                    self.assertEqual(
                        r_0618["serverInfo"],
                        {"name": "gembridge", "version": gateway.__version__, "title": "GemBridge"},
                    )

                    # 3. 2025-11-25 with explicit public_url emits HTTPS PNG + SVG URLs, NO redundant data: URI
                    r_1125 = await _init("2025-11-25")
                    si = r_1125["serverInfo"]
                    self.assertEqual(si["title"], "GemBridge")
                    self.assertEqual(si["websiteUrl"], brand.BRAND_WEBSITE_URL)
                    self.assertEqual(
                        si["icons"],
                        [
                            {"src": "https://initial.tailnet.ts.net/favicon.png", "mimeType": "image/png", "sizes": ["64x64"]},
                            {"src": "https://initial.tailnet.ts.net/favicon.svg", "mimeType": "image/svg+xml", "sizes": ["any"]},
                        ],
                    )
                    # Compact gzip size (no base64 bloat)
                    gz_len = len(gzip.compress(json.dumps(si).encode("utf-8")))
                    self.assertLess(gz_len, 260)

                    # 4. Hot-clearing public_url MUST NOT resurrect startup public_url_configured!
                    app.state.ctx.runtime.apply_update(public_url="")
                    r_cleared = await _init("2025-11-25")
                    si_cleared = r_cleared["serverInfo"]
                    srcs_cleared = [ic["src"] for ic in si_cleared["icons"]]
                    self.assertFalse(any("initial.tailnet.ts.net" in s for s in srcs_cleared))
                    self.assertTrue(srcs_cleared[0].startswith("data:image/png;base64,"))
                    self.assertTrue(srcs_cleared[1].startswith("data:image/svg+xml;base64,"))

                    # 5. Live Funnel / Quick Tunnel / reverse proxy headers resolve dynamically when public_url == ""
                    r_proxy = await _init(
                        "2025-11-25",
                        extra_headers={
                            "X-Forwarded-Proto": "https",
                            "X-Forwarded-Host": "live-tunnel.trycloudflare.com",
                        },
                    )
                    self.assertEqual(
                        [ic["src"] for ic in r_proxy["serverInfo"]["icons"]],
                        [
                            "https://live-tunnel.trycloudflare.com/favicon.png",
                            "https://live-tunnel.trycloudflare.com/favicon.svg",
                        ],
                    )

                    # 6. Proxy forwarding RFC1918 / Clash TUN 198.18 IP falls back to data: URIs (never leaks IP)
                    for bad_host in ("192.168.1.9:8787", "198.18.0.1:8787", "100.64.1.2:8787"):
                        r_bad = await _init(
                            "2025-11-25",
                            extra_headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": bad_host},
                        )
                        for ic in r_bad["serverInfo"]["icons"]:
                            self.assertTrue(ic["src"].startswith("data:"), f"Leaked {bad_host}: {ic['src']}")

                asyncio.run(_run())
            finally:
                _close_ctx(app)

    def test_05_ui_oauth_consent_and_callback_surfaces_share_single_brand_source(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_brand_html_") as td:
            app, _ = self._make_app(Path(td))
            try:
                async def _run() -> None:
                    # 1. /ui renders canonical favicon tags + BRAND_MARK_SVG twice (login gate + rail)
                    st_ui, hdrs_ui, body_ui = await _asgi_request(app, "GET", "/ui")
                    self.assertEqual(st_ui, 200)
                    html_ui = body_ui.decode("utf-8")
                    self.assertIn("img-src 'self' data:", hdrs_ui.get("content-security-policy", ""))
                    self.assertNotIn("__FAVICON_HEAD_TAGS__", html_ui)
                    self.assertNotIn("__BRAND_MARK_SVG__", html_ui)
                    self.assertIn('/favicon.svg', html_ui)
                    self.assertIn('/favicon.png', html_ui)
                    self.assertIn('/apple-touch-icon.png', html_ui)
                    self.assertEqual(html_ui.count(brand.BRAND_MARK_SVG), 2)

                    # 2. /oauth/authorize consent page uses canonical favicon + BRAND_MARK_SVG + minimal img-src CSP
                    dcr_body = json.dumps(
                        {
                            "client_name": "BrandCheckClient",
                            "redirect_uris": ["https://gemini.google.com/oauth/callback"],
                        }
                    ).encode("utf-8")
                    st_reg, _, reg_raw = await _asgi_request(
                        app,
                        "POST",
                        "/oauth/register",
                        headers={"Content-Type": "application/json"},
                        body=dcr_body,
                    )
                    self.assertEqual(st_reg, 201)
                    cid = json.loads(reg_raw.decode("utf-8"))["client_id"]
                    chal = base64.urlsafe_b64encode(hashlib.sha256(b"v" * 48).digest()).rstrip(b"=").decode("ascii")
                    q = urlencode(
                        {
                            "response_type": "code",
                            "client_id": cid,
                            "redirect_uri": "https://gemini.google.com/oauth/callback",
                            "code_challenge": chal,
                            "code_challenge_method": "S256",
                            "state": "brand_check_state",
                            "scope": "mcp:tools",
                        }
                    )
                    st_oa, hdrs_oa, body_oa = await _asgi_request(app, "GET", f"/oauth/authorize?{q}")
                    self.assertEqual(st_oa, 200)
                    html_oa = body_oa.decode("utf-8")
                    self.assertEqual(
                        hdrs_oa.get("content-security-policy"),
                        "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'",
                    )
                    self.assertIn(brand.FAVICON_HTML_HEAD_TAGS, html_oa)
                    self.assertIn(brand.BRAND_MARK_SVG, html_oa)
                    self.assertNotIn('<span class="mark">G</span>', html_oa)

                    # 3. Hub OAuth callback HTML embeds data: favicon + BRAND_MARK_SVG (works standalone too)
                    cb_html = oauth_i18n.render_hub_oauth_callback_html(200, "OK", accept_language="en-US")
                    self.assertIn(brand.FAVICON_SVG_DATA_URI, cb_html)
                    self.assertIn(brand.BRAND_MARK_SVG, cb_html)
                    self.assertNotIn("\u2014", cb_html)

                asyncio.run(_run())
            finally:
                _close_ctx(app)


if __name__ == "__main__":
    unittest.main()
