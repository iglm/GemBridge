"""Resilience tests for OAuthStore lock split, control executor, asyncio single-flight, and async audit writer."""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
from contextlib import asynccontextmanager
import hashlib
import json
import logging
from pathlib import Path
import secrets
import sqlite3
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest.mock import patch

from urllib.parse import quote_plus, urlencode

from starlette.applications import Starlette
from starlette.requests import Request

from gateway import config as cfg
from gateway import context, oauth_server, security, task_gateway


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(40)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    return verifier, challenge


def _mint_oauth_pair(
    store: oauth_server.OAuthStore,
    client_id: str,
    cb_uri: str,
    *,
    alias: str = "",
    max_profile: str = "inherit",
) -> dict[str, Any]:
    verifier, challenge = _pkce_pair()
    code = store.create_code(
        client_id=client_id,
        redirect_uri=cb_uri,
        code_challenge=challenge,
        resource="",
        scope="mcp:tools",
        alias=alias,
        max_profile=max_profile,
    )
    tok = store.exchange_code(
        code=code,
        client_id=client_id,
        redirect_uri=cb_uri,
        code_verifier=verifier,
    )
    assert tok is not None
    return tok


def _make_request(
    *,
    method: str = "POST",
    path: str = "/mcp",
    headers: dict[str, str] | None = None,
    client: tuple[str, int] = ("127.0.0.1", 54321),
) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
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
        "client": client,
        "server": ("127.0.0.1", 18787),
    }

    async def _receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, _receive)


@asynccontextmanager
async def _asgi_lifespan(app: Starlette):
    in_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    out_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    scope = {"type": "lifespan", "asgi": {"version": "3.0", "spec_version": "2.0"}}
    task = asyncio.create_task(app(scope, in_q.get, out_q.put))
    try:
        await in_q.put({"type": "lifespan.startup"})
        started = await asyncio.wait_for(out_q.get(), timeout=10.0)
        if started.get("type") != "lifespan.startup.complete":
            raise RuntimeError(f"Unexpected startup event: {started!r}")
        yield
    finally:
        await in_q.put({"type": "lifespan.shutdown"})
        stopped = await asyncio.wait_for(out_q.get(), timeout=10.0)
        await asyncio.wait_for(task, timeout=10.0)
        if stopped.get("type") != "lifespan.shutdown.complete":
            raise RuntimeError(f"Unexpected shutdown event: {stopped!r}")


async def _asgi_request(
    app: Starlette,
    method: str,
    path: str,
    *,
    body: bytes = b"",
    headers: dict[str, str] | None = None,
    query: str = "",
) -> tuple[int, dict[str, str], bytes]:
    hdrs: list[tuple[bytes, bytes]] = [(b"host", b"127.0.0.1:18787")]
    if body:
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
        "query_string": query.encode("ascii"),
        "headers": hdrs,
        "client": ("127.0.0.1", 54321),
        "server": ("127.0.0.1", 18787),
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
    return status, resp_headers, b"".join(chunks)


