"""Tests for Issue #40: Gemini Web multi-text content[] coalescing & OAuth session identity propagation."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import secrets
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse

from gateway import mcp_hub, mcp_server, oauth_server, security
from gateway.mcp import dispatch as mcp_dispatch


def _pkce_pair() -> tuple[str, str]:
    verifier = "v_" + secrets.token_urlsafe(36)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    return verifier, challenge


async def _asgi_req(
    app: Starlette,
    method: str,
    path: str,
    *,
    payload: Any = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b""
    raw_headers: list[tuple[bytes, bytes]] = [(b"host", b"127.0.0.1:8787")]
    if payload is not None:
        raw_headers.append((b"content-type", b"application/json"))
        raw_headers.append((b"content-length", str(len(body)).encode("ascii")))
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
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

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await resp_done.wait()
        return {"type": "http.disconnect"}

    status = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(msg: dict[str, Any]) -> None:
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
    raw = b"".join(chunks).decode("utf-8", errors="replace")
    try:
        parsed: Any = json.loads(raw) if raw.strip() else {}
    except Exception:
        parsed = raw
    return status, resp_headers, parsed


class _StubHub:
    """Minimal Hub double returning caller-supplied bridged tool results."""

    def __init__(self, result: dict[str, Any]) -> None:
        self.result = result

    def is_bridged_tool_readonly(self, name: str, arguments: dict[str, Any] | None = None) -> bool:
        return name == "hub__demo_tool"

    def handle_meta_or_bridged_call(
        self,
        name: str,
        args: dict[str, Any],
        *,
        read_only: bool = False,
        writes_paused: bool = False,
    ) -> tuple[bool, dict[str, Any]]:
        if name == "hub__demo_tool":
            return True, dict(self.result)
        return False, {}


def _mint_oauth_token(
    store: oauth_server.OAuthStore,
    *,
    client_name: str,
    redirect_uri: str,
    alias: str = "",
) -> dict[str, Any]:
    reg = store.register_client(client_name, [redirect_uri])
    client_id = str(reg["client_id"])
    verifier, challenge = _pkce_pair()
    code = store.create_code(
        client_id=client_id,
        redirect_uri=redirect_uri,
        code_challenge=challenge,
        resource="",
        scope="mcp:tools",
        alias=alias,
    )
    tok = store.exchange_code(
        code=code,
        client_id=client_id,
        redirect_uri=redirect_uri,
        code_verifier=verifier,
    )
    assert tok is not None
    info = store.resolve_access_token(tok["access_token"])
    assert info is not None
    return {
        "client_id": client_id,
        "access_token": tok["access_token"],
        "refresh_token": tok["refresh_token"],
        "family_id": info["family_id"],
        "info": info,
    }


def _build_test_app(
    *,
    store: oauth_server.OAuthStore,
    workspace_root: Path,
    api_token: str,
    hub: Any,
    on_tool_result: Any = None,
    observed_states: list[dict[str, Any]] | None = None,
) -> Starlette:
    def _check_auth(req: Request) -> tuple[bool, JSONResponse | None]:
        auth = (req.headers.get("authorization") or "").strip()
        if not auth.lower().startswith("bearer "):
            return False, JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
        tok = auth[7:].strip()
        ip = req.client.host if req.client else "127.0.0.1"
        if tok == api_token:
            req.state.caller_identity = security._build_static_bearer_identity(req, ip)
            return True, None
        info = store.resolve_access_token(tok)
        if info:
            req.state.caller_identity = security._identity_from_oauth_info(info)
            return True, None
        return False, JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)

    async def _probe_handler(req: Request) -> JSONResponse:
        if observed_states is not None:
            observed_states.append(
                {
                    "author": getattr(getattr(req.state, "caller_identity", None), "author", None),
                    "mcp_session_client_name": getattr(req.state, "mcp_session_client_name", None),
                }
            )
        return JSONResponse({"ok": True, "probe": True})

    routes = mcp_server.build_mcp_and_oauth_routes(
        oauth_store=store,
        workspace_root=workspace_root,
        public_url_configured="https://gw.example",
        bind_port=8787,
        trusted_proxy_hops=1,
        api_token=api_token,
        check_auth=_check_auth,
        record_auth_failure=lambda _ip: None,
        is_ip_rate_limited=lambda _ip: False,
        client_ip=lambda req: req.client.host if req.client else "127.0.0.1",
        audit_event=lambda *_a, **_kw: None,
        max_body_bytes=2 * 1024 * 1024,
        handlers={"spec": _probe_handler},
        mcp_hub=hub,
        on_tool_result=on_tool_result,
    )
    return Starlette(routes=routes)


class TestIssue40TextCoalesce(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="gb_issue40_")
        self.root = Path(self._td.name)
        self.db_path = self.root / "oauth.db"
        self.api_token = "tok_" + secrets.token_hex(24)
        self.store = oauth_server.OAuthStore(self.db_path, self.api_token)

    def tearDown(self) -> None:
        self.store.close()
        self._td.cleanup()

    def _call_bridged(
        self,
        app: Starlette,
        *,
        token: str,
        path: str = "/mcp",
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        req_hdrs = {"Authorization": f"Bearer {token}"}
        if headers:
            req_hdrs.update(headers)
        st, _, data = asyncio.run(
            _asgi_req(
                app,
                "POST",
                path,
                payload={
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {"name": "hub__demo_tool", "arguments": {}},
                },
                headers=req_hdrs,
            )
        )
        self.assertEqual(st, 200, data)
        return data["result"]

    def test_01_oauth_gemini_web_persists_across_alias_rename_and_cold_restart(self) -> None:
        grant = _mint_oauth_token(
            self.store,
            client_name="Gemini Web",
            redirect_uri="https://oauth-redirect.googleusercontent.com/r/demo_connector",
        )
        # User renames OAuth grant alias to a generic label like "pro1"
        renamed = self.store.set_grant_alias(grant["family_id"], "pro1")
        self.assertEqual(renamed["alias"], "pro1")
        self.assertEqual(renamed["client_name"], "Gemini Web")
        self.assertEqual(renamed["redirect_host"], "oauth-redirect.googleusercontent.com")

        info = self.store.resolve_access_token(grant["access_token"])
        self.assertIsNotNone(info)
        assert info is not None
        self.assertEqual(info["alias"], "pro1")
        self.assertEqual(info["client_name"], "Gemini Web")
        self.assertEqual(info["redirect_host"], "oauth-redirect.googleusercontent.com")

        ident = security._identity_from_oauth_info(info)
        self.assertEqual(ident.author, "pro1")
        self.assertEqual(ident.client_name, "Gemini Web")
        self.assertEqual(ident.redirect_host, "oauth-redirect.googleusercontent.com")

        # Cold restart: fresh OAuthStore + fresh Starlette app, NO `initialize` call at all
        self.store.close()
        cold_store = oauth_server.OAuthStore(self.db_path, self.api_token)
        try:
            hub = _StubHub(
                {
                    "content": [
                        {"type": "text", "text": "Primary snapshot data"},
                        {"type": "text", "text": "Saved screenshot to /tmp/a.png"},
                    ],
                    "isError": False,
                }
            )
            app = _build_test_app(store=cold_store, workspace_root=self.root, api_token=self.api_token, hub=hub)
            with mock.patch.dict(os.environ, {"TASK_GATEWAY_MCP_COALESCE_TEXT_BLOCKS": "auto"}):
                res = self._call_bridged(app, token=grant["access_token"])
            self.assertEqual(
                res["content"],
                [{"type": "text", "text": "Primary snapshot data\n\nSaved screenshot to /tmp/a.png"}],
            )
        finally:
            cold_store.close()
            self.store = oauth_server.OAuthStore(self.db_path, self.api_token)

    def test_02_oauth_redirect_host_variants_and_fallback_from_client_redirect_uris(self) -> None:
        # 1. Vertex AI Enterprise redirect host with non-Gemini client_name still detects Gemini Web
        ent_grant = _mint_oauth_token(
            self.store,
            client_name="EnterpriseConnector",
            redirect_uri="https://vertexaisearch.cloud.google.com/oauth/callback",
        )
        # 2. Subdomain of gemini.google.com
        sub_grant = _mint_oauth_token(
            self.store,
            client_name="WorkspaceConnector",
            redirect_uri="https://business.gemini.google.com/cb",
        )
        # 3. Spoofed lookalike host must NOT match
        evil_grant = _mint_oauth_token(
            self.store,
            client_name="ThirdPartyClient",
            redirect_uri="https://evil-gemini.google.com.example/cb",
        )
        # 4. Empty oauth_grants.redirect_host falls back to oauth_clients.redirect_uris_json
        fb_grant = _mint_oauth_token(
            self.store,
            client_name="LegacyClient",
            redirect_uri="https://gemini.google.com/oauth/cb",
        )
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            conn.execute("UPDATE oauth_grants SET redirect_host = '' WHERE family_id = ?", (fb_grant["family_id"],))
            conn.commit()
        with self.store._cache_lock:
            self.store._access_cache.clear()
        fb_info = self.store.resolve_access_token(fb_grant["access_token"])
        self.assertIsNotNone(fb_info)
        assert fb_info is not None
        self.assertEqual(fb_info["redirect_host"], "gemini.google.com")

        hub = _StubHub({"content": [{"type": "text", "text": "A"}, {"type": "text", "text": "B"}], "isError": False})
        app = _build_test_app(store=self.store, workspace_root=self.root, api_token=self.api_token, hub=hub)

        with mock.patch.dict(os.environ, {"TASK_GATEWAY_MCP_COALESCE_TEXT_BLOCKS": "auto"}):
            for g in (ent_grant, sub_grant, fb_grant):
                res = self._call_bridged(app, token=g["access_token"])
                self.assertEqual(res["content"], [{"type": "text", "text": "A\n\nB"}])

            evil_res = self._call_bridged(app, token=evil_grant["access_token"])
            self.assertEqual(len(evil_res["content"]), 2)

    def test_03_oauth_post_auth_session_client_info_fix_with_spaces_rotation_batch_and_ro(self) -> None:
        # Generic OAuth client (non-Google host and non-Gemini client_name) so detection
        # relies 100% on MCP `initialize` clientInfo.name propagation across OAuth requests!
        grant = _mint_oauth_token(
            self.store,
            client_name="GenericProxy",
            redirect_uri="https://proxy.example/oauth/cb",
        )
        hub = _StubHub(
            {"content": [{"type": "text", "text": "Block1"}, {"type": "text", "text": "Block2"}], "isError": False}
        )
        observed: list[dict[str, Any]] = []
        app = _build_test_app(
            store=self.store,
            workspace_root=self.root,
            api_token=self.api_token,
            hub=hub,
            observed_states=observed,
        )

        with mock.patch.dict(os.environ, {"TASK_GATEWAY_MCP_COALESCE_TEXT_BLOCKS": "auto"}):
            # Step 1: initialize with spaced clientInfo.name ("Gemini Web")
            st_init, hdrs_init, _ = asyncio.run(
                _asgi_req(
                    app,
                    "POST",
                    "/mcp",
                    payload={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-11-25", "clientInfo": {"name": "  Gemini   Web \n"}},
                    },
                    headers={"Authorization": f"Bearer {grant['access_token']}"},
                )
            )
            self.assertEqual(st_init, 200)
            sid = hdrs_init["mcp-session-id"]

            # Step 2: subsequent tools/call with same OAuth token + Mcp-Session-Id
            # (Before our post-auth attach fix, OAuth sessions missed `oauth:<family_id>`!)
            res_post = self._call_bridged(app, token=grant["access_token"], headers={"Mcp-Session-Id": sid})
            self.assertEqual(res_post["content"], [{"type": "text", "text": "Block1\n\nBlock2"}])

            # Step 3: /mcp/ro endpoint also runs post-auth attach
            res_ro = self._call_bridged(app, token=grant["access_token"], path="/mcp/ro", headers={"Mcp-Session-Id": sid})
            self.assertEqual(res_ro["content"], [{"type": "text", "text": "Block1\n\nBlock2"}])

            # Step 4: after OAuth token rotation (same family_id), session clientInfo STILL attaches!
            rotated = self.store.refresh(refresh_token=grant["refresh_token"], client_id=grant["client_id"])
            self.assertIsNotNone(rotated)
            assert rotated is not None
            res_rot = self._call_bridged(app, token=rotated["access_token"], headers={"Mcp-Session-Id": sid})
            self.assertEqual(res_rot["content"], [{"type": "text", "text": "Block1\n\nBlock2"}])

            # Step 5: author remains strictly gated by _SAFE_CLIENT_HDR_RE (never becomes "Gemini Web")
            st_spec, _, _ = asyncio.run(
                _asgi_req(
                    app,
                    "POST",
                    "/mcp",
                    payload={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "workspace_spec", "arguments": {}},
                    },
                    headers={"Authorization": f"Bearer {rotated['access_token']}", "Mcp-Session-Id": sid},
                )
            )
            self.assertEqual(st_spec, 200)
            self.assertIsNone(observed[-1]["mcp_session_client_name"])

            # Step 6: [initialize, tools/call] JSON-RPC batch in a single HTTP request
            st_batch, _, batch_body = asyncio.run(
                _asgi_req(
                    app,
                    "POST",
                    "/mcp",
                    payload=[
                        {
                            "jsonrpc": "2.0",
                            "id": 100,
                            "method": "initialize",
                            "params": {"protocolVersion": "2025-11-25", "clientInfo": {"name": "Google Gemini"}},
                        },
                        {
                            "jsonrpc": "2.0",
                            "id": 101,
                            "method": "tools/call",
                            "params": {"name": "hub__demo_tool", "arguments": {}},
                        },
                    ],
                    headers={"Authorization": f"Bearer {rotated['access_token']}"},
                )
            )
            self.assertEqual(st_batch, 200)
            self.assertEqual(batch_body[1]["result"]["content"], [{"type": "text", "text": "Block1\n\nBlock2"}])

            # Step 7: DELETE /mcp clears both _session_clients and _session_client_info
            st_del, _, _ = asyncio.run(
                _asgi_req(
                    app,
                    "DELETE",
                    "/mcp",
                    headers={"Authorization": f"Bearer {rotated['access_token']}", "Mcp-Session-Id": sid},
                )
            )
            self.assertEqual(st_del, 200)
            res_after_del = self._call_bridged(app, token=rotated["access_token"], headers={"Mcp-Session-Id": sid})
            self.assertEqual(len(res_after_del["content"]), 2)

            # Step 8: static Bearer with spaced "Gemini Web" coalesces while author stays "local-bearer"
            st_bi, hdrs_bi, _ = asyncio.run(
                _asgi_req(
                    app,
                    "POST",
                    "/mcp",
                    payload={
                        "jsonrpc": "2.0",
                        "id": 200,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-11-25", "clientInfo": {"name": "Gemini Web"}},
                    },
                    headers={"Authorization": f"Bearer {self.api_token}"},
                )
            )
            self.assertEqual(st_bi, 200)
            b_sid = hdrs_bi["mcp-session-id"]
            res_b = self._call_bridged(app, token=self.api_token, headers={"Mcp-Session-Id": b_sid})
            self.assertEqual(res_b["content"], [{"type": "text", "text": "Block1\n\nBlock2"}])
            observed.clear()
            st_bs, _, _ = asyncio.run(
                _asgi_req(
                    app,
                    "POST",
                    "/mcp",
                    payload={
                        "jsonrpc": "2.0",
                        "id": 201,
                        "method": "tools/call",
                        "params": {"name": "workspace_spec", "arguments": {}},
                    },
                    headers={"Authorization": f"Bearer {self.api_token}", "Mcp-Session-Id": b_sid},
                )
            )
            self.assertEqual(st_bs, 200)
            self.assertEqual(observed[-1]["author"], "local-bearer")
            self.assertIsNone(observed[-1]["mcp_session_client_name"])

    def test_04_oauth_safe_client_name_reattaches_and_revoke_purges_session_info(self) -> None:
        grant = _mint_oauth_token(
            self.store,
            client_name="GenericProxy",
            redirect_uri="https://proxy.example/oauth/cb",
        )
        observed: list[dict[str, Any]] = []
        hub = _StubHub({"content": [{"type": "text", "text": "1"}, {"type": "text", "text": "2"}], "isError": False})
        app = _build_test_app(
            store=self.store,
            workspace_root=self.root,
            api_token=self.api_token,
            hub=hub,
            observed_states=observed,
        )

        # Safe clientInfo.name ("cursor-ide") stored under oauth:<family_id> and re-attached post-auth
        st_i, hdrs_i, _ = asyncio.run(
            _asgi_req(
                app,
                "POST",
                "/mcp",
                payload={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-11-25", "clientInfo": {"name": "cursor-ide"}},
                },
                headers={"Authorization": f"Bearer {grant['access_token']}"},
            )
        )
        self.assertEqual(st_i, 200)
        sid = hdrs_i["mcp-session-id"]

        st_call, _, _ = asyncio.run(
            _asgi_req(
                app,
                "POST",
                "/mcp",
                payload={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "workspace_spec", "arguments": {}},
                },
                headers={"Authorization": f"Bearer {grant['access_token']}", "Mcp-Session-Id": sid},
            )
        )
        self.assertEqual(st_call, 200)
        self.assertEqual(observed[-1]["mcp_session_client_name"], "cursor-ide")

        # Also check GET/HEAD /mcp succeeds with post-auth attach
        st_head, _, _ = asyncio.run(
            _asgi_req(
                app,
                "HEAD",
                "/mcp",
                headers={"Authorization": f"Bearer {grant['access_token']}", "Mcp-Session-Id": sid},
            )
        )
        self.assertEqual(st_head, 200)

        # Revoking OAuth grant clears both _session_clients and _session_client_info via on_oauth_revoke
        self.store.revoke_grant(grant["family_id"])
        # Re-check via runtime callback directly on a standalone runtime
        rt = mcp_server.MCPServerRuntime(
            oauth_store=self.store,
            workspace_root=self.root,
            public_url_configured="https://gw.example",
            bind_port=8787,
            trusted_proxy_hops=1,
            api_token=self.api_token,
            check_auth=lambda _r: (True, None),
            record_auth_failure=lambda _ip: None,
            is_ip_rate_limited=lambda _ip: False,
            client_ip=lambda _r: "127.0.0.1",
            audit_event=lambda *_a, **_kw: None,
            max_body_bytes=1024 * 1024,
            handlers={},
        )
        rt._session_clients[("oauth:fam_x", "sid1")] = "cursor-ide"
        rt._session_client_info[("oauth:fam_x", "sid1")] = "Gemini Web"
        rt.on_oauth_revoke("fam_x")
        self.assertNotIn(("oauth:fam_x", "sid1"), rt._session_clients)
        self.assertNotIn(("oauth:fam_x", "sid1"), rt._session_client_info)

    def test_05_coalesce_shapes_non_adjacent_empty_blocks_and_over_4mib_media_omission(self) -> None:
        # 1. [text1, text2]
        r1 = mcp_dispatch._coalesce_result_text_blocks(
            {"content": [{"type": "text", "text": "one"}, {"type": "text", "text": "two"}], "isError": False}
        )
        self.assertEqual(r1["content"], [{"type": "text", "text": "one\n\ntwo"}])

        # 2. [text1, image, text2] -> merged at first text index, non-text preserved after
        img_blk = {"type": "image", "mimeType": "image/png", "data": "iVBORw0KGgo="}
        r2 = mcp_dispatch._coalesce_result_text_blocks(
            {
                "content": [
                    {"type": "text", "text": "before"},
                    img_blk,
                    {"type": "text", "text": "after"},
                ],
                "isError": False,
            }
        )
        self.assertEqual(r2["content"], [{"type": "text", "text": "before\n\nafter"}, img_blk])

        # 3. [image, text1, audio, text2, resource] -> first text index = 1, non-text relative order preserved
        aud_blk = {"type": "audio", "mimeType": "audio/wav", "data": "UklGRg=="}
        res_blk = {"type": "resource", "resource": {"uri": "file:///a.txt", "text": "res"}}
        r3 = mcp_dispatch._coalesce_result_text_blocks(
            {
                "content": [
                    img_blk,
                    {"type": "TEXT", "text": "first"},
                    aud_blk,
                    {"type": " text ", "text": "second"},
                    res_blk,
                ],
                "isError": False,
            }
        )
        self.assertEqual(
            r3["content"],
            [img_blk, {"type": "text", "text": "first\n\nsecond"}, aud_blk, res_blk],
        )

        # 4. [text1, ""] -> single block without trailing separator (prevents empty block wiping text1)
        r4 = mcp_dispatch._coalesce_result_text_blocks(
            {"content": [{"type": "text", "text": "real payload"}, {"type": "text", "text": ""}], "isError": False}
        )
        self.assertEqual(r4["content"], [{"type": "text", "text": "real payload"}])

        # 5. ["", ""] -> single empty text block
        r5 = mcp_dispatch._coalesce_result_text_blocks(
            {"content": [{"type": "text", "text": ""}, {"type": "text", "text": ""}], "isError": False}
        )
        self.assertEqual(r5["content"], [{"type": "text", "text": ""}])

        # 6. [text1, >4 MiB image] via real McpHub._sanitize_tool_result -> OMITTED notice becomes 2nd text block -> coalesced!
        hub_real = mcp_hub.McpHub(home_dir=self.root / "hub_home")
        huge_b64 = "A" * ((5 * 1024 * 1024 * 4) // 3)
        sanitized = hub_real._sanitize_tool_result(
            {
                "content": [
                    {"type": "text", "text": "DOM accessibility tree"},
                    {"type": "image", "mimeType": "image/png", "data": huge_b64},
                ],
                "isError": False,
            },
            extra_secrets=[],
        )
        # Hub itself stays client-agnostic and yields 2 text blocks
        self.assertEqual(len(sanitized["content"]), 2)
        self.assertIn("OMITTED image payload", sanitized["content"][1]["text"])

        coalesced = mcp_dispatch._coalesce_result_text_blocks(sanitized)
        self.assertEqual(len(coalesced["content"]), 1)
        self.assertIn("DOM accessibility tree", coalesced["content"][0]["text"])
        self.assertIn("OMITTED image payload", coalesced["content"][0]["text"])

    def test_06_48kb_primary_plus_trailing_notice_preserved_within_64kb_budget_and_metrics(self) -> None:
        hub_real = mcp_hub.McpHub(home_dir=self.root / "hub_home_48k")
        primary = "X" * 48_000
        trailing = "Screenshot saved to /tmp/frame.png"
        sanitized = hub_real._sanitize_tool_result(
            {
                "content": [
                    {"type": "text", "text": primary},
                    {"type": "text", "text": trailing},
                ],
                "isError": False,
            },
            extra_secrets=[],
        )
        self.assertEqual(len(sanitized["content"]), 2)
        self.assertEqual(len(sanitized["content"][0]["text"]), 48_000)
        self.assertEqual(sanitized["content"][1]["text"], trailing)

        grant = _mint_oauth_token(
            self.store,
            client_name="Gemini Web",
            redirect_uri="https://oauth-redirect.googleusercontent.com/r/48k",
        )
        metrics: list[tuple[str, int]] = []
        app = _build_test_app(
            store=self.store,
            workspace_root=self.root,
            api_token=self.api_token,
            hub=_StubHub(sanitized),
            on_tool_result=lambda name, out_chars, *_rest: metrics.append((name, out_chars)),
        )
        with mock.patch.dict(os.environ, {"TASK_GATEWAY_MCP_COALESCE_TEXT_BLOCKS": "auto"}):
            res = self._call_bridged(app, token=grant["access_token"])

        self.assertEqual(len(res["content"]), 1)
        merged = res["content"][0]["text"]
        self.assertEqual(len(merged), 48_000 + 2 + len(trailing))
        self.assertTrue(merged.startswith("X" * 100))
        self.assertTrue(merged.endswith(trailing))
        # emit_tool_metrics ran AFTER coalescing and reflects actual wire text length
        self.assertEqual(metrics[-1], ("hub__demo_tool", len(merged)))

    def test_07_annotations_meta_and_structured_content_is_error_preservation(self) -> None:
        # Identical annotations & _meta -> preserved; structuredContent & isError untouched
        same_ann = {"audience": ["assistant"], "priority": 0.9}
        same_meta = {"trace": "ok"}
        sc = {"status": "partial", "items": [1, 2, 3]}
        r_same = mcp_dispatch._coalesce_result_text_blocks(
            {
                "content": [
                    {"type": "text", "text": "Part 1", "annotations": same_ann, "_meta": same_meta},
                    {"type": "text", "text": "Part 2", "annotations": dict(same_ann), "_meta": dict(same_meta)},
                ],
                "structuredContent": sc,
                "isError": True,
            }
        )
        self.assertEqual(len(r_same["content"]), 1)
        self.assertEqual(r_same["content"][0]["annotations"], same_ann)
        self.assertEqual(r_same["content"][0]["_meta"], same_meta)
        self.assertEqual(r_same["structuredContent"], sc)
        self.assertTrue(r_same["isError"])

        # Conflicting annotations & _meta -> omitted on merged block
        r_diff = mcp_dispatch._coalesce_result_text_blocks(
            {
                "content": [
                    {"type": "text", "text": "User note", "annotations": {"audience": ["user"]}, "_meta": {"k": 1}},
                    {"type": "text", "text": "Model data", "annotations": {"audience": ["assistant"]}, "_meta": {"k": 2}},
                ],
                "structuredContent": sc,
                "isError": False,
            }
        )
        self.assertEqual(len(r_diff["content"]), 1)
        self.assertNotIn("annotations", r_diff["content"][0])
        self.assertNotIn("_meta", r_diff["content"][0])
        self.assertEqual(r_diff["structuredContent"], sc)
        self.assertFalse(r_diff["isError"])

        # One block has annotations, other has none -> omitted (not identical across all blocks)
        r_partial = mcp_dispatch._coalesce_result_text_blocks(
            {
                "content": [
                    {"type": "text", "text": "Hidden", "annotations": {"audience": ["user"]}},
                    {"type": "text", "text": "Public"},
                ],
                "isError": False,
            }
        )
        self.assertNotIn("annotations", r_partial["content"][0])

    def test_08_compliant_clients_federation_and_origin_referer_under_auto(self) -> None:
        hub = _StubHub(
            {
                "content": [{"type": "text", "text": "First"}, {"type": "text", "text": "Second"}],
                "structuredContent": {"k": "v"},
                "isError": False,
            }
        )
        app = _build_test_app(store=self.store, workspace_root=self.root, api_token=self.api_token, hub=hub)

        with mock.patch.dict(os.environ, {"TASK_GATEWAY_MCP_COALESCE_TEXT_BLOCKS": "auto"}):
            for client_name in ("Claude Desktop", "Cursor", "gemini-cli", "Gemini CLI", "gemini_cli", "gembridge-hub"):
                st_i, hdrs_i, _ = asyncio.run(
                    _asgi_req(
                        app,
                        "POST",
                        "/mcp",
                        payload={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {"protocolVersion": "2025-11-25", "clientInfo": {"name": client_name}},
                        },
                        headers={"Authorization": f"Bearer {self.api_token}"},
                    )
                )
                self.assertEqual(st_i, 200)
                sid = hdrs_i["mcp-session-id"]
                extra_hdrs = {"Mcp-Session-Id": sid}
                if client_name == "gembridge-hub":
                    extra_hdrs["X-GemBridge-Federation-Via"] = "peer-node-1"
                    extra_hdrs["X-GemBridge-Federation-Hop"] = "1"
                res = self._call_bridged(app, token=self.api_token, headers=extra_hdrs)
                self.assertEqual(len(res["content"]), 2, f"{client_name} should NOT be coalesced under auto")
                self.assertEqual(res["structuredContent"], {"k": "v"})

            # OAuth gemini-cli must also stay untouched under auto
            cli_grant = _mint_oauth_token(
                self.store,
                client_name="gemini-cli",
                redirect_uri="http://127.0.0.1:41234/oauth/callback",
            )
            cli_res = self._call_bridged(app, token=cli_grant["access_token"])
            self.assertEqual(len(cli_res["content"]), 2)

            # Origin / Referer matching: real gemini.google.com matches, spoofed host does NOT
            res_orig = self._call_bridged(
                app, token=self.api_token, headers={"Origin": "https://gemini.google.com"}
            )
            self.assertEqual(len(res_orig["content"]), 1)

            res_ref = self._call_bridged(
                app, token=self.api_token, headers={"Referer": "https://app.gemini.google.com/chat/1"}
            )
            self.assertEqual(len(res_ref["content"]), 1)

            res_spoof_orig = self._call_bridged(
                app, token=self.api_token, headers={"Origin": "https://evil-gemini.google.com"}
            )
            self.assertEqual(len(res_spoof_orig["content"]), 2)

            res_spoof_ref = self._call_bridged(
                app, token=self.api_token, headers={"Referer": "https://example.com/?next=https://gemini.google.com"}
            )
            self.assertEqual(len(res_spoof_ref["content"]), 2)

    def test_09_env_override_always_and_never(self) -> None:
        gemini_grant = _mint_oauth_token(
            self.store,
            client_name="Gemini Web",
            redirect_uri="https://oauth-redirect.googleusercontent.com/r/envtest",
        )
        hub = _StubHub(
            {"content": [{"type": "text", "text": "T1"}, {"type": "text", "text": "T2"}], "isError": False}
        )
        app = _build_test_app(store=self.store, workspace_root=self.root, api_token=self.api_token, hub=hub)

        # `always`: even plain static Bearer / Claude Desktop gets coalesced
        with mock.patch.dict(os.environ, {"TASK_GATEWAY_MCP_COALESCE_TEXT_BLOCKS": "always"}):
            res_always = self._call_bridged(app, token=self.api_token)
            self.assertEqual(res_always["content"], [{"type": "text", "text": "T1\n\nT2"}])

        # `never`: even OAuth Gemini Web + Gemini Origin is NOT coalesced
        with mock.patch.dict(os.environ, {"TASK_GATEWAY_MCP_COALESCE_TEXT_BLOCKS": "never"}):
            res_never = self._call_bridged(
                app,
                token=gemini_grant["access_token"],
                headers={"Origin": "https://gemini.google.com"},
            )
            self.assertEqual(len(res_never["content"]), 2)

    def test_10_legacy_oauth_grants_db_missing_redirect_host_migrates_cleanly(self) -> None:
        legacy_db = self.root / "legacy_oauth.db"
        now = time.time()
        tok = "lagk_at_" + secrets.token_urlsafe(32)
        rtok = "lagk_rt_" + secrets.token_urlsafe(32)
        tok_hash = hashlib.sha256(tok.encode("utf-8")).hexdigest()
        rtok_hash = hashlib.sha256(rtok.encode("utf-8")).hexdigest()
        api_fp = hashlib.sha256(self.api_token.encode("utf-8")).hexdigest()

        # Construct a legacy DB where `oauth_grants` has NO `redirect_host` and NO `max_profile`
        with contextlib.closing(sqlite3.connect(str(legacy_db))) as conn:
            conn.executescript(
                """
                CREATE TABLE oauth_clients (
                    client_id TEXT PRIMARY KEY,
                    client_name TEXT NOT NULL,
                    redirect_uris_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE oauth_grants (
                    family_id TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    alias TEXT NOT NULL DEFAULT '',
                    client_name TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    last_seen_at REAL NOT NULL
                );
                CREATE TABLE oauth_tokens (
                    access_hash TEXT PRIMARY KEY,
                    refresh_hash TEXT UNIQUE NOT NULL,
                    client_id TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    api_token_fp TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    access_expires_at REAL NOT NULL,
                    refresh_expires_at REAL NOT NULL,
                    rotated_at REAL NOT NULL DEFAULT 0,
                    family_id TEXT NOT NULL DEFAULT ''
                );
                """
            )
            conn.execute(
                "INSERT INTO oauth_clients VALUES (?, ?, ?, ?)",
                (
                    "cli_legacy_1",
                    "Gemini Legacy",
                    json.dumps(["https://oauth-redirect.googleusercontent.com/r/legacy"]),
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO oauth_grants VALUES (?, ?, ?, ?, ?, ?)",
                ("fam_legacy_1", "cli_legacy_1", "pro1", "Gemini Legacy", now, now),
            )
            conn.execute(
                "INSERT INTO oauth_tokens VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    tok_hash,
                    rtok_hash,
                    "cli_legacy_1",
                    "mcp:tools",
                    "",
                    api_fp,
                    now,
                    now + 3600,
                    now + 86400,
                    0.0,
                    "fam_legacy_1",
                ),
            )
            conn.commit()

        migrated = oauth_server.OAuthStore(legacy_db, self.api_token)
        try:
            with contextlib.closing(sqlite3.connect(str(legacy_db))) as conn:
                cols = {row[1] for row in conn.execute("PRAGMA table_info(oauth_grants)").fetchall()}
            self.assertIn("redirect_host", cols)
            self.assertIn("max_profile", cols)

            info = migrated.resolve_access_token(tok)
            self.assertIsNotNone(info)
            assert info is not None
            self.assertEqual(info["alias"], "pro1")
            self.assertEqual(info["client_name"], "Gemini Legacy")
            # Fallback parsed redirect_host from oauth_clients.redirect_uris_json cleanly
            self.assertEqual(info["redirect_host"], "oauth-redirect.googleusercontent.com")
        finally:
            migrated.close()


if __name__ == "__main__":
    unittest.main()
