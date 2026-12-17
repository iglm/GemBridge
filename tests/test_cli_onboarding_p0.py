#!/usr/bin/env python3
"""Unit & ASGI integration tests for P0 CLI & runtime onboarding fixes:

1. First-run Setup Wizard auto-opens `/ui` with `--no-open` opt-out and
   headless/SSH/CI/test/non-TTY safety guards.
2. Live `tunnel_status` & `tunnel_detail` synchronization into `/_local/api/overview`
   via existing `POST /_local/api/runtime-url` (zero new REST routes) and safe
   standalone defaults.
3. 2-line post-start next-step footer (`@Gembridge`) on both normal startup and
   post-onboarding Setup Wizard transition.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
from pathlib import Path
import secrets
import subprocess
import tempfile
from typing import Any
import unittest
from unittest import mock

from starlette.applications import Starlette

from gateway import cli, task_gateway
from gateway.routes import build_rest_routes


class _FakeTty:
    def __init__(self, tty: bool) -> None:
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


def _close_ctx(app: Starlette) -> None:
    ctx = getattr(getattr(app, "state", None), "ctx", None)
    if ctx is None:
        return
    ctx.notify_hub.close_all()
    ctx.procs.close_all()
    if ctx.memory is not None:
        ctx.memory.close()
    if ctx.collab is not None:
        ctx.collab.close()
    if ctx.oauth_store is not None and callable(getattr(ctx.oauth_store, "close", None)):
        ctx.oauth_store.close()
    ctx.flush_and_close_log_handles()


async def _asgi_req(
    app: Starlette,
    method: str,
    path: str,
    *,
    port: int = 8787,
    token: str = "",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b""
    hdr_list: list[tuple[bytes, bytes]] = [(b"host", f"127.0.0.1:{port}".encode("ascii"))]
    if token:
        hdr_list.append((b"authorization", f"Bearer {token}".encode("ascii")))
    if payload is not None:
        hdr_list.append((b"content-type", b"application/json"))
        hdr_list.append((b"content-length", str(len(body)).encode("ascii")))
    for k, v in (headers or {}).items():
        hdr_list.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": b"",
        "headers": hdr_list,
        "client": ("127.0.0.1", 54321),
        "server": ("127.0.0.1", port),
    }
    sent = False
    status_code = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def _recv() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _send(msg: dict[str, Any]) -> None:
        nonlocal status_code
        if msg["type"] == "http.response.start":
            status_code = int(msg["status"])
            resp_headers.update(
                {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in msg.get("headers") or []}
            )
        elif msg["type"] == "http.response.body":
            chunks.append(bytes(msg.get("body") or b""))

    await app(scope, _recv, _send)
    raw = b"".join(chunks).decode("utf-8", errors="replace")
    return status_code, resp_headers, (json.loads(raw) if raw.strip() else {})


def _run_req(
    app: Starlette,
    method: str,
    path: str,
    *,
    port: int = 8787,
    token: str = "",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    return asyncio.run(
        _asgi_req(app, method, path, port=port, token=token, payload=payload, headers=headers)
    )


class TestCliAutoOpenP0(unittest.TestCase):
    def test_parser_open_and_no_open_flags(self) -> None:
        parser = cli._build_parser()
        ns_default = parser.parse_args(["up"])
        ns_open = parser.parse_args(["up", "--open"])
        ns_no_open = parser.parse_args(["up", "--no-open"])
        self.assertIsNone(ns_default.open_browser)
        self.assertIs(ns_open.open_browser, True)
        self.assertIs(ns_no_open.open_browser, False)

    def test_can_auto_open_browser_guards(self) -> None:
        tty = _FakeTty(True)
        no_tty = _FakeTty(False)
        clean_mods: dict[str, Any] = {"sys": object()}

        # Desktop interactive terminals allow auto-open
        self.assertEqual(
            cli._can_auto_open_browser(env={}, platform="win32", stdin=tty, stdout=tty, modules=clean_mods),
            (True, ""),
        )
        self.assertEqual(
            cli._can_auto_open_browser(env={}, platform="darwin", stdin=tty, stdout=tty, modules=clean_mods),
            (True, ""),
        )
        self.assertEqual(
            cli._can_auto_open_browser(
                env={"DISPLAY": ":0"}, platform="linux", stdin=tty, stdout=tty, modules=clean_mods
            ),
            (True, ""),
        )
        self.assertEqual(
            cli._can_auto_open_browser(
                env={"WAYLAND_DISPLAY": "wayland-0"}, platform="linux", stdin=tty, stdout=tty, modules=clean_mods
            ),
            (True, ""),
        )
        # Falsy CI values do not block desktop auto-open
        self.assertEqual(
            cli._can_auto_open_browser(
                env={"CI": "false"}, platform="win32", stdin=tty, stdout=tty, modules=clean_mods
            ),
            (True, ""),
        )

        # Headless Linux without DISPLAY/WAYLAND_DISPLAY -> skip
        self.assertEqual(
            cli._can_auto_open_browser(env={}, platform="linux", stdin=tty, stdout=tty, modules=clean_mods),
            (False, "headless_display"),
        )
        # CI environments -> skip
        for ci_env in ({"CI": "true"}, {"CI": "1"}, {"GITHUB_ACTIONS": "true"}):
            with self.subTest(ci_env=ci_env):
                self.assertEqual(
                    cli._can_auto_open_browser(
                        env=ci_env, platform="win32", stdin=tty, stdout=tty, modules=clean_mods
                    ),
                    (False, "ci"),
                )
        # SSH sessions -> skip
        for ssh_env in (
            {"SSH_CONNECTION": "10.0.0.1 51234 10.0.0.2 22"},
            {"SSH_TTY": "/dev/pts/0"},
            {"SSH_CLIENT": "10.0.0.1 51234 22"},
        ):
            with self.subTest(ssh_env=ssh_env):
                self.assertEqual(
                    cli._can_auto_open_browser(
                        env=ssh_env, platform="darwin", stdin=tty, stdout=tty, modules=clean_mods
                    ),
                    (False, "ssh"),
                )
        # Test runners -> skip
        self.assertEqual(
            cli._can_auto_open_browser(
                env={"PYTEST_CURRENT_TEST": "tests/test_x.py::test_y"},
                platform="win32",
                stdin=tty,
                stdout=tty,
                modules=clean_mods,
            ),
            (False, "test_env"),
        )
        self.assertEqual(
            cli._can_auto_open_browser(
                env={}, platform="win32", stdin=tty, stdout=tty, modules={"unittest": object()}
            ),
            (False, "test_runner"),
        )
        self.assertEqual(
            cli._can_auto_open_browser(
                env={}, platform="win32", stdin=tty, stdout=tty, modules={"pytest": object()}
            ),
            (False, "test_runner"),
        )
        # Non-TTY stdout or stdin -> skip
        self.assertEqual(
            cli._can_auto_open_browser(env={}, platform="win32", stdin=tty, stdout=no_tty, modules=clean_mods),
            (False, "non_tty"),
        )
        self.assertEqual(
            cli._can_auto_open_browser(env={}, platform="win32", stdin=no_tty, stdout=tty, modules=clean_mods),
            (False, "non_tty"),
        )

    def test_should_open_browser_matrix(self) -> None:
        parser = cli._build_parser()
        tty = _FakeTty(True)
        clean_mods: dict[str, Any] = {"sys": object()}
        desktop_kw = {"env": {}, "platform": "win32", "stdin": tty, "stdout": tty, "modules": clean_mods}

        # Setup Wizard auto-opens by default on desktop TTY
        self.assertTrue(cli._should_open_browser(parser.parse_args(["up"]), is_setup_wizard=True, **desktop_kw))
        # Setup Wizard respects --no-open and --exit-after-ready
        self.assertFalse(
            cli._should_open_browser(parser.parse_args(["up", "--no-open"]), is_setup_wizard=True, **desktop_kw)
        )
        self.assertFalse(
            cli._should_open_browser(
                parser.parse_args(["up", "--exit-after-ready"]), is_setup_wizard=True, **desktop_kw
            )
        )
        # Setup Wizard skips under CI/headless
        self.assertFalse(
            cli._should_open_browser(
                parser.parse_args(["up"]),
                is_setup_wizard=True,
                env={"CI": "true"},
                platform="win32",
                stdin=tty,
                stdout=tty,
                modules=clean_mods,
            )
        )
        # Normal startup does NOT auto-open unless --open is explicitly passed
        self.assertFalse(cli._should_open_browser(parser.parse_args(["up"]), is_setup_wizard=False, **desktop_kw))
        self.assertTrue(
            cli._should_open_browser(parser.parse_args(["up", "--open"]), is_setup_wizard=False, **desktop_kw)
        )
        self.assertFalse(
            cli._should_open_browser(
                parser.parse_args(["up", "--open", "--exit-after-ready"]), is_setup_wizard=False, **desktop_kw
            )
        )
        self.assertFalse(
            cli._should_open_browser(parser.parse_args(["up", "--no-open"]), is_setup_wizard=False, **desktop_kw)
        )

    def test_run_up_setup_wizard_auto_opens_and_honors_no_open(self) -> None:
        parser = cli._build_parser()

        class _FakeGwProc:
            pid = 42424

            def poll(self) -> None:
                return None

        for argv, can_open, expect_opened in (
            (["up", "--port", "18941"], (True, ""), True),
            (["up", "--port", "18941", "--no-open"], (True, ""), False),
            (["up", "--port", "18941", "--exit-after-ready"], (True, ""), False),
            (["up", "--port", "18941"], (False, "ci"), False),
        ):
            with self.subTest(argv=argv, can_open=can_open):
                with tempfile.TemporaryDirectory(prefix="gb_p0_open_") as td:
                    home = Path(td) / "home"
                    args = parser.parse_args([*argv, "--home", str(home)])
                    opened_urls: list[str] = []

                    class _StopAfterFirstSleep:
                        def __init__(self) -> None:
                            self._set = False

                        def is_set(self) -> bool:
                            return self._set

                        def set(self) -> None:
                            self._set = True

                    evt = _StopAfterFirstSleep()

                    def _fake_sleep(_s: float) -> None:
                        evt.set()

                    buf = io.StringIO()
                    with (
                        mock.patch.object(cli, "_probe_port_state", return_value="free"),
                        mock.patch.object(cli.subprocess, "Popen", return_value=_FakeGwProc()),
                        mock.patch.object(cli, "_wait_health", return_value=True),
                        mock.patch.object(cli, "_kill_tree"),
                        mock.patch.object(cli, "_can_auto_open_browser", return_value=can_open),
                        mock.patch.object(
                            cli.webbrowser, "open", side_effect=lambda u: opened_urls.append(u) or True
                        ),
                        mock.patch.object(cli.threading, "Event", return_value=evt),
                        mock.patch.object(cli.time, "sleep", side_effect=_fake_sleep),
                        mock.patch.object(cli, "_fetch_local_overview", return_value={"ok": True, "setup_required": True}),
                        contextlib.redirect_stdout(buf),
                    ):
                        rc = cli._run_up(args)
                    self.assertEqual(rc, 0)
                    if expect_opened:
                        self.assertEqual(opened_urls, ["http://127.0.0.1:18941/ui"])
                    else:
                        self.assertEqual(opened_urls, [])


class TestTunnelStatusSyncP0(unittest.TestCase):
    def _make_app(
        self,
        home: Path,
        ws: Path,
        *,
        port: int = 18942,
        public_url: str = "",
    ) -> tuple[Starlette, str]:
        tok = "p0tok_" + secrets.token_hex(24)
        env = {
            "TASK_GATEWAY_TOKEN": tok,
            "TASK_GATEWAY_WORKSPACE_ROOT": str(ws),
            "TASK_GATEWAY_PORT": str(port),
            "TASK_GATEWAY_SECURITY_PROFILE": "standard",
            "TASK_GATEWAY_BUILTIN_MEMORY": "0",
        }
        if public_url:
            env["TASK_GATEWAY_PUBLIC_URL"] = public_url
        return task_gateway.create_app(home_dir=home, env_overrides=env), tok

    def test_overview_safe_defaults_and_route_count_invariant(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_p0_ov_") as td:
            root = Path(td).resolve()
            ws = root / "ws"
            ws.mkdir()
            h_local = root / "h_local"
            h_https = root / "h_https"
            h_loopback_https = root / "h_loop_https"
            h_plain_http = root / "h_plain_http"
            for d in (h_local, h_https, h_loopback_https, h_plain_http):
                d.mkdir()

            app_local, _ = self._make_app(h_local, ws, port=18942)
            app_https, _ = self._make_app(h_https, ws, port=18943, public_url="https://mcp.example.com")
            app_loop_https, _ = self._make_app(h_loopback_https, ws, port=18944, public_url="https://127.0.0.1:8443")
            app_plain_http, _ = self._make_app(h_plain_http, ws, port=18945, public_url="http://mcp.example.com")
            try:
                # Exact 46 REST routes / 44 handlers preserved
                routes, handlers = build_rest_routes(app_local.state.ctx)
                self.assertEqual(len(routes), 46)
                self.assertEqual(len(handlers), 44)

                st1, _, ov1 = _run_req(app_local, "GET", "/_local/api/overview", port=18942)
                self.assertEqual(st1, 200)
                self.assertEqual(ov1["tunnel_status"], "local_only")
                self.assertEqual(ov1["tunnel_detail"], "")

                st2, _, ov2 = _run_req(app_https, "GET", "/_local/api/overview", port=18943)
                self.assertEqual(st2, 200)
                self.assertEqual(ov2["tunnel_status"], "ready")
                self.assertEqual(ov2["tunnel_detail"], "")

                st3, _, ov3 = _run_req(app_loop_https, "GET", "/_local/api/overview", port=18944)
                self.assertEqual(st3, 200)
                self.assertEqual(ov3["tunnel_status"], "local_only")

                st4, _, ov4 = _run_req(app_plain_http, "GET", "/_local/api/overview", port=18945)
                self.assertEqual(st4, 200)
                self.assertEqual(ov4["tunnel_status"], "local_only")
            finally:
                for a in (app_local, app_https, app_loop_https, app_plain_http):
                    _close_ctx(a)

    def test_runtime_url_transitions_redaction_config_reset_and_isolation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_p0_sync_") as td:
            root = Path(td).resolve()
            ws = root / "ws"
            h1, h2 = root / "h1", root / "h2"
            for d in (ws, h1, h2):
                d.mkdir()
            port1, port2 = 18946, 18947
            app1, tok1 = self._make_app(h1, ws, port=port1)
            app2, _tok2 = self._make_app(h2, ws, port=port2)
            try:
                csrf1 = app1.state.ctx.local_ui_csrf
                ui_hdrs1 = {"Origin": f"http://127.0.0.1:{port1}", "X-GemBridge-UI-CSRF": csrf1}

                # 1. Invalid payloads rejected with 400
                st_empty, _, _ = _run_req(app1, "POST", "/_local/api/runtime-url", port=port1, token=tok1, payload={})
                self.assertEqual(st_empty, 400)
                st_bad, _, _ = _run_req(
                    app1,
                    "POST",
                    "/_local/api/runtime-url",
                    port=port1,
                    token=tok1,
                    payload={"tunnel_status": "unknown_state"},
                )
                self.assertEqual(st_bad, 400)

                # 2. Transition -> starting (without clobbering public_url)
                _, hdr_init, _ = _run_req(app1, "GET", "/_local/api/overview", port=port1)
                etag_init = hdr_init.get("etag", "")
                st_s, _, d_s = _run_req(
                    app1,
                    "POST",
                    "/_local/api/runtime-url",
                    port=port1,
                    token=tok1,
                    payload={"tunnel_status": "starting", "tunnel_detail": "Starting cloudflared quick tunnel..."},
                )
                self.assertEqual(st_s, 200)
                self.assertEqual(d_s["tunnel_status"], "starting")
                self.assertEqual(d_s["tunnel_detail"], "Starting cloudflared quick tunnel...")
                st_ov_s, hdr_s, ov_s = _run_req(app1, "GET", "/_local/api/overview", port=port1)
                self.assertEqual(st_ov_s, 200)
                self.assertEqual(ov_s["tunnel_status"], "starting")
                self.assertEqual(ov_s["tunnel_detail"], "Starting cloudflared quick tunnel...")
                self.assertNotEqual(hdr_s.get("etag", ""), etag_init)

                # Multi-app isolation: app2 unaffected
                _, _, ov2 = _run_req(app2, "GET", "/_local/api/overview", port=port2)
                self.assertEqual(ov2["tunnel_status"], "local_only")
                self.assertEqual(ov2["tunnel_detail"], "")

                # 3. Transition -> ready with ephemeral URL (persist=False -> gateway.env untouched)
                st_r, _, d_r = _run_req(
                    app1,
                    "POST",
                    "/_local/api/runtime-url",
                    port=port1,
                    token=tok1,
                    payload={
                        "public_url": "https://p0-demo.trycloudflare.com",
                        "persist": False,
                        "tunnel_status": "ready",
                        "tunnel_detail": "",
                    },
                )
                self.assertEqual(st_r, 200)
                self.assertEqual(d_r["tunnel_status"], "ready")
                self.assertEqual(d_r["mcp_url"], "https://p0-demo.trycloudflare.com/mcp")
                _, _, ov_r = _run_req(app1, "GET", "/_local/api/overview", port=port1)
                self.assertEqual(ov_r["tunnel_status"], "ready")
                self.assertEqual(ov_r["tunnel_detail"], "")
                env_txt = app1.state.ctx.env_file.read_text(encoding="utf-8") if app1.state.ctx.env_file.is_file() else ""
                self.assertNotIn("trycloudflare.com", env_txt)

                # 4. Transition -> error with secret redaction
                leaked_secret_detail = f"tunnel failed with Bearer {tok1}"
                st_e, _, _ = _run_req(
                    app1,
                    "POST",
                    "/_local/api/runtime-url",
                    port=port1,
                    token=tok1,
                    payload={"tunnel_status": "error", "tunnel_detail": leaked_secret_detail},
                )
                self.assertEqual(st_e, 200)
                _, _, ov_e = _run_req(app1, "GET", "/_local/api/overview", port=port1)
                self.assertEqual(ov_e["tunnel_status"], "error")
                self.assertNotIn(tok1, ov_e["tunnel_detail"])

                # 5. Contradictory ready without HTTPS URL falls back to local_only
                st_contra, _, d_contra = _run_req(
                    app1,
                    "POST",
                    "/_local/api/runtime-url",
                    port=port1,
                    token=tok1,
                    payload={"public_url": "", "persist": False, "tunnel_status": "ready"},
                )
                self.assertEqual(st_contra, 200)
                self.assertEqual(d_contra["tunnel_status"], "local_only")

                # 6. User sets custom HTTPS Public URL via /_local/api/config -> resets error -> ready
                _run_req(
                    app1,
                    "POST",
                    "/_local/api/runtime-url",
                    port=port1,
                    token=tok1,
                    payload={"tunnel_status": "error", "tunnel_detail": "cloudflared timed out"},
                )
                st_cfg, _, d_cfg = _run_req(
                    app1,
                    "POST",
                    "/_local/api/config",
                    port=port1,
                    headers=ui_hdrs1,
                    payload={"public_url": "https://mcp.custom.example"},
                )
                self.assertEqual(st_cfg, 200, d_cfg)
                self.assertEqual(d_cfg["tunnel_status"], "ready")
                self.assertEqual(d_cfg["tunnel_detail"], "")
                _, _, ov_cfg = _run_req(app1, "GET", "/_local/api/overview", port=port1)
                self.assertEqual(ov_cfg["tunnel_status"], "ready")
                self.assertEqual(ov_cfg["tunnel_detail"], "")

                # Clearing public_url via /_local/api/config -> local_only
                st_clr, _, d_clr = _run_req(
                    app1,
                    "POST",
                    "/_local/api/config",
                    port=port1,
                    headers=ui_hdrs1,
                    payload={"public_url": ""},
                )
                self.assertEqual(st_clr, 200, d_clr)
                self.assertEqual(d_clr["tunnel_status"], "local_only")
            finally:
                _close_ctx(app1)
                _close_ctx(app2)

    def test_cli_boot_tunnel_with_status_transitions(self) -> None:
        tok = "clitok_" + secrets.token_hex(16)
        with tempfile.TemporaryDirectory(prefix="gb_p0_boot_") as td:
            env_file = Path(td) / "gateway.env"
            env_file.write_text("", encoding="utf-8")

            # 1. cloudflared quick tunnel: starting -> ready (persist=False)
            calls: list[dict[str, Any]] = []

            def _record_sync(
                port: int,
                token: str,
                public_url: str | None = None,
                *,
                persist: bool = False,
                tunnel_status: str | None = None,
                tunnel_detail: str = "",
            ) -> bool:
                calls.append(
                    {
                        "public_url": public_url,
                        "persist": persist,
                        "tunnel_status": tunnel_status,
                        "tunnel_detail": tunnel_detail,
                    }
                )
                return True

            def _fake_start_quick(mode: str, port: int, *, tunnel_protocol: str = "http2", status_out: dict[str, str] | None = None):
                if status_out is not None:
                    status_out["reason"] = "ok"
                    status_out["detail"] = ""
                return "https://fast-demo.trycloudflare.com", None

            with (
                mock.patch.object(cli.shutil, "which", side_effect=lambda b: "/usr/bin/cloudflared" if b == "cloudflared" else None),
                mock.patch.object(cli, "_sync_runtime_public_url", side_effect=_record_sync),
                mock.patch.object(cli, "_start_tunnel", side_effect=_fake_start_quick),
            ):
                pub, _proc, st, det = cli._boot_tunnel_with_status(
                    port=8787,
                    token=tok,
                    env_file=env_file,
                    env_map={},
                    requested_tunnel="auto",
                    tunnel_mode="quick",
                    configured_public_url="",
                    validated_public_url="",
                    tunnel_protocol="http2",
                )
            self.assertEqual((pub, st, det), ("https://fast-demo.trycloudflare.com", "ready", ""))
            self.assertEqual([c["tunnel_status"] for c in calls], ["starting", "ready"])
            self.assertIs(calls[-1]["persist"], False)

            # 2. cloudflared quick tunnel timeout: starting -> error
            calls.clear()

            def _fake_start_timeout(mode: str, port: int, *, tunnel_protocol: str = "http2", status_out: dict[str, str] | None = None):
                if status_out is not None:
                    status_out["reason"] = "timeout"
                    status_out["detail"] = "Timed out waiting for trycloudflare.com URL."
                return "", None

            with (
                mock.patch.object(cli.shutil, "which", side_effect=lambda b: "/usr/bin/cloudflared" if b == "cloudflared" else None),
                mock.patch.object(cli, "_sync_runtime_public_url", side_effect=_record_sync),
                mock.patch.object(cli, "_start_tunnel", side_effect=_fake_start_timeout),
            ):
                pub, _proc, st, det = cli._boot_tunnel_with_status(
                    port=8787,
                    token=tok,
                    env_file=env_file,
                    env_map={},
                    requested_tunnel="auto",
                    tunnel_mode="quick",
                    configured_public_url="",
                    validated_public_url="",
                    tunnel_protocol="http2",
                )
            self.assertEqual(pub, "")
            self.assertEqual(st, "error")
            self.assertIn("Timed out", det)
            self.assertEqual([c["tunnel_status"] for c in calls], ["starting", "error"])

            # 3. Tailscale Funnel success: starting -> ready (persist=True)
            calls.clear()

            def _fake_start_funnel(mode: str, port: int, *, tunnel_protocol: str = "http2", status_out: dict[str, str] | None = None):
                if status_out is not None:
                    status_out["reason"] = "ok"
                    status_out["detail"] = ""
                return "https://box.tail123.ts.net", None

            with (
                mock.patch.object(cli.shutil, "which", side_effect=lambda b: "/usr/bin/tailscale" if b == "tailscale" else None),
                mock.patch.object(cli, "_sync_runtime_public_url", side_effect=_record_sync),
                mock.patch.object(cli, "_start_tunnel", side_effect=_fake_start_funnel),
            ):
                pub, _proc, st, _det = cli._boot_tunnel_with_status(
                    port=8787,
                    token=tok,
                    env_file=env_file,
                    env_map={},
                    requested_tunnel="auto",
                    tunnel_mode="funnel",
                    configured_public_url="",
                    validated_public_url="",
                    tunnel_protocol="http2",
                )
            self.assertEqual((pub, st), ("https://box.tail123.ts.net", "ready"))
            self.assertEqual([c["tunnel_status"] for c in calls], ["starting", "ready"])
            self.assertIs(calls[-1]["persist"], True)

            # 4. --tunnel auto with neither cloudflared nor tailscale -> local_only
            calls.clear()
            with (
                mock.patch.object(cli.shutil, "which", return_value=None),
                mock.patch.object(cli, "_sync_runtime_public_url", side_effect=_record_sync),
            ):
                pub, _proc, st, det = cli._boot_tunnel_with_status(
                    port=8787,
                    token=tok,
                    env_file=env_file,
                    env_map={},
                    requested_tunnel="auto",
                    tunnel_mode="none",
                    configured_public_url="",
                    validated_public_url="",
                    tunnel_protocol="http2",
                )
            self.assertEqual((pub, st), ("", "local_only"))
            self.assertIn("cloudflared", det)
            self.assertEqual([c["tunnel_status"] for c in calls], ["local_only"])

            # 5. --tunnel none without --public-url (clears stale ephemeral URL in memory) -> local_only
            calls.clear()
            with mock.patch.object(cli, "_sync_runtime_public_url", side_effect=_record_sync):
                pub, _proc, st, det = cli._boot_tunnel_with_status(
                    port=8787,
                    token=tok,
                    env_file=env_file,
                    env_map={"TASK_GATEWAY_PUBLIC_URL": "https://stale.trycloudflare.com"},
                    requested_tunnel="none",
                    tunnel_mode="none",
                    configured_public_url="",
                    validated_public_url="",
                    tunnel_protocol="http2",
                )
            self.assertEqual((pub, st, det), ("", "local_only", ""))
            self.assertEqual(calls, [{"public_url": "", "persist": False, "tunnel_status": "local_only", "tunnel_detail": ""}])

            # 6. --public-url https://mcp.example.com with tunnel_mode=none -> ready
            calls.clear()
            with mock.patch.object(cli, "_sync_runtime_public_url", side_effect=_record_sync):
                pub, _proc, st, det = cli._boot_tunnel_with_status(
                    port=8787,
                    token=tok,
                    env_file=env_file,
                    env_map={},
                    requested_tunnel="auto",
                    tunnel_mode="none",
                    configured_public_url="https://mcp.example.com",
                    validated_public_url="https://mcp.example.com",
                    tunnel_protocol="http2",
                )
            self.assertEqual((pub, st, det), ("https://mcp.example.com", "ready", ""))
            self.assertEqual([c["tunnel_status"] for c in calls], ["ready"])


class TestNextStepsFooterP0(unittest.TestCase):
    EXPECTED_LINE = "Open /ui -> Generate 2-Min Pairing Code -> open a new chat and mention @Gembridge"

    def test_print_next_steps_footer_is_two_lines(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli._print_next_steps_footer()
        lines = buf.getvalue().splitlines()
        self.assertEqual(len(lines), 2, f"Expected exactly 2 lines, got {lines!r}")
        self.assertIn(self.EXPECTED_LINE, buf.getvalue())

    def test_post_onboarding_and_normal_startup_print_footer(self) -> None:
        parser = cli._build_parser()
        tok = "footertok_" + secrets.token_hex(24)

        class _FakeGwProc:
            pid = 51515

            def poll(self) -> None:
                return None

        # 1. Post-onboarding transition inside Setup Wizard prints LIVE + 2-line footer
        with tempfile.TemporaryDirectory(prefix="gb_p0_post_") as td:
            home = Path(td) / "home"
            ws = Path(td) / "ws"
            ws.mkdir()
            args = parser.parse_args(["up", "--home", str(home), "--port", "18948", "--no-open", "--tunnel", "none"])

            class _StopOnSecondSleep:
                def __init__(self) -> None:
                    self._n = 0
                    self._set = False

                def is_set(self) -> bool:
                    return self._set

                def set(self) -> None:
                    self._set = True

            evt = _StopOnSecondSleep()

            def _fake_sleep(_s: float) -> None:
                evt._n += 1
                if evt._n >= 1:
                    evt.set()

            def _fake_overview(_port: int) -> dict[str, Any]:
                # Simulate user completing setup in /ui (writes gateway.env)
                (home / "gateway.env").write_text(
                    f"TASK_GATEWAY_TOKEN={tok}\nTASK_GATEWAY_WORKSPACE_ROOT={ws}\n",
                    encoding="utf-8",
                )
                return {
                    "ok": True,
                    "setup_required": False,
                    "workspace_root": str(ws),
                    "security_profile": "power",
                    "mcp_tools_count": 20,
                }

            sync_calls: list[str | None] = []
            buf = io.StringIO()
            with (
                mock.patch.object(cli, "_probe_port_state", return_value="free"),
                mock.patch.object(cli.subprocess, "Popen", return_value=_FakeGwProc()),
                mock.patch.object(cli, "_wait_health", return_value=True),
                mock.patch.object(cli, "_kill_tree"),
                mock.patch.object(cli.threading, "Event", return_value=evt),
                mock.patch.object(cli.time, "sleep", side_effect=_fake_sleep),
                mock.patch.object(cli, "_fetch_local_overview", side_effect=_fake_overview),
                mock.patch.object(
                    cli,
                    "_sync_runtime_public_url",
                    side_effect=lambda *a, **kw: sync_calls.append(kw.get("tunnel_status")) or True,
                ),
                contextlib.redirect_stdout(buf),
            ):
                rc = cli._run_up(args)
            out = buf.getvalue()
            self.assertEqual(rc, 0)
            self.assertIn("First-Run Setup Wizard", out)
            self.assertIn("is LIVE", out)
            self.assertIn(self.EXPECTED_LINE, out)
            self.assertEqual(sync_calls, ["local_only"])

        # 2. Normal startup (--exit-after-ready) prints LIVE + 2-line footer
        with tempfile.TemporaryDirectory(prefix="gb_p0_norm_") as td:
            home = Path(td) / "home"
            ws = Path(td) / "ws"
            home.mkdir()
            ws.mkdir()
            (home / "gateway.env").write_text(
                f"TASK_GATEWAY_TOKEN={tok}\nTASK_GATEWAY_WORKSPACE_ROOT={ws}\nTASK_GATEWAY_PORT=18949\n",
                encoding="utf-8",
            )
            args = parser.parse_args(
                ["up", "--home", str(home), "--workspace", str(ws), "--port", "18949", "--tunnel", "none", "--exit-after-ready"]
            )
            buf = io.StringIO()
            with (
                mock.patch.object(cli, "_probe_port_state", return_value="free"),
                mock.patch.object(cli.subprocess, "Popen", return_value=_FakeGwProc()),
                mock.patch.object(cli, "_wait_health", return_value=True),
                mock.patch.object(cli, "_kill_tree"),
                mock.patch.object(cli, "_sync_runtime_public_url", return_value=True),
                contextlib.redirect_stdout(buf),
            ):
                rc = cli._run_up(args)
            out = buf.getvalue()
            self.assertEqual(rc, 0)
            self.assertIn("is LIVE", out)
            self.assertIn(self.EXPECTED_LINE, out)


if __name__ == "__main__":
    unittest.main()