class TestOAuthStoreLockSplitAndCoherency(unittest.TestCase):
    def test_resolve_access_token_fast_does_not_block_while_db_lock_held(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_oauth_locksplit_") as td:
            store = oauth_server.OAuthStore(Path(td) / "oauth.db", secrets.token_hex(32))
            try:
                cb_uri = "https://client.example/cb"
                cid = store.register_client("FastClient", [cb_uri])["client_id"]
                tok = _mint_oauth_pair(store, cid, cb_uri)
                at = tok["access_token"]

                # Warm cache
                info = store.resolve_access_token(at)
                self.assertIsNotNone(info)
                assert info is not None

                db_locked = threading.Event()
                release_db = threading.Event()

                def _hold_db_lock() -> None:
                    with store._db_lock:
                        db_locked.set()
                        release_db.wait(timeout=5.0)

                holder = threading.Thread(target=_hold_db_lock, daemon=True)
                holder.start()
                self.assertTrue(db_locked.wait(timeout=2.0))
                try:
                    t0 = time.perf_counter()
                    handled, fast_info = store.resolve_access_token_fast(at)
                    seq = store.get_mutation_seq()
                    dcr_ok = store.allow_dcr("127.0.0.1")
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                finally:
                    release_db.set()
                    holder.join(timeout=2.0)

                self.assertTrue(handled)
                self.assertIsNotNone(fast_info)
                assert fast_info is not None
                self.assertEqual(fast_info["family_id"], info["family_id"])
                self.assertIsInstance(seq, int)
                self.assertTrue(dcr_ok)
                self.assertLess(elapsed_ms, 100.0, f"Fast path stalled while _db_lock held: {elapsed_ms:.1f}ms")
            finally:
                store.close()

    def test_refresh_zero_grace_rejects_immediately_within_same_clock_tick(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_oauth_zgrace_") as td:
            # Store has non-zero default grace, while per-call refresh passes grace_sec=0.0
            store = oauth_server.OAuthStore(Path(td) / "oauth.db", secrets.token_hex(32), refresh_grace_sec=30.0)
            try:
                cb_uri = "https://client.example/cb"
                cid = store.register_client("ZeroGraceOverride", [cb_uri])["client_id"]
                t1 = _mint_oauth_pair(store, cid, cb_uri)
                self.assertIsNotNone(store.resolve_access_token(t1["access_token"]))

                # Freeze wall clock to simulate coarse Windows timer tick (refresh and verify at identical `now`)
                frozen_now = time.time()
                with patch.object(oauth_server.time, "time", return_value=frozen_now):
                    t2 = store.refresh(refresh_token=t1["refresh_token"], client_id=cid, grace_sec=0.0)
                    self.assertIsNotNone(t2)
                    assert t2 is not None
                    self.assertEqual(store.resolve_access_token_fast(t1["access_token"]), (False, None))
                    self.assertIsNone(store.resolve_access_token(t1["access_token"]))
                    self.assertIsNotNone(store.resolve_access_token(t2["access_token"]))
            finally:
                store.close()

    def test_upsert_grant_max_profile_change_and_prune_tokens_evict_cache(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_oauth_prune_") as td:
            store = oauth_server.OAuthStore(Path(td) / "oauth.db", secrets.token_hex(32))
            try:
                cb_uri = "https://client.example/cb"
                cid = store.register_client("CoherencyClient", [cb_uri])["client_id"]
                t1 = _mint_oauth_pair(store, cid, cb_uri)
                t2 = _mint_oauth_pair(store, cid, cb_uri)

                info1 = store.resolve_access_token(t1["access_token"])
                info2 = store.resolve_access_token(t2["access_token"])
                self.assertIsNotNone(info1)
                self.assertIsNotNone(info2)
                assert info1 is not None and info2 is not None
                fid1 = info1["family_id"]

                # 1. _upsert_or_touch_grant_locked bumps _mutation_seq & evicts family cache on max_profile change
                seq_before_upsert = store.get_mutation_seq()
                with store._db_lock:
                    conn = store._connect()
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        store._upsert_or_touch_grant_locked(
                            conn, fid1, cid, time.time(), max_profile="readonly"
                        )
                        conn.commit()
                    finally:
                        conn.close()
                self.assertGreater(store.get_mutation_seq(), seq_before_upsert)
                self.assertEqual(store.resolve_access_token_fast(t1["access_token"]), (False, None))
                # Independent token remains warm
                self.assertTrue(store.resolve_access_token_fast(t2["access_token"])[0])
                refreshed1 = store.resolve_access_token(t1["access_token"])
                self.assertIsNotNone(refreshed1)
                assert refreshed1 is not None
                self.assertEqual(refreshed1["max_profile"], "readonly")

                # 2. _prune_tokens_locked bumps _mutation_seq & evicts dead access_hash from cache
                # Re-warm t1 and t2, then expire t1's refresh_expires_at in SQLite and prune
                self.assertTrue(store.resolve_access_token_fast(t1["access_token"])[0])
                self.assertTrue(store.resolve_access_token_fast(t2["access_token"])[0])
                h1 = oauth_server._sha256_hex(t1["access_token"])
                h2 = oauth_server._sha256_hex(t2["access_token"])
                seq_before_prune = store.get_mutation_seq()
                now = time.time()
                with store._db_lock:
                    conn = store._connect()
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        conn.execute(
                            "UPDATE oauth_tokens SET refresh_expires_at = ? WHERE access_hash = ?",
                            (now - 60.0, h1),
                        )
                        deleted = store._prune_tokens_locked(conn, now)
                        conn.commit()
                    finally:
                        conn.close()
                self.assertGreaterEqual(deleted, 1)
                self.assertGreater(store.get_mutation_seq(), seq_before_prune)
                with store._cache_lock:
                    self.assertNotIn(h1, store._access_cache)
                    self.assertIn(h2, store._access_cache)
                self.assertEqual(store.resolve_access_token_fast(t1["access_token"]), (False, None))
                self.assertIsNone(store.resolve_access_token(t1["access_token"]))
                self.assertTrue(store.resolve_access_token_fast(t2["access_token"])[0])
            finally:
                store.close()

    def test_close_clears_warm_cache_and_blocks_warm_hits(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_oauth_close_") as td:
            store = oauth_server.OAuthStore(Path(td) / "oauth.db", secrets.token_hex(32))
            cb_uri = "https://client.example/cb"
            cid = store.register_client("CloseClient", [cb_uri])["client_id"]
            t1 = _mint_oauth_pair(store, cid, cb_uri)
            at = t1["access_token"]
            self.assertIsNotNone(store.resolve_access_token(at))
            self.assertTrue(store.resolve_access_token_fast(at)[0])

            seq_before = store.get_mutation_seq()
            store.close()
            self.assertGreater(store.get_mutation_seq(), seq_before)
            with store._cache_lock:
                self.assertEqual(len(store._access_cache), 0)
            self.assertEqual(store.resolve_access_token_fast(at), (False, None))

            # Defense-in-depth: even if an entry were injected while _closed is True, fast lookup rejects it
            h = oauth_server._sha256_hex(at)
            with store._cache_lock:
                store._access_cache[h] = (time.time() + 300.0, time.time() + 300.0, store.api_token_fp, {"family_id": "fam_x"})
            self.assertEqual(store.resolve_access_token_fast(at), (False, None))
            self.assertEqual(oauth_server._ACCESS_TOKEN_CACHE_TTL_S, 300.0)

    def test_control_executor_and_oauth_routes_use_injected_executor(self) -> None:
        ex = oauth_server.get_control_executor()
        self.assertIsInstance(ex, concurrent.futures.ThreadPoolExecutor)
        self.assertEqual(ex._max_workers, 4)

        async def _run() -> None:
            tname = await oauth_server.run_in_control_executor(lambda: threading.current_thread().name)
            self.assertTrue(tname.startswith("gembridge-ctrl"), f"Unexpected executor thread name: {tname!r}")

            with tempfile.TemporaryDirectory(prefix="gb_oauth_exec_routes_") as td:
                tok = "tok_" + secrets.token_hex(24)
                store = oauth_server.OAuthStore(Path(td) / "oauth.db", tok)
                custom_exec = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="custom-ctrl")
                seen_threads: list[str] = []
                orig_reg = store.register_client

                def _tracking_register(name: str, uris: list[str]) -> dict[str, Any]:
                    seen_threads.append(threading.current_thread().name)
                    return orig_reg(name, uris)

                try:
                    with patch.object(store, "register_client", side_effect=_tracking_register):
                        routes = oauth_server.build_oauth_routes(
                            oauth_store=store,
                            workspace_root=Path(td),
                            public_url_configured="https://gw.example",
                            bind_port=18787,
                            trusted_proxy_hops=1,
                            api_token=tok,
                            record_auth_failure=lambda _ip: None,
                            is_ip_rate_limited=lambda _ip: False,
                            client_ip=lambda _req: "127.0.0.1",
                            audit_event=lambda *_a, **_k: None,
                            control_executor=custom_exec,
                        )
                        app = Starlette(routes=routes)
                        body = json.dumps(
                            {"client_name": "CtrlTest", "redirect_uris": ["https://client.example/cb"]}
                        ).encode("utf-8")
                        st, _, _ = await _asgi_request(
                            app, "POST", "/oauth/register", body=body, headers={"Content-Type": "application/json"}
                        )
                        self.assertEqual(st, 201)
                        self.assertEqual(len(seen_threads), 1)
                        self.assertTrue(seen_threads[0].startswith("custom-ctrl"), seen_threads)
                finally:
                    custom_exec.shutdown(wait=True)
                    store.close()

        asyncio.run(_run())


class TestAsyncSingleFlightAuth(unittest.TestCase):
    def _make_ctx(self, td: str) -> context.GatewayContext:
        root = Path(td)
        ws = root / "ws"
        ws.mkdir(exist_ok=True)
        return context.init_context(
            home_dir=root / "home",
            env_overrides={
                "TASK_GATEWAY_TOKEN": "tok_" + secrets.token_hex(24),
                "TASK_GATEWAY_WORKSPACE_ROOT": str(ws),
            },
        )

    def test_single_flight_coalesces_10_concurrent_cold_requests_to_1_db_and_1_executor_call(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_sf_coalesce_") as td:
                ctx = self._make_ctx(td)
                try:
                    cb_uri = "https://client.example/cb"
                    cid = ctx.oauth_store.register_client("SFClient", [cb_uri])["client_id"]
                    tok = _mint_oauth_pair(ctx.oauth_store, cid, cb_uri)["access_token"]

                    entered = threading.Event()
                    proceed = threading.Event()
                    db_calls = 0
                    exec_calls = 0
                    orig_resolve = ctx.oauth_store.resolve_access_token
                    orig_run_ctrl = security.run_in_control_executor

                    def _slow_resolve(t: str) -> dict[str, Any] | None:
                        nonlocal db_calls
                        db_calls += 1
                        entered.set()
                        proceed.wait(timeout=5.0)
                        return orig_resolve(t)

                    async def _counting_run_ctrl(fn: Any, *args: Any, **kwargs: Any) -> Any:
                        nonlocal exec_calls
                        exec_calls += 1
                        return await orig_run_ctrl(fn, *args, **kwargs)

                    with (
                        patch.object(ctx.oauth_store, "resolve_access_token", side_effect=_slow_resolve),
                        patch.object(security, "run_in_control_executor", side_effect=_counting_run_ctrl),
                    ):
                        tasks = [
                            asyncio.create_task(
                                security._authenticate_bearer_async(ctx, _make_request(), tok, "127.0.0.1")
                            )
                            for _ in range(10)
                        ]
                        # Wait until leader enters executor and all 9 followers attach to Future
                        for _ in range(100):
                            if entered.is_set():
                                break
                            await asyncio.sleep(0.01)
                        self.assertTrue(entered.is_set())
                        await asyncio.sleep(0.02)
                        self.assertEqual(exec_calls, 1, f"Followers must not consume executor threads: {exec_calls}")
                        proceed.set()
                        results = await asyncio.gather(*tasks)

                    self.assertEqual(db_calls, 1)
                    self.assertEqual(exec_calls, 1)
                    self.assertEqual(len(results), 10)
                    fids = {r.family_id for r in results if r is not None}
                    self.assertEqual(len(fids), 1)
                    self.assertEqual(len(ctx._oauth_inflight), 0)
                finally:
                    ctx.close_loggers()

        asyncio.run(_run())

    def test_single_flight_propagates_db_exception_without_false_401_or_rate_limit(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_sf_exc_") as td:
                ctx = self._make_ctx(td)
                try:
                    cb_uri = "https://client.example/cb"
                    cid = ctx.oauth_store.register_client("ErrClient", [cb_uri])["client_id"]
                    tok = _mint_oauth_pair(ctx.oauth_store, cid, cb_uri)["access_token"]

                    entered = threading.Event()
                    proceed = threading.Event()
                    calls = 0

                    def _failing_resolve(_t: str) -> dict[str, Any] | None:
                        nonlocal calls
                        calls += 1
                        entered.set()
                        proceed.wait(timeout=5.0)
                        raise sqlite3.OperationalError("database is locked")

                    with patch.object(ctx.oauth_store, "resolve_access_token", side_effect=_failing_resolve):
                        tasks = [
                            asyncio.create_task(
                                security._check_auth_async(
                                    ctx,
                                    _make_request(headers={"Authorization": f"Bearer {tok}"}),
                                )
                            )
                            for _ in range(5)
                        ]
                        for _ in range(100):
                            if entered.is_set():
                                break
                            await asyncio.sleep(0.01)
                        self.assertTrue(entered.is_set())
                        await asyncio.sleep(0.02)
                        proceed.set()
                        outcomes = await asyncio.gather(*tasks, return_exceptions=True)

                    self.assertEqual(calls, 1)
                    self.assertEqual(len(outcomes), 5)
                    for item in outcomes:
                        self.assertIsInstance(item, sqlite3.OperationalError)
                    # Crucially: transient DB error must NOT record auth failures or trigger 429 lockout
                    with ctx.auth_lock:
                        self.assertEqual(len(ctx.auth_fails), 0)
                    self.assertEqual(len(ctx._oauth_inflight), 0)
                finally:
                    ctx.close_loggers()

        asyncio.run(_run())

    def test_single_flight_revoke_grant_and_profile_downgrade_do_not_broadcast_stale_identity(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_sf_mut_") as td:
                ctx = self._make_ctx(td)
                try:
                    cb_uri = "https://client.example/cb"
                    cid = ctx.oauth_store.register_client("MutClient", [cb_uri])["client_id"]

                    # Part A: concurrent revoke_grant during in-flight cold lookup
                    t_rev = _mint_oauth_pair(ctx.oauth_store, cid, cb_uri)["access_token"]
                    stale_info = ctx.oauth_store.resolve_access_token(t_rev)
                    assert stale_info is not None
                    fid_rev = stale_info["family_id"]
                    # Clear cache to simulate cold resolution
                    with ctx.oauth_store._cache_lock:
                        ctx.oauth_store._access_cache.clear()

                    entered_rev = threading.Event()
                    release_rev = threading.Event()
                    orig_resolve = ctx.oauth_store.resolve_access_token
                    first_call = True

                    def _racy_revoke_resolve(t: str) -> dict[str, Any] | None:
                        nonlocal first_call
                        if first_call:
                            first_call = False
                            entered_rev.set()
                            release_rev.wait(timeout=5.0)
                            # Simulate leader having read pre-revocation row before revoke_grant committed
                            return dict(stale_info)
                        return orig_resolve(t)

                    with patch.object(ctx.oauth_store, "resolve_access_token", side_effect=_racy_revoke_resolve):
                        leader_task = asyncio.create_task(
                            security._authenticate_bearer_async(ctx, _make_request(), t_rev, "127.0.0.1")
                        )
                        for _ in range(100):
                            if entered_rev.is_set():
                                break
                            await asyncio.sleep(0.01)
                        self.assertTrue(entered_rev.is_set())
                        pre_follower = asyncio.create_task(
                            security._authenticate_bearer_async(ctx, _make_request(), t_rev, "127.0.0.1")
                        )
                        await asyncio.sleep(0.01)

                        # Mutate while flight is active!
                        ctx.oauth_store.revoke_grant(fid_rev)

                        # Post-mutation caller must NOT join pre-mutation flight and must immediately see revoked (None)
                        post_res = await security._authenticate_bearer_async(ctx, _make_request(), t_rev, "127.0.0.1")
                        self.assertIsNone(post_res)

                        # Now release stale leader -> neither leader nor pre-mutation follower may receive stale identity
                        release_rev.set()
                        res_leader, res_pre = await asyncio.gather(leader_task, pre_follower)
                        self.assertIsNone(res_leader)
                        self.assertIsNone(res_pre)

                    # Part B: concurrent set_grant_max_profile downgrade during in-flight cold lookup
                    t_prof = _mint_oauth_pair(ctx.oauth_store, cid, cb_uri, max_profile="power")["access_token"]
                    power_info = ctx.oauth_store.resolve_access_token(t_prof)
                    assert power_info is not None
                    fid_prof = power_info["family_id"]
                    with ctx.oauth_store._cache_lock:
                        ctx.oauth_store._access_cache.clear()

                    entered_prof = threading.Event()
                    release_prof = threading.Event()
                    first_prof = True

                    def _racy_profile_resolve(t: str) -> dict[str, Any] | None:
                        nonlocal first_prof
                        if first_prof:
                            first_prof = False
                            entered_prof.set()
                            release_prof.wait(timeout=5.0)
                            return dict(power_info)
                        return orig_resolve(t)

                    with patch.object(ctx.oauth_store, "resolve_access_token", side_effect=_racy_profile_resolve):
                        l_task = asyncio.create_task(
                            security._authenticate_bearer_async(ctx, _make_request(), t_prof, "127.0.0.1")
                        )
                        for _ in range(100):
                            if entered_prof.is_set():
                                break
                            await asyncio.sleep(0.01)
                        self.assertTrue(entered_prof.is_set())
                        f_task = asyncio.create_task(
                            security._authenticate_bearer_async(ctx, _make_request(), t_prof, "127.0.0.1")
                        )
                        await asyncio.sleep(0.01)

                        self.assertTrue(ctx.oauth_store.set_grant_max_profile(fid_prof, "readonly"))
                        release_prof.set()
                        l_ident, f_ident = await asyncio.gather(l_task, f_task)
                        self.assertIsNotNone(l_ident)
                        self.assertIsNotNone(f_ident)
                        assert l_ident is not None and f_ident is not None
                        self.assertEqual(l_ident.max_profile, "readonly")
                        self.assertEqual(f_ident.max_profile, "readonly")
                finally:
                    ctx.close_loggers()

        asyncio.run(_run())

    def test_single_flight_leader_cancellation_does_not_hang_follower(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_sf_cancel_") as td:
                ctx = self._make_ctx(td)
                try:
                    cb_uri = "https://client.example/cb"
                    cid = ctx.oauth_store.register_client("CancelClient", [cb_uri])["client_id"]
                    tok = _mint_oauth_pair(ctx.oauth_store, cid, cb_uri)["access_token"]

                    entered = threading.Event()
                    release = threading.Event()
                    orig_resolve = ctx.oauth_store.resolve_access_token
                    first = True

                    def _slow_once(t: str) -> dict[str, Any] | None:
                        nonlocal first
                        if first:
                            first = False
                            entered.set()
                            release.wait(timeout=5.0)
                        return orig_resolve(t)

                    with patch.object(ctx.oauth_store, "resolve_access_token", side_effect=_slow_once):
                        leader = asyncio.create_task(
                            security._authenticate_bearer_async(ctx, _make_request(), tok, "127.0.0.1")
                        )
                        for _ in range(100):
                            if entered.is_set():
                                break
                            await asyncio.sleep(0.01)
                        self.assertTrue(entered.is_set())
                        follower = asyncio.create_task(
                            security._authenticate_bearer_async(ctx, _make_request(), tok, "127.0.0.1")
                        )
                        await asyncio.sleep(0.01)

                        leader.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await leader

                        f_res = await asyncio.wait_for(follower, timeout=3.0)
                        release.set()
                        self.assertIsNotNone(f_res)
                finally:
                    ctx.close_loggers()

        asyncio.run(_run())


class TestAsyncAuditWriterAndLifespan(unittest.TestCase):
    def test_async_audit_enqueue_non_blocking_and_deterministic_flush_and_reopen(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_audit_async_") as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            ctx = context.init_context(
                home_dir=root / "home",
                env_overrides={
                    "TASK_GATEWAY_TOKEN": "tok_" + secrets.token_hex(24),
                    "TASK_GATEWAY_WORKSPACE_ROOT": str(ws),
                },
            )
            try:
                handler = ctx.audit_logger.handlers[0]
                self.assertIsInstance(handler, context._AsyncBufferedRotatingFileHandler)
                assert isinstance(handler, context._AsyncBufferedRotatingFileHandler)
                # Lazy startup: zero background thread before first emit
                self.assertIsNone(handler._thread)

                # Stall disk writes by holding handler._io_lock on a helper thread
                io_locked = threading.Event()
                release_io = threading.Event()

                def _stall_io() -> None:
                    with handler._io_lock:
                        io_locked.set()
                        release_io.wait(timeout=5.0)

                staller = threading.Thread(target=_stall_io, daemon=True)
                staller.start()
                self.assertTrue(io_locked.wait(timeout=2.0))
                try:
                    t0 = time.perf_counter()
                    for i in range(50):
                        security.audit_event(ctx, "127.0.0.1", "POST", "/mcp", 200, {"seq": i})
                    enqueue_ms = (time.perf_counter() - t0) * 1000.0
                finally:
                    release_io.set()
                    staller.join(timeout=2.0)

                self.assertLess(enqueue_ms, 200.0, f"Async audit enqueue blocked on disk lock: {enqueue_ms:.1f}ms")

                # Deterministic drain on flush_and_close_log_handles()
                ctx.flush_and_close_log_handles()
                lines = [json.loads(ln) for ln in ctx.audit_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual([ev["detail"]["seq"] for ev in lines], list(range(50)))
                self.assertIsNone(handler.stream)

                # Handler cleanly re-opens after flush_and_close_log_handles()
                security.audit_event(ctx, "127.0.0.1", "GET", "/health", 200, {"seq": 50})
                recent = security._read_recent_audit_events(ctx, limit=5)
                self.assertEqual(recent[0]["detail"]["seq"], 50)

                # Permanent close drains deterministically and inline fallback works without leaking OS handle
                security.audit_event(ctx, "127.0.0.1", "GET", "/health", 200, {"seq": 51})
                ctx.close_loggers()
                lines2 = [json.loads(ln) for ln in ctx.audit_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(lines2[-1]["detail"]["seq"], 51)
                self.assertTrue(handler._closed)
                self.assertIsNone(handler.stream)

                # Post-close inline fallback writes cleanly AND closes stream so TemporaryDirectory cleanup succeeds on Windows
                rec = logging.LogRecord("audit", logging.INFO, "", 0, json.dumps({"seq": 52}), (), None)
                handler.emit(rec)
                self.assertIsNone(handler.stream)
                lines3 = [json.loads(ln) for ln in ctx.audit_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(lines3[-1]["seq"], 52)
            finally:
                ctx.close_loggers()

    def test_async_audit_bounded_queue_and_windows_rollover_resilience(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_audit_bound_") as td:
            log_path = Path(td) / "audit.jsonl"
            h = context._AsyncBufferedRotatingFileHandler(
                log_path,
                maxBytes=120,
                backupCount=2,
                encoding="utf-8",
                delay=True,
                cooldown_sec=30.0,
                max_queue_size=16,
            )
            h.setFormatter(logging.Formatter("%(message)s"))
            try:
                # 1. Bounded queue drops oldest entries rather than blocking or unbounded growth
                io_locked = threading.Event()
                release_io = threading.Event()

                def _stall_io() -> None:
                    with h._io_lock:
                        io_locked.set()
                        release_io.wait(timeout=5.0)

                staller = threading.Thread(target=_stall_io, daemon=True)
                staller.start()
                self.assertTrue(io_locked.wait(timeout=2.0))
                try:
                    for i in range(40):
                        rec = logging.LogRecord("a", logging.INFO, "", 0, f"item-{i}", (), None)
                        h.handle(rec)
                    with h._cond:
                        self.assertLessEqual(len(h._pending), 16)
                    self.assertGreater(h.dropped_count, 0)
                finally:
                    release_io.set()
                    staller.join(timeout=2.0)

                h.flush(timeout=2.0)
                text = log_path.read_text(encoding="utf-8")
                self.assertIn("item-39", text)

                # 2. Windows PermissionError during rollover triggers cooldown without losing writes
                with patch.object(context.RotatingFileHandler, "doRollover", side_effect=PermissionError("WinError 32")) as m_roll:
                    for i in range(5):
                        rec = logging.LogRecord("a", logging.INFO, "", 0, "payload-" + ("x" * 60) + f"-{i}", (), None)
                        h.handle(rec)
                    h.flush(timeout=2.0)
                    self.assertEqual(m_roll.call_count, 1)
                final_text = log_path.read_text(encoding="utf-8")
                self.assertIn("payload-" + ("x" * 60) + "-4", final_text)
            finally:
                h.close_permanent()

    def test_lifespan_shutdown_closes_oauth_store_and_releases_windows_handles(self) -> None:
        async def _run() -> None:
            td = tempfile.TemporaryDirectory(prefix="gb_lifespan_oauth_")
            root = Path(td.name)
            try:
                ws = root / "ws"
                ws.mkdir()
                home = root / "home"
                tok = "tok_" + secrets.token_hex(24)
                app = task_gateway.create_app(
                    home_dir=home,
                    env_overrides={
                        "TASK_GATEWAY_TOKEN": tok,
                        "TASK_GATEWAY_WORKSPACE_ROOT": str(ws),
                    },
                )
                ctx = app.state.ctx
                async with _asgi_lifespan(app):
                    self.assertFalse(ctx.oauth_store._closed)
                    security.audit_event(ctx, "127.0.0.1", "GET", "/health", 200, {"ok": True})
                self.assertTrue(ctx.oauth_store._closed)
                self.assertTrue(ctx.audit_log.is_file())
                lines = [ln for ln in ctx.audit_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertGreaterEqual(len(lines), 1)
            finally:
                td.cleanup()
            self.assertFalse(root.exists())

        asyncio.run(_run())


class TestRFC7591ConfidentialClientDCR(unittest.TestCase):
    def _make_oauth_app(self, td: str) -> tuple[Starlette, oauth_server.OAuthStore, str]:
        tok = "tok_" + secrets.token_hex(24)
        store = oauth_server.OAuthStore(Path(td) / "oauth.db", tok)
        routes = oauth_server.build_oauth_routes(
            oauth_store=store,
            workspace_root=Path(td),
            public_url_configured="https://gw.example",
            bind_port=18787,
            trusted_proxy_hops=1,
            api_token=tok,
            record_auth_failure=lambda _ip: None,
            is_ip_rate_limited=lambda _ip: False,
            client_ip=lambda _req: "127.0.0.1",
            audit_event=lambda *_a, **_k: None,
        )
        return Starlette(routes=routes), store, tok

    def test_client_secret_post_dcr_and_token_exchange_matches_google_openauth(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_dcr_post_") as td:
                app, store, _tok = self._make_oauth_app(td)
                try:
                    cb_uri = "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-demo"
                    dcr_body = json.dumps(
                        {
                            "client_name": "Google",
                            "redirect_uris": [cb_uri],
                            "response_types": ["code"],
                            "grant_types": ["authorization_code", "refresh_token"],
                            "token_endpoint_auth_method": "client_secret_post",
                        }
                    ).encode("utf-8")
                    st, _, raw = await _asgi_request(
                        app, "POST", "/oauth/register", body=dcr_body, headers={"Content-Type": "application/json"}
                    )
                    self.assertEqual(st, 201, raw.decode("utf-8", "replace"))
                    reg = json.loads(raw.decode("utf-8"))
                    self.assertEqual(reg["token_endpoint_auth_method"], "client_secret_post")
                    self.assertEqual(reg["client_secret_expires_at"], 0)
                    cid = reg["client_id"]
                    csec = reg["client_secret"]
                    self.assertTrue(csec.startswith("lagk_cs_"), csec)
                    # Built-in secret redactor must redact lagk_cs_ client secrets
                    self.assertNotIn(csec, cfg.redact_secrets(f"secret={csec}"))

                    # Plaintext secret must never be persisted in SQLite
                    raw_db_bytes = (Path(td) / "oauth.db").read_bytes()
                    self.assertNotIn(csec.encode("ascii"), raw_db_bytes)

                    verifier, challenge = _pkce_pair()
                    code = store.create_code(
                        client_id=cid,
                        redirect_uri=cb_uri,
                        code_challenge=challenge,
                        resource="https://gw.example/mcp",
                        scope="mcp:tools",
                    )

                    # 1. Missing client_secret -> 401 invalid_client (and code is NOT consumed)
                    st_miss, _, raw_miss = await _asgi_request(
                        app,
                        "POST",
                        "/oauth/token",
                        body=urlencode(
                            {
                                "grant_type": "authorization_code",
                                "code": code,
                                "client_id": cid,
                                "redirect_uri": cb_uri,
                                "code_verifier": verifier,
                            }
                        ).encode("utf-8"),
                        headers={"Content-Type": "application/x-www-form-urlencoded"},
                    )
                    self.assertEqual(st_miss, 401, raw_miss.decode("utf-8", "replace"))
                    self.assertEqual(json.loads(raw_miss)["error"], "invalid_client")

                    # 2. Wrong client_secret -> 401 invalid_client
                    st_bad, _, _ = await _asgi_request(
                        app,
                        "POST",
                        "/oauth/token",
                        body=urlencode(
                            {
                                "grant_type": "authorization_code",
                                "code": code,
                                "client_id": cid,
                                "client_secret": "lagk_cs_" + "0" * 64,
                                "redirect_uri": cb_uri,
                                "code_verifier": verifier,
                            }
                        ).encode("utf-8"),
                        headers={"Content-Type": "application/x-www-form-urlencoded"},
                    )
                    self.assertEqual(st_bad, 401)

                    # 3. Wrong method (Basic instead of post) -> 401 invalid_client
                    basic_val = base64.b64encode(f"{cid}:{csec}".encode("utf-8")).decode("ascii")
                    st_mism, _, _ = await _asgi_request(
                        app,
                        "POST",
                        "/oauth/token",
                        body=urlencode(
                            {
                                "grant_type": "authorization_code",
                                "code": code,
                                "redirect_uri": cb_uri,
                                "code_verifier": verifier,
                            }
                        ).encode("utf-8"),
                        headers={
                            "Content-Type": "application/x-www-form-urlencoded",
                            "Authorization": f"Basic {basic_val}",
                        },
                    )
                    self.assertEqual(st_mism, 401)

                    # 4. Dual authentication (Basic + body client_secret) -> 400 invalid_request
                    st_dual, _, raw_dual = await _asgi_request(
                        app,
                        "POST",
                        "/oauth/token",
                        body=urlencode(
                            {
                                "grant_type": "authorization_code",
                                "code": code,
                                "client_id": cid,
                                "client_secret": csec,
                                "redirect_uri": cb_uri,
                                "code_verifier": verifier,
                            }
                        ).encode("utf-8"),
                        headers={
                            "Content-Type": "application/x-www-form-urlencoded",
                            "Authorization": f"Basic {basic_val}",
                        },
                    )
                    self.assertEqual(st_dual, 400)
                    self.assertEqual(json.loads(raw_dual)["error"], "invalid_request")

                    # 5. Valid client_secret_post + PKCE S256 -> 200 OK
                    st_ok, _, raw_ok = await _asgi_request(
                        app,
                        "POST",
                        "/oauth/token",
                        body=urlencode(
                            {
                                "grant_type": "authorization_code",
                                "code": code,
                                "client_id": cid,
                                "client_secret": csec,
                                "redirect_uri": cb_uri,
                                "code_verifier": verifier,
                            }
                        ).encode("utf-8"),
                        headers={"Content-Type": "application/x-www-form-urlencoded"},
                    )
                    self.assertEqual(st_ok, 200, raw_ok.decode("utf-8", "replace"))
                    toks = json.loads(raw_ok)
                    rt = toks["refresh_token"]

                    # 6. Refresh token WITHOUT client_id/client_secret -> 401 invalid_client (no bypass!)
                    st_r_omit, _, _ = await _asgi_request(
                        app,
                        "POST",
                        "/oauth/token",
                        body=urlencode({"grant_type": "refresh_token", "refresh_token": rt}).encode("utf-8"),
                        headers={"Content-Type": "application/x-www-form-urlencoded"},
                    )
                    self.assertEqual(st_r_omit, 401)

                    # 7. Refresh token with wrong client_secret -> 401 (does NOT destroy refresh token)
                    st_r_bad, _, _ = await _asgi_request(
                        app,
                        "POST",
                        "/oauth/token",
                        body=urlencode(
                            {
                                "grant_type": "refresh_token",
                                "refresh_token": rt,
                                "client_id": cid,
                                "client_secret": "wrong",
                            }
                        ).encode("utf-8"),
                        headers={"Content-Type": "application/x-www-form-urlencoded"},
                    )
                    self.assertEqual(st_r_bad, 401)

                    # 8. Refresh token with valid client_secret_post -> 200 OK
                    st_r_ok, _, raw_r_ok = await _asgi_request(
                        app,
                        "POST",
                        "/oauth/token",
                        body=urlencode(
                            {
                                "grant_type": "refresh_token",
                                "refresh_token": rt,
                                "client_id": cid,
                                "client_secret": csec,
                            }
                        ).encode("utf-8"),
                        headers={"Content-Type": "application/x-www-form-urlencoded"},
                    )
                    self.assertEqual(st_r_ok, 200, raw_r_ok.decode("utf-8", "replace"))
                    self.assertTrue(json.loads(raw_r_ok)["access_token"].startswith("lagk_at_"))
                finally:
                    store.close()

        asyncio.run(_run())

    def test_client_secret_basic_dcr_and_rfc6749_basic_auth(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_dcr_basic_") as td:
                app, store, _tok = self._make_oauth_app(td)
                try:
                    cb_uri = "https://client.example/cb"
                    st, _, raw = await _asgi_request(
                        app,
                        "POST",
                        "/oauth/register",
                        body=json.dumps(
                            {
                                "client_name": "BasicClient",
                                "redirect_uris": [cb_uri],
                                "token_endpoint_auth_method": "client_secret_basic",
                            }
                        ).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                    )
                    self.assertEqual(st, 201)
                    reg = json.loads(raw)
                    self.assertEqual(reg["token_endpoint_auth_method"], "client_secret_basic")
                    cid, csec = reg["client_id"], reg["client_secret"]
                    verifier, challenge = _pkce_pair()
                    code = store.create_code(
                        client_id=cid,
                        redirect_uri=cb_uri,
                        code_challenge=challenge,
                        resource="https://gw.example/mcp",
                        scope="mcp:tools",
                    )

                    # Reject body post for basic-registered client with WWW-Authenticate: Basic
                    st_post, hdr_post, _ = await _asgi_request(
                        app,
                        "POST",
                        "/oauth/token",
                        body=urlencode(
                            {
                                "grant_type": "authorization_code",
                                "code": code,
                                "client_id": cid,
                                "client_secret": csec,
                                "redirect_uri": cb_uri,
                                "code_verifier": verifier,
                            }
                        ).encode("utf-8"),
                        headers={"Content-Type": "application/x-www-form-urlencoded"},
                    )
                    self.assertEqual(st_post, 401)
                    self.assertIn("Basic", hdr_post.get("www-authenticate", ""))

                    # Reject malformed Basic header
                    st_badb, _, _ = await _asgi_request(
                        app,
                        "POST",
                        "/oauth/token",
                        body=urlencode({"grant_type": "authorization_code", "code": code}).encode("utf-8"),
                        headers={
                            "Content-Type": "application/x-www-form-urlencoded",
                            "Authorization": "Basic !!!not-base64!!!",
                        },
                    )
                    self.assertEqual(st_badb, 401)

                    # Valid RFC 6749 URL-encoded Basic auth (with matching client_id in body, no body secret) -> 200 OK
                    enc_basic = base64.b64encode(f"{quote_plus(cid)}:{quote_plus(csec)}".encode("utf-8")).decode("ascii")
                    st_ok, _, raw_ok = await _asgi_request(
                        app,
                        "POST",
                        "/oauth/token",
                        body=urlencode(
                            {
                                "grant_type": "authorization_code",
                                "code": code,
                                "client_id": cid,
                                "redirect_uri": cb_uri,
                                "code_verifier": verifier,
                            }
                        ).encode("utf-8"),
                        headers={
                            "Content-Type": "application/x-www-form-urlencoded",
                            "Authorization": f"Basic {enc_basic}",
                        },
                    )
                    self.assertEqual(st_ok, 200, raw_ok.decode("utf-8", "replace"))
                    rt = json.loads(raw_ok)["refresh_token"]

                    # Refresh with valid Basic auth -> 200 OK
                    st_ref, _, raw_ref = await _asgi_request(
                        app,
                        "POST",
                        "/oauth/token",
                        body=urlencode({"grant_type": "refresh_token", "refresh_token": rt}).encode("utf-8"),
                        headers={
                            "Content-Type": "application/x-www-form-urlencoded",
                            "Authorization": f"Basic {enc_basic}",
                        },
                    )
                    self.assertEqual(st_ref, 200, raw_ref.decode("utf-8", "replace"))
                finally:
                    store.close()

        asyncio.run(_run())

    def test_unsupported_auth_method_rejected_and_legacy_db_migrates(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_dcr_mig_") as td:
                db_path = Path(td) / "oauth.db"
                # Seed a legacy 4-column oauth_clients table before opening OAuthStore
                conn = sqlite3.connect(str(db_path))
                try:
                    conn.execute(
                        """
                        CREATE TABLE oauth_clients (
                            client_id TEXT PRIMARY KEY,
                            client_name TEXT NOT NULL,
                            redirect_uris_json TEXT NOT NULL,
                            created_at REAL NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        "INSERT INTO oauth_clients VALUES (?,?,?,?)",
                        ("lagk_cli_legacy123", "LegacyPublic", '["https://legacy.example/cb"]', 1700000000.0),
                    )
                    conn.commit()
                finally:
                    conn.close()

                app, store, _tok = self._make_oauth_app(td)
                try:
                    legacy = store.get_client("lagk_cli_legacy123")
                    self.assertIsNotNone(legacy)
                    assert legacy is not None
                    self.assertEqual(legacy["token_endpoint_auth_method"], "none")
                    self.assertEqual(legacy["client_secret_hash"], "")

                    # Unsupported token_endpoint_auth_method -> 400 invalid_client_metadata
                    st_unsup, _, raw_unsup = await _asgi_request(
                        app,
                        "POST",
                        "/oauth/register",
                        body=json.dumps(
                            {
                                "client_name": "BadAuth",
                                "redirect_uris": ["https://client.example/cb"],
                                "token_endpoint_auth_method": "private_key_jwt",
                            }
                        ).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                    )
                    self.assertEqual(st_unsup, 400)
                    self.assertEqual(json.loads(raw_unsup)["error"], "invalid_client_metadata")

                    # Explicit none -> public client without client_secret
                    st_pub, _, raw_pub = await _asgi_request(
                        app,
                        "POST",
                        "/oauth/register",
                        body=json.dumps(
                            {
                                "client_name": "PubClient",
                                "redirect_uris": ["https://client.example/cb"],
                                "token_endpoint_auth_method": "none",
                            }
                        ).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                    )
                    self.assertEqual(st_pub, 201)
                    pub_reg = json.loads(raw_pub)
                    self.assertEqual(pub_reg["token_endpoint_auth_method"], "none")
                    self.assertNotIn("client_secret", pub_reg)
                finally:
                    store.close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
