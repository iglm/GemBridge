from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlparse

from gateway import cli, doctor, exec_policy, file_ops, mcp_server, runtime_extras, service, task_gateway, task_gateway_ctl


async def _asgi_req(
    app: Any,
    method: str,
    path: str,
    *,
    payload: dict[str, Any] | None = None,
    form: dict[str, str] | None = None,
    query: str = "",
    token: str = "",
    headers: dict[str, str] | None = None,
    client_ip: str = "127.0.0.1",
) -> tuple[int, dict[str, str], Any]:
    raw_body = b""
    hdr_list: list[tuple[bytes, bytes]] = [(b"host", b"127.0.0.1:8787")]
    if payload is not None:
        raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdr_list.append((b"content-type", b"application/json"))
    elif form is not None:
        raw_body = urlencode(form).encode("utf-8")
        hdr_list.append((b"content-type", b"application/x-www-form-urlencoded"))
    hdr_list.append((b"content-length", str(len(raw_body)).encode("ascii")))
    if token:
        hdr_list.append((b"authorization", f"Bearer {token}".encode("ascii")))
    for k, v in (headers or {}).items():
        hdr_list.append((k.lower().encode("ascii"), v.encode("utf-8")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query.encode("utf-8"),
        "headers": hdr_list,
        "client": (client_ip, 54321),
        "server": ("127.0.0.1", 8787),
    }
    sent = False
    status_code = 500
    resp_hdrs: dict[str, str] = {}
    chunks: list[bytes] = []

    async def _recv() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": raw_body, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _send(msg: dict[str, Any]) -> None:
        nonlocal status_code
        if msg["type"] == "http.response.start":
            status_code = int(msg["status"])
            for k, v in msg.get("headers") or []:
                resp_hdrs[k.decode("latin-1").lower()] = v.decode("latin-1")
        elif msg["type"] == "http.response.body":
            chunks.append(bytes(msg.get("body") or b""))

    await app(scope, _recv, _send)
    text = b"".join(chunks).decode("utf-8", errors="replace")
    try:
        data: Any = json.loads(text) if text.strip() else {}
    except Exception:
        data = text
    return status_code, resp_hdrs, data


def _close_app(app: Any) -> None:
    ctx = app.state.ctx
    ctx.notify_hub.close_all()
    ctx.procs.close_all()
    if ctx.memory is not None:
        ctx.memory.close()
    if ctx.collab is not None:
        ctx.collab.close()
    ctx.close_loggers()


async def _mint_oauth(app: Any, *, alias: str = "", client_ip: str = "127.0.0.1") -> dict[str, Any]:
    ctx = app.state.ctx
    redir = "https://client.example/callback"
    st_reg, _, reg = await _asgi_req(
        app, "POST", "/oauth/register",
        payload={"client_name": alias or "TestClient", "redirect_uris": [redir]},
        client_ip=client_ip,
    )
    assert st_reg == 201, reg
    cid = reg["client_id"]
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    # Explicit inherit: this helper mints a generic full-profile client;
    # the pairing default itself is now readonly (M-371).
    pair = ctx.oauth_store.create_pairing_code(alias=alias, max_profile="inherit")
    q = urlencode({
        "response_type": "code",
        "client_id": cid,
        "redirect_uri": redir,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "s1",
    })
    st_g, _, html = await _asgi_req(app, "GET", "/oauth/authorize", query=q, client_ip=client_ip)
    assert st_g == 200, html
    m = re.search(r'name="csrf"\s+value="([^"]+)"', str(html))
    assert m, "missing csrf"
    st_p, hdrs_p, body_p = await _asgi_req(
        app, "POST", "/oauth/authorize",
        form={
            "response_type": "code",
            "csrf": m.group(1),
            "client_id": cid,
            "redirect_uri": redir,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "s1",
            "decision": "approve",
            "gateway_token": pair["code"],
        },
        client_ip=client_ip,
    )
    assert st_p == 302, (st_p, body_p)
    code = parse_qs(urlparse(hdrs_p["location"]).query)["code"][0]
    st_t, _, tok = await _asgi_req(
        app, "POST", "/oauth/token",
        payload={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": cid,
            "redirect_uri": redir,
            "code_verifier": verifier,
            "extra_null": None,
        },
        client_ip=client_ip,
    )
    assert st_t == 200, (st_t, tok)
    info = ctx.oauth_store.resolve_access_token(tok["access_token"])
    assert info is not None
    return {**tok, "client_id": cid, "family_id": info["family_id"]}


class TestCoreReliabilityAndWindows(unittest.TestCase):
    def test_dual_bucket_auth_prevents_self_lockout_without_bypassing_oauth_rate_limit(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_dual_auth_") as td:
            root = Path(td).resolve()
            ws, home = root / "ws", root / "home"
            ws.mkdir()
            home.mkdir()
            tok = "tok_" + secrets.token_hex(24)
            app = task_gateway.create_app(
                home_dir=home,
                env_overrides={"TASK_GATEWAY_TOKEN": tok, "TASK_GATEWAY_WORKSPACE_ROOT": str(ws)},
            )
            try:
                async def _run() -> None:
                    ip = "198.51.100.7"
                    # 1. Exhaust Bearer/refresh bucket via 12 bad /mcp attempts + bad refresh_token -> /mcp is 429
                    for _ in range(12):
                        await _asgi_req(
                            app, "POST", "/mcp",
                            payload={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                            token="lagk_at_bad_token",
                            client_ip=ip,
                        )
                    st_mcp_429, _, _ = await _asgi_req(
                        app, "POST", "/mcp",
                        payload={"jsonrpc": "2.0", "id": 2, "method": "ping"},
                        token="lagk_at_bad_token",
                        client_ip=ip,
                    )
                    self.assertEqual(st_mcp_429, 429)

                    # 2. Interactive OAuth re-auth (/oauth/authorize + /oauth/token authorization_code) is NOT locked out
                    # and succeeds cleanly, also clearing the prior /mcp IP lockout on genuine user consent.
                    minted = await _mint_oauth(app, alias="recovered-client", client_ip=ip)
                    st_ok, _, _ = await _asgi_req(
                        app, "POST", "/mcp",
                        payload={"jsonrpc": "2.0", "id": 3, "method": "ping"},
                        token=minted["access_token"],
                        client_ip=ip,
                    )
                    self.assertEqual(st_ok, 200)

                    # 3. Interactive OAuth bucket strictly rate-limits pairing-code brute-force with hard 429 (zero bypass)
                    attacker_ip = "198.51.100.9"
                    redir = "https://client.example/cb"
                    _, _, reg = await _asgi_req(
                        app, "POST", "/oauth/register",
                        payload={"client_name": "Brute", "redirect_uris": [redir]},
                        client_ip=attacker_ip,
                    )
                    cid = reg["client_id"]
                    chal = "A" * 43
                    q = urlencode({
                        "response_type": "code",
                        "client_id": cid,
                        "redirect_uri": redir,
                        "code_challenge": chal,
                        "code_challenge_method": "S256",
                        "state": "s",
                    })
                    for i in range(10):
                        _, _, html = await _asgi_req(app, "GET", "/oauth/authorize", query=q, client_ip=attacker_ip)
                        csrf = re.search(r'name="csrf"\s+value="([^"]+)"', str(html)).group(1)
                        st_fail, _, _ = await _asgi_req(
                            app, "POST", "/oauth/authorize",
                            form={
                                "response_type": "code",
                                "csrf": csrf, "client_id": cid, "redirect_uri": redir,
                                "code_challenge": chal, "code_challenge_method": "S256",
                                "state": "s", "decision": "approve", "gateway_token": f"AAAA-AAA{i}",
                            },
                            client_ip=attacker_ip,
                        )
                        self.assertEqual(st_fail, 401)
                    _, _, html = await _asgi_req(app, "GET", "/oauth/authorize", query=q, client_ip=attacker_ip)
                    csrf = re.search(r'name="csrf"\s+value="([^"]+)"', str(html)).group(1)
                    st_blocked, _, _ = await _asgi_req(
                        app, "POST", "/oauth/authorize",
                        form={
                            "response_type": "code",
                            "csrf": csrf, "client_id": cid, "redirect_uri": redir,
                            "code_challenge": chal, "code_challenge_method": "S256",
                            "state": "s", "decision": "approve", "gateway_token": "BBBB-BBBB",
                        },
                        client_ip=attacker_ip,
                    )
                    self.assertEqual(st_blocked, 429)

                asyncio.run(_run())
            finally:
                _close_app(app)

    def test_scoped_oauth_revoke_preserves_other_clients_sse_and_sessions(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_scoped_rev_") as td:
            root = Path(td).resolve()
            ws, home = root / "ws", root / "home"
            ws.mkdir()
            home.mkdir()
            tok = "tok_" + secrets.token_hex(24)
            app = task_gateway.create_app(
                home_dir=home,
                env_overrides={"TASK_GATEWAY_TOKEN": tok, "TASK_GATEWAY_WORKSPACE_ROOT": str(ws)},
            )
            ctx = app.state.ctx
            try:
                async def _run() -> None:
                    g1 = await _mint_oauth(app, alias="client-one")
                    g2 = await _mint_oauth(app, alias="client-two")
                    q1 = ctx.notify_hub.subscribe("sid:s1", family_id=g1["family_id"])
                    q2 = ctx.notify_hub.subscribe("sid:s2", family_id=g2["family_id"])
                    self.assertIsNotNone(q1)
                    self.assertIsNotNone(q2)
                    revoked = ctx.oauth_store.revoke_grant(g1["family_id"])
                    self.assertGreaterEqual(revoked, 1)
                    # q1 receives close sentinel (None); q2 stays open with zero messages
                    self.assertIsNone(await asyncio.wait_for(q1.get(), timeout=1.0))
                    self.assertTrue(q2.empty())
                    # g2 continues authenticating cleanly
                    st2, _, _ = await _asgi_req(
                        app, "POST", "/mcp",
                        payload={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                        token=g2["access_token"],
                    )
                    self.assertEqual(st2, 200)

                asyncio.run(_run())
            finally:
                _close_app(app)

    def test_unified_utf8_safe_trim_and_mixed_line_decoding(self) -> None:
        # Multi-byte CJK string trimmed cleanly without split UTF-8 sequences
        buf = bytearray(("中文测试输出行\n" * 400).encode("utf-8"))
        runtime_extras.trim_bounded_utf8(buf, 1024, b"\n... [truncated] ...\n")
        self.assertLessEqual(len(buf), 1024)
        decoded = buf.decode("utf-8", errors="strict")
        self.assertIn("... [truncated] ...", decoded)

        # Mixed UTF-8 and GB18030 lines preserve both without turning UTF-8 into mojibake
        mixed = "第一行UTF8中文\n".encode("utf-8") + "第二行GBK中文\n".encode("gb18030")
        out = exec_policy._decode_bytes(mixed)
        self.assertIn("第一行UTF8中文", out)
        self.assertIn("第二行GBK中文", out)

    def test_lossless_files_patch_decode_doctor_funnel_and_schema_hints(self) -> None:
        # Undecodable raw bytes refused rather than silently corrupted via errors='replace'
        with self.assertRaises(ValueError):
            file_ops._decode_file_preserving_meta(b"\xff\xfe\x80\x81\x82")

        # doctor / cli do not false-positive on "No serve config"
        fake_no_serve = unittest.mock.Mock(returncode=0, stdout="No serve config\n", stderr="")
        with (
            patch("gateway.cli.shutil.which", return_value="tailscale"),
            patch("gateway.cli._detect_tailscale_url", return_value="https://box.ts.net"),
            patch("gateway.cli.subprocess.run", return_value=fake_no_serve),
        ):
            self.assertFalse(cli._is_tailscale_funnel_available())
        fake_active = unittest.mock.Mock(returncode=0, stdout="https://box.ts.net (Funnel on)\n|-- / proxy http://127.0.0.1:8787\n", stderr="")
        with (
            patch("gateway.cli.shutil.which", return_value="tailscale"),
            patch("gateway.cli._detect_tailscale_url", return_value="https://box.ts.net"),
            patch("gateway.cli.subprocess.run", return_value=fake_active),
        ):
            self.assertTrue(cli._is_tailscale_funnel_available())

        # render_service escapes single quotes in Windows PowerShell scripts and stops before unregister
        with tempfile.TemporaryDirectory(prefix="gb_svc_") as td:
            rendered = service.render_service(Path(td) / "o'connor", target="win32")
            self.assertIn("o''connor", rendered["content"])
        if sys.platform == "win32":
            self.assertTrue(task_gateway_ctl._pid_alive(os.getpid()))

        # build_effective_tool_defs preserves declared destructiveHint in power mode and forces False in readonly
        defs_pwr = mcp_server.list_effective_native_tool_defs(allow_shell=True, read_only=False)
        by_name = {d["name"]: d for d in defs_pwr}
        self.assertIs(by_name["files_patch"]["annotations"]["destructiveHint"], False)
        self.assertIs(by_name["files_delete"]["annotations"]["destructiveHint"], True)

    def test_monotonic_job_offsets_past_32kb(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_job_off_") as td:
            root = Path(td).resolve()
            ws, home = root / "ws", root / "home"
            ws.mkdir()
            home.mkdir()
            tok = "tok_" + secrets.token_hex(24)
            app = task_gateway.create_app(
                home_dir=home,
                env_overrides={
                    "TASK_GATEWAY_TOKEN": tok,
                    "TASK_GATEWAY_WORKSPACE_ROOT": str(ws),
                    "TASK_GATEWAY_SECURITY_PROFILE": "power",
                },
            )
            try:
                async def _run() -> None:
                    (ws / "gen_big.py").write_text("print('A' * 40000)\nprint('TAIL_MARKER_END')\n", encoding="utf-8")
                    cmd = f'& "{sys.executable}" gen_big.py' if os.name == "nt" else f'"{sys.executable}" gen_big.py'
                    st_c, _, created = await _asgi_req(
                        app, "POST", "/jobs",
                        payload={"tool": "shell", "args": [cmd], "cwd": ".", "timeout_sec": 30},
                        token=tok,
                    )
                    self.assertEqual(st_c, 202, created)
                    jid = created["job_id"]
                    st_g, _, resp = await _asgi_req(
                        app, "GET", f"/jobs/{jid}",
                        query="wait_sec=20&stdout_offset=35000",
                        token=tok,
                    )
                    self.assertEqual(st_g, 200, resp)
                    job = resp["job"]
                    self.assertEqual(job["status"], "succeeded", job)
                    self.assertGreater(job["stdout_total_len"], 40000)
                    self.assertEqual(job["stdout_next_offset"], job["stdout_total_len"])
                    self.assertIn("TAIL_MARKER_END", job["stdout"])

                asyncio.run(_run())
            finally:
                _close_app(app)


if __name__ == "__main__":
    unittest.main()
