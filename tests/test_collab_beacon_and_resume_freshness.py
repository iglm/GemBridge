"""Tests for the zero-SQLite in-memory beacon ring, async activity overlay,
GET /v1/spec flush consistency, and hardened PR #34 resume-bundle freshness fields."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import math
from pathlib import Path
import secrets
import sqlite3
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest.mock import patch

from starlette.applications import Starlette

from gateway import task_gateway
from gateway.collab_store import (
    CollabStore,
    DEFAULT_RESUME_STALE_AFTER_SEC,
    LEASE_EXPIRING_SOON_SEC,
    LEASE_RENEW_FLOOR_SEC,
    MAX_RESUME_STALE_AFTER_SEC,
)
from gateway.routes import state as state_routes


async def _asgi_request(
    app: Starlette,
    method: str,
    path: str,
    *,
    body: bytes = b"",
    headers: dict[str, str] | None = None,
    query: str = "",
    port: int = 18961,
) -> tuple[int, dict[str, str], bytes]:
    hdrs: list[tuple[bytes, bytes]] = [(b"host", f"127.0.0.1:{port}".encode("ascii"))]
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
        "server": ("127.0.0.1", port),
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


async def _asgi_json(
    app: Starlette,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
    query: str = "",
    port: int = 18961,
) -> tuple[int, dict[str, str], Any]:
    req_headers = dict(headers or {})
    raw_body = b""
    if payload is not None:
        raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    st, rh, raw = await _asgi_request(
        app,
        method,
        path,
        body=raw_body,
        headers=req_headers,
        query=query,
        port=port,
    )
    parsed = json.loads(raw.decode("utf-8")) if raw else None
    return st, rh, parsed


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
            raise RuntimeError(f"Unexpected lifespan startup event: {started!r}")
        yield
    finally:
        await in_q.put({"type": "lifespan.shutdown"})
        stopped = await asyncio.wait_for(out_q.get(), timeout=10.0)
        await asyncio.wait_for(task, timeout=10.0)
        if stopped.get("type") != "lifespan.shutdown.complete":
            raise RuntimeError(f"Unexpected lifespan shutdown event: {stopped!r}")


def _make_app(
    home: Path,
    workspace: Path,
    token: str,
    *,
    profile: str = "power",
    port: int = 18961,
) -> Starlette:
    return task_gateway.create_app(
        home_dir=home,
        env_overrides={
            "TASK_GATEWAY_TOKEN": token,
            "TASK_GATEWAY_WORKSPACE_ROOT": str(workspace),
            "TASK_GATEWAY_SECURITY_PROFILE": profile,
            "TASK_GATEWAY_PORT": str(port),
            "TASK_GATEWAY_ALLOW_DESKTOP_HANDOFF": "0",
            "TASK_GATEWAY_ALLOW_SETUP_UI": "0",
            "TASK_GATEWAY_TRUSTED_PROXY_HOPS": "1",
        },
    )


class TestBeaconRingAndAsyncOverlay(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="gb_beacon_ring_")
        self.db = Path(self._td.name) / "collab.db"
        self.store = CollabStore(self.db)

    def tearDown(self) -> None:
        self.store.close()
        self._td.cleanup()

    def test_zero_sqlite_read_your_writes_across_async_activity_and_handoff(self) -> None:
        # Cold empty store returns None with 0 SQLite queries
        with patch.object(self.store, "_connect", side_effect=AssertionError("beacon must not hit SQLite")):
            self.assertIsNone(self.store.get_hot_handoff_beacon())

        # Pause the background writer BEFORE it opens SQLite so the item stays in _act_pending / _act_inflight
        entered_write = threading.Event()
        allow_write = threading.Event()
        orig_write = self.store._write_activity_rows_locked

        def _gated_write(rows, *, inflight_id=None):
            entered_write.set()
            allow_write.wait(timeout=5.0)
            return orig_write(rows, inflight_id=inflight_id)

        with patch.object(self.store, "_write_activity_rows_locked", side_effect=_gated_write):
            self.store.record_activity_async(
                action="files_patch",
                author="agent-async",
                principal_id="oauth:a",
                scope="project:demo",
                paths=["app.py"],
                summary="patched app.py",
            )
            # Immediate read-your-writes WITHOUT waiting for flush and WITHOUT touching SQLite
            with patch.object(self.store, "_connect", side_effect=AssertionError("beacon must not hit SQLite")):
                b1 = self.store.get_hot_handoff_beacon()
            self.assertIsNotNone(b1)
            assert b1 is not None
            self.assertFalse(b1["has_handoff"])
            self.assertEqual(b1["recent_activity_count"], 1)
            self.assertEqual(b1["last_actor"], "agent-async")
            self.assertEqual(b1["last_scope"], "project:demo")
            self.assertEqual(b1["last_action"], "files_patch")
            self.assertEqual(b1["last_age_min"], 0)

            self.assertTrue(entered_write.wait(timeout=3.0))
            allow_write.set()

        self.store.flush_pending_activity()

        # After commit to SQLite, still 0 SQLite I/O and exact same count (no double count)
        with patch.object(self.store, "_connect", side_effect=AssertionError("beacon must not hit SQLite")):
            b2 = self.store.get_hot_handoff_beacon()
        self.assertIsNotNone(b2)
        assert b2 is not None
        self.assertEqual(b2["recent_activity_count"], 1)
        self.assertEqual(b2["last_actor"], "agent-async")

        # Post a handoff and verify immediate 0-SQLite visibility
        res = self.store.post_message(
            body="ready for review",
            kind="handoff",
            scope="project:demo",
            thread_id="t-ring",
            author="agent-h",
            principal_id="oauth:h",
        )
        with patch.object(self.store, "_connect", side_effect=AssertionError("beacon must not hit SQLite")):
            b3 = self.store.get_hot_handoff_beacon()
        self.assertIsNotNone(b3)
        assert b3 is not None
        self.assertTrue(b3["has_handoff"])
        self.assertEqual(b3["handoff_seq"], res["seq"])
        self.assertEqual(b3["handoff_author"], "agent-h")
        self.assertEqual(b3["handoff_scope"], "project:demo")
        self.assertEqual(b3["handoff_thread"], "t-ring")
        self.assertEqual(b3["recent_activity_count"], 1)

    def test_atomic_handoff_pending_inflight_ring_no_double_count_or_visibility_gap(self) -> None:
        entered_first = threading.Event()
        release_first = threading.Event()
        first_seen = False
        orig_write = self.store._write_activity_rows_locked

        def _gated_write(rows, *, inflight_id=None):
            nonlocal first_seen
            if not first_seen:
                first_seen = True
                entered_first.set()
                release_first.wait(timeout=5.0)
            return orig_write(rows, inflight_id=inflight_id)

        with patch.object(self.store, "_write_activity_rows_locked", side_effect=_gated_write):
            self.store.record_activity_async(
                action="files_write",
                author="actor-1",
                principal_id="oauth:1",
                scope="project:p1",
            )
            self.assertTrue(entered_first.wait(timeout=3.0))

            # Batch 1 is now in _act_inflight (popped from _act_pending, not yet in _ring_activities).
            # Enqueue 2 more items into _act_pending concurrently.
            self.store.record_activity_async(
                action="files_patch",
                author="actor-2",
                principal_id="oauth:2",
                scope="project:p2",
            )
            self.store.record_activity_async(
                action="exec_tool",
                author="actor-3",
                principal_id="oauth:3",
                scope="project:p3",
            )

            with self.store._act_lock:
                self.assertEqual(len(self.store._act_inflight), 1)
                self.assertEqual(len(self.store._act_pending), 2)

            # Beacon overlays _ring_activities (0) + _act_inflight (1) + _act_pending (2) == 3
            with patch.object(self.store, "_connect", side_effect=AssertionError("beacon must not hit SQLite")):
                b_mid = self.store.get_hot_handoff_beacon()
            self.assertIsNotNone(b_mid)
            assert b_mid is not None
            self.assertEqual(b_mid["recent_activity_count"], 3)
            self.assertEqual(b_mid["last_actor"], "actor-3")
            self.assertEqual(b_mid["last_scope"], "project:p3")
            self.assertEqual(b_mid["last_action"], "exec_tool")

            release_first.set()

        self.store.flush_pending_activity()

        # After full commit: _act_inflight and _act_pending empty, _ring_activities has 3
        with self.store._act_lock:
            self.assertEqual(len(self.store._act_inflight), 0)
            self.assertEqual(len(self.store._act_pending), 0)
        with patch.object(self.store, "_connect", side_effect=AssertionError("beacon must not hit SQLite")):
            b_after = self.store.get_hot_handoff_beacon()
        self.assertIsNotNone(b_after)
        assert b_after is not None
        self.assertEqual(b_after["recent_activity_count"], 3)
        self.assertEqual(b_after["last_actor"], "actor-3")

        # Concurrent stress: counts observed during rapid async writes are monotonic and never drop or double-count
        stop_ev = threading.Event()
        observed: list[int] = []
        errors: list[BaseException] = []

        def _reader() -> None:
            try:
                while not stop_ev.is_set():
                    b = self.store.get_hot_handoff_beacon()
                    if b is not None:
                        observed.append(int(b["recent_activity_count"]))
            except BaseException as exc:
                errors.append(exc)

        rt = threading.Thread(target=_reader, daemon=True)
        rt.start()
        try:
            for i in range(30):
                self.store.record_activity_async(
                    action=f"step_{i}",
                    author="stress-bot",
                    principal_id="oauth:stress",
                    scope="project:stress",
                )
            self.store.flush_pending_activity()
        finally:
            stop_ev.set()
            rt.join(timeout=3.0)

        self.assertEqual(errors, [])
        self.assertTrue(observed)
        for prev, curr in zip(observed, observed[1:]):
            self.assertLessEqual(prev, curr, f"Count regressed: {prev} -> {curr}")
        self.assertLessEqual(max(observed), 33)
        final_b = self.store.get_hot_handoff_beacon()
        self.assertIsNotNone(final_b)
        assert final_b is not None
        self.assertEqual(final_b["recent_activity_count"], 33)

    def test_failed_sqlite_activity_write_never_pollutes_ring(self) -> None:
        with patch.object(
            self.store,
            "_write_activity_rows_locked",
            side_effect=sqlite3.OperationalError("simulated disk busy"),
        ):
            self.store.record_activity_async(
                action="files_patch",
                author="ghost-actor",
                principal_id="oauth:ghost",
                scope="project:ghost",
            )
            self.store.flush_pending_activity()

        with self.store._act_lock:
            self.assertEqual(len(self.store._act_inflight), 0)
            self.assertEqual(len(self.store._act_pending), 0)
        with patch.object(self.store, "_connect", side_effect=AssertionError("beacon must not hit SQLite")):
            self.assertIsNone(self.store.get_hot_handoff_beacon())

    def test_short_ttl_handoff_expiry_falls_back_to_older_unexpired_handoff(self) -> None:
        t0 = 1_750_000_000.0
        with patch("gateway.collab_store.time.time", return_value=t0):
            older = self.store.post_message(
                body="long-lived handoff",
                kind="handoff",
                scope="project:alpha",
                thread_id="t-old",
                author="agent-old",
                principal_id="oauth:old",
                ttl_hours=24.0,
            )
        with patch("gateway.collab_store.time.time", return_value=t0 + 60.0):
            newer = self.store.post_message(
                body="short 1h handoff",
                kind="handoff",
                scope="project:beta",
                thread_id="t-short",
                author="agent-short",
                principal_id="oauth:short",
                ttl_hours=1.0,
            )

        # 30 minutes after t0: short handoff is active and wins (0 SQLite queries)
        with (
            patch("gateway.collab_store.time.time", return_value=t0 + 1800.0),
            patch.object(self.store, "_connect", side_effect=AssertionError("beacon must not hit SQLite")),
        ):
            b_active = self.store.get_hot_handoff_beacon(max_age_hours=24.0)
        self.assertIsNotNone(b_active)
        assert b_active is not None
        self.assertEqual(b_active["handoff_seq"], newer["seq"])
        self.assertEqual(b_active["handoff_author"], "agent-short")
        self.assertEqual(b_active["handoff_thread"], "t-short")

        # 2 hours after t0: 1h handoff expired -> immediately falls back to older unexpired handoff (0 SQLite queries)
        with (
            patch("gateway.collab_store.time.time", return_value=t0 + 7200.0),
            patch.object(self.store, "_connect", side_effect=AssertionError("beacon must not hit SQLite")),
        ):
            b_fallback = self.store.get_hot_handoff_beacon(max_age_hours=24.0)
        self.assertIsNotNone(b_fallback)
        assert b_fallback is not None
        self.assertTrue(b_fallback["has_handoff"])
        self.assertEqual(b_fallback["handoff_seq"], older["seq"])
        self.assertEqual(b_fallback["handoff_author"], "agent-old")
        self.assertEqual(b_fallback["handoff_thread"], "t-old")
        self.assertEqual(b_fallback["handoff_age_min"], 120)

        # 25 hours after t0: both handoffs expired -> None (0 SQLite queries)
        with (
            patch("gateway.collab_store.time.time", return_value=t0 + 25.0 * 3600.0),
            patch.object(self.store, "_connect", side_effect=AssertionError("beacon must not hit SQLite")),
        ):
            self.assertIsNone(self.store.get_hot_handoff_beacon(max_age_hours=24.0))

    def test_max_age_hours_12_vs_24_and_gt_72h_sqlite_fallback(self) -> None:
        t0 = 1_750_000_000.0
        with patch("gateway.collab_store.time.time", return_value=t0):
            h = self.store.post_message(
                body="handoff at t0",
                kind="handoff",
                scope="project:win",
                thread_id="t-win",
                author="agent-win",
                principal_id="oauth:win",
                ttl_hours=240.0,
            )
            self.store.record_activity(
                action="files_write",
                author="agent-win",
                principal_id="oauth:win",
                scope="project:win",
            )

        # 15 hours later: visible in 24h window, invisible in 12h window (both 0 SQLite I/O)
        with (
            patch("gateway.collab_store.time.time", return_value=t0 + 15.0 * 3600.0),
            patch.object(self.store, "_connect", side_effect=AssertionError("beacon must not hit SQLite")),
        ):
            b24 = self.store.get_hot_handoff_beacon(max_age_hours=24.0)
            b12 = self.store.get_hot_handoff_beacon(max_age_hours=12.0)
        self.assertIsNotNone(b24)
        assert b24 is not None
        self.assertTrue(b24["has_handoff"])
        self.assertEqual(b24["handoff_seq"], h["seq"])
        self.assertEqual(b24["recent_activity_count"], 1)
        self.assertIsNone(b12)

        # 80 hours later: 24h returns None from memory; 96h (>72h) cleanly falls back to SQLite and finds handoff
        with patch("gateway.collab_store.time.time", return_value=t0 + 80.0 * 3600.0):
            with patch.object(self.store, "_connect", side_effect=AssertionError("<=72h must stay in memory")):
                self.assertIsNone(self.store.get_hot_handoff_beacon(max_age_hours=24.0))
            b96 = self.store.get_hot_handoff_beacon(max_age_hours=96.0)
        self.assertIsNotNone(b96)
        assert b96 is not None
        self.assertTrue(b96["has_handoff"])
        self.assertEqual(b96["handoff_seq"], h["seq"])

    def test_delete_clear_and_max_posts_prune_invalidation_resync(self) -> None:
        self.store.post_message(
            body="to be cleared",
            kind="handoff",
            author="agent-del",
            principal_id="oauth:del",
        )
        self.store.record_activity(
            action="files_patch",
            author="agent-del",
            principal_id="oauth:del",
        )
        b_before = self.store.get_hot_handoff_beacon()
        self.assertIsNotNone(b_before)
        assert b_before is not None
        self.assertTrue(b_before["has_handoff"])
        self.assertEqual(b_before["recent_activity_count"], 1)

        # Direct SQLite clear + explicit invalidation forces SQLite re-sync and restores complete rings
        conn = sqlite3.connect(str(self.db))
        try:
            conn.execute("DELETE FROM collab_posts")
            conn.execute("DELETE FROM activity_trail")
            conn.commit()
        finally:
            conn.close()

        self.store._invalidate_beacon_cache()
        self.assertFalse(self.store._ring_handoffs_complete)
        self.assertFalse(self.store._ring_activities_complete)

        self.assertIsNone(self.store.get_hot_handoff_beacon())
        self.assertTrue(self.store._ring_handoffs_complete)
        self.assertTrue(self.store._ring_activities_complete)
        # Re-seeded rings serve next beacon call with 0 SQLite queries
        with patch.object(self.store, "_connect", side_effect=AssertionError("re-seeded rings must not hit SQLite")):
            self.assertIsNone(self.store.get_hot_handoff_beacon())

        # max_posts pruning deletes oldest handoff and invalidates handoff ring cleanly
        pruned_db = Path(self._td.name) / "pruned.db"
        pstore = CollabStore(pruned_db, max_posts=100)
        try:
            pstore.post_message(
                body="oldest handoff",
                kind="handoff",
                author="agent-p",
                principal_id="oauth:p",
            )
            self.assertTrue(pstore.get_hot_handoff_beacon()["has_handoff"])  # type: ignore[index]
            for i in range(102):
                pstore.post_message(
                    body=f"filler finding {i}",
                    kind="finding",
                    author="agent-p",
                    principal_id="oauth:p",
                )
            # Oldest handoff was pruned by max_posts cap -> beacon must NOT report stale handoff
            self.assertIsNone(pstore.get_hot_handoff_beacon())
            self.assertTrue(pstore._ring_handoffs_complete)
        finally:
            pstore.close()

    def test_ring_activity_cap_200_with_pending_overlay(self) -> None:
        for i in range(200):
            self.store.record_activity(
                action=f"init_{i}",
                author="seed-bot",
                principal_id="oauth:seed",
            )
        entered = threading.Event()
        release = threading.Event()
        orig_write = self.store._write_activity_rows_locked

        def _gated(rows, *, inflight_id=None):
            entered.set()
            release.wait(timeout=5.0)
            return orig_write(rows, inflight_id=inflight_id)

        with patch.object(self.store, "_write_activity_rows_locked", side_effect=_gated):
            for i in range(5):
                self.store.record_activity_async(
                    action=f"extra_{i}",
                    author="extra-bot",
                    principal_id="oauth:extra",
                )
            with patch.object(self.store, "_connect", side_effect=AssertionError("beacon must not hit SQLite")):
                b_cap = self.store.get_hot_handoff_beacon()
            self.assertIsNotNone(b_cap)
            assert b_cap is not None
            self.assertEqual(b_cap["recent_activity_count"], 200)
            self.assertEqual(b_cap["last_action"], "extra_4")
            release.set()

        self.store.flush_pending_activity()
        b_post = self.store.get_hot_handoff_beacon()
        self.assertIsNotNone(b_post)
        assert b_post is not None
        self.assertEqual(b_post["recent_activity_count"], 200)
        self.assertEqual(b_post["last_action"], "extra_4")

    def test_get_spec_summary_flushes_pending_async_activity(self) -> None:
        release = threading.Event()
        orig_write = self.store._write_activity_rows_locked

        def _delayed_write(rows, *, inflight_id=None):
            release.wait(timeout=0.08)
            return orig_write(rows, inflight_id=inflight_id)

        with patch.object(self.store, "_write_activity_rows_locked", side_effect=_delayed_write):
            self.store.record_activity_async(
                action="files_patch",
                author="spec-racer",
                principal_id="oauth:racer",
                scope="project:demo",
                paths=["gateway/collab_store.py"],
                summary="updated ring",
            )
            # Without flush_pending_activity() inside get_spec_summary(), this would race and return []
            summary = self.store.get_spec_summary(project="project:demo", max_tokens=180)
        acts = summary.get("recent_activity") or []
        self.assertEqual(len(acts), 1)
        self.assertEqual(acts[0]["author"], "spec-racer")
        self.assertEqual(acts[0]["action"], "files_patch")


class TestResumeFreshnessUnit(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="gb_resume_fresh_")
        self.db = Path(self._td.name) / "collab.db"
        self.store = CollabStore(self.db)

    def tearDown(self) -> None:
        self.store.close()
        self._td.cleanup()

    def _set_handoff_created_at(self, ts: float) -> None:
        conn = sqlite3.connect(str(self.db))
        try:
            conn.execute("UPDATE collab_posts SET created_at = ? WHERE kind = 'handoff'", (ts,))
            conn.commit()
        finally:
            conn.close()

    def test_constants_and_auto_renewed_300s_lease_not_expiring_soon(self) -> None:
        self.assertEqual(DEFAULT_RESUME_STALE_AFTER_SEC, 86400.0)
        self.assertEqual(MAX_RESUME_STALE_AFTER_SEC, 7776000.0)
        self.assertEqual(LEASE_EXPIRING_SOON_SEC, 120.0)
        self.assertLess(LEASE_EXPIRING_SOON_SEC, LEASE_RENEW_FLOOR_SEC)

        now = 1_760_000_000.0
        with patch("gateway.collab_store.time.time", return_value=now):
            # Lease 1: claimed with 60s TTL, then auto-renewed by own write to 300s floor
            self.store.claim_lease(
                paths=["src/auto_renewed.py"],
                owner_principal="oauth:a",
                owner_author="agent-a",
                ttl_sec=60,
            )
            conflicts = self.store.check_write_conflicts(["src/auto_renewed.py"], "oauth:a")
            self.assertEqual(conflicts, [])

            # Lease 2: 90s remaining (<= 120s -> expiring soon)
            self.store.claim_lease(
                paths=["src/soon_90.py"],
                owner_principal="oauth:a",
                owner_author="agent-a",
                ttl_sec=90,
            )
            # Lease 3: exactly 120s remaining (<= 120s -> expiring soon)
            self.store.claim_lease(
                paths=["src/soon_120.py"],
                owner_principal="oauth:a",
                owner_author="agent-a",
                ttl_sec=120,
            )
            # Lease 4: 121s remaining (> 120s -> NOT expiring soon)
            self.store.claim_lease(
                paths=["src/ok_121.py"],
                owner_principal="oauth:a",
                owner_author="agent-a",
                ttl_sec=121,
            )

            bundle = self.store.get_resume_bundle()

        self.assertEqual(len(bundle["active_leases"]), 4)
        self.assertEqual(bundle["leases_expiring_soon_count"], 2)
        by_path = {lse["path_key"]: lse for lse in bundle["active_leases"]}
        self.assertEqual(by_path["src/auto_renewed.py"]["remaining_sec"], 300)

    def test_fresh_recent_activity_without_handoff_has_none_status_not_stale(self) -> None:
        t0 = 1_760_000_000.0
        with patch("gateway.collab_store.time.time", return_value=t0):
            self.store.record_activity(
                action="files_write",
                author="agent-a",
                principal_id="oauth:a",
                scope="project:demo",
            )
        with patch("gateway.collab_store.time.time", return_value=t0 + 45.8):
            bundle = self.store.get_resume_bundle()

        self.assertNotIn("stale", bundle)
        self.assertIsNone(bundle["latest_handoff"])
        self.assertIsNone(bundle["latest_handoff_age_sec"])
        self.assertEqual(bundle["latest_activity_age_sec"], 45)
        self.assertEqual(bundle["handoff_status"], "none")
        self.assertFalse(bundle["handoff_stale"])
        self.assertEqual(bundle["stale_after_sec"], 86400.0)
        self.assertEqual(bundle["generated_at"], round(t0 + 45.8, 3))
        self.assertEqual(bundle["leases_expiring_soon_count"], 0)

    def test_handoff_fresh_stale_boundary_rounding_and_zero_disable(self) -> None:
        t0 = 1_760_000_000.0
        with patch("gateway.collab_store.time.time", return_value=t0):
            self.store.post_message(
                body="handoff note",
                kind="handoff",
                author="agent-a",
                principal_id="oauth:a",
                ttl_hours=720.0,
            )

        # At t0 + 60.7s: integer age is 60, threshold is 60.0 -> MUST be fresh (no rounding contradiction!)
        with patch("gateway.collab_store.time.time", return_value=t0 + 60.7):
            b_exact = self.store.get_resume_bundle(stale_after_sec=60.0)
            b_below = self.store.get_resume_bundle(stale_after_sec=59.9)
        self.assertNotIn("stale", b_exact)
        self.assertEqual(b_exact["latest_handoff_age_sec"], 60)
        self.assertEqual(b_exact["stale_after_sec"], 60.0)
        self.assertEqual(b_exact["handoff_status"], "fresh")
        self.assertFalse(b_exact["handoff_stale"])
        self.assertEqual(b_below["latest_handoff_age_sec"], 60)
        self.assertEqual(b_below["handoff_status"], "stale")
        self.assertTrue(b_below["handoff_stale"])

        # At t0 + 61.0s with threshold 60.0 -> stale
        with patch("gateway.collab_store.time.time", return_value=t0 + 61.0):
            b_over = self.store.get_resume_bundle(stale_after_sec=60.0)
        self.assertEqual(b_over["latest_handoff_age_sec"], 61)
        self.assertEqual(b_over["handoff_status"], "stale")
        self.assertTrue(b_over["handoff_stale"])

        # 5 days later: default threshold marks stale, stale_after_sec=0 disables staleness, -0.0 normalizes to +0.0
        with patch("gateway.collab_store.time.time", return_value=t0 + 5.0 * 86400.0):
            b_old = self.store.get_resume_bundle()
            b_disabled = self.store.get_resume_bundle(stale_after_sec=0)
            b_neg_zero = self.store.get_resume_bundle(stale_after_sec=-0.0)
        self.assertEqual(b_old["handoff_status"], "stale")
        self.assertTrue(b_old["handoff_stale"])
        self.assertEqual(b_disabled["stale_after_sec"], 0.0)
        self.assertEqual(b_disabled["handoff_status"], "fresh")
        self.assertFalse(b_disabled["handoff_stale"])
        self.assertEqual(b_neg_zero["stale_after_sec"], 0.0)
        self.assertEqual(math.copysign(1.0, b_neg_zero["stale_after_sec"]), 1.0)
        self.assertEqual(b_neg_zero["handoff_status"], "fresh")
        self.assertFalse(b_neg_zero["handoff_stale"])

    def test_store_invalid_stale_after_sec_rejected(self) -> None:
        bad_values: list[Any] = [
            True,
            False,
            "",
            "   ",
            "60",
            "1_000",
            "abc",
            -1,
            -0.0001,
            float("nan"),
            float("inf"),
            float("-inf"),
            MAX_RESUME_STALE_AFTER_SEC + 1,
            10**9,
        ]
        for bad in bad_values:
            with self.subTest(stale_after_sec=bad):
                with self.assertRaises(ValueError):
                    self.store.get_resume_bundle(stale_after_sec=bad)  # type: ignore[arg-type]


class TestResumeFreshnessAndSpecHttpAsgi(unittest.TestCase):
    def test_http_resume_freshness_leases_and_strict_query_validation(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_resume_http_") as td:
                root = Path(td)
                home = root / "home"
                ws = root / "ws"
                ws.mkdir()
                token = secrets.token_hex(32)
                port = 18961
                app = _make_app(home, ws, token, profile="power", port=port)
                auth_hdr = {"Authorization": f"Bearer {token}", "X-GemBridge-Client": "agent-http"}

                async with _asgi_lifespan(app):
                    ctx = app.state.ctx

                    # 1. Empty board: missing stale_after_sec -> 200, default 86400.0, handoff_status="none"
                    st, _, d0 = await _asgi_json(app, "GET", "/v1/collab/resume", headers=auth_hdr, port=port)
                    self.assertEqual(st, 200, d0)
                    self.assertNotIn("stale", d0)
                    self.assertEqual(d0["handoff_status"], "none")
                    self.assertFalse(d0["handoff_stale"])
                    self.assertIsNone(d0["latest_handoff_age_sec"])
                    self.assertIsNone(d0["latest_activity_age_sec"])
                    self.assertEqual(d0["stale_after_sec"], 86400.0)
                    self.assertEqual(d0["leases_expiring_soon_count"], 0)
                    self.assertAlmostEqual(d0["generated_at"], time.time(), delta=10.0)

                    # 2. Fresh recent_activity without handoff -> handoff_status="none", handoff_stale=False, latest_activity_age_sec populated
                    ctx.collab.record_activity_async(
                        action="files_write",
                        author="agent-http",
                        principal_id="token:test",
                        scope="global",
                        summary="created file",
                    )
                    st, _, d_act = await _asgi_json(app, "GET", "/v1/collab/resume", headers=auth_hdr, port=port)
                    self.assertEqual(st, 200, d_act)
                    self.assertNotIn("stale", d_act)
                    self.assertEqual(d_act["handoff_status"], "none")
                    self.assertFalse(d_act["handoff_stale"])
                    self.assertIsNotNone(d_act["latest_activity_age_sec"])
                    self.assertGreaterEqual(d_act["latest_activity_age_sec"], 0)

                    # 3. Auto-renewed 300s lease NOT counted; <=120s lease IS counted
                    st, _, cl1 = await _asgi_json(
                        app,
                        "POST",
                        "/v1/collab/leases",
                        {"paths": ["src/renewed.py"], "ttl_sec": 60},
                        headers=auth_hdr,
                        port=port,
                    )
                    self.assertEqual(st, 200, cl1)
                    owner_pid = cl1["claimed"][0]["owner_principal"]
                    ctx.collab.check_write_conflicts(["src/renewed.py"], owner_pid)

                    st, _, cl2 = await _asgi_json(
                        app,
                        "POST",
                        "/v1/collab/leases",
                        {"paths": ["src/expiring.py"], "ttl_sec": 90},
                        headers=auth_hdr,
                        port=port,
                    )
                    self.assertEqual(st, 200, cl2)

                    st, _, d_lse = await _asgi_json(app, "GET", "/v1/collab/resume", headers=auth_hdr, port=port)
                    self.assertEqual(st, 200, d_lse)
                    self.assertEqual(len(d_lse["active_leases"]), 2)
                    self.assertEqual(d_lse["leases_expiring_soon_count"], 1)

                    # 4. Handoff freshness with custom threshold & stale_after_sec=0 disable
                    st, _, _ = await _asgi_json(
                        app,
                        "POST",
                        "/v1/collab/posts",
                        {"body": "handoff checkpoint", "kind": "handoff"},
                        headers=auth_hdr,
                        port=port,
                    )
                    self.assertEqual(st, 200)
                    conn = sqlite3.connect(str(ctx.collab.db_path))
                    try:
                        conn.execute(
                            "UPDATE collab_posts SET created_at = ? WHERE kind = 'handoff'",
                            (time.time() - 3600.0,),
                        )
                        conn.commit()
                    finally:
                        conn.close()

                    st, _, d_stale = await _asgi_json(
                        app, "GET", "/v1/collab/resume", query="stale_after_sec=60", headers=auth_hdr, port=port
                    )
                    self.assertEqual(st, 200, d_stale)
                    self.assertEqual(d_stale["handoff_status"], "stale")
                    self.assertTrue(d_stale["handoff_stale"])
                    self.assertEqual(d_stale["stale_after_sec"], 60.0)

                    st, _, d_fresh = await _asgi_json(
                        app, "GET", "/v1/collab/resume", query="stale_after_sec=7200", headers=auth_hdr, port=port
                    )
                    self.assertEqual(st, 200, d_fresh)
                    self.assertEqual(d_fresh["handoff_status"], "fresh")
                    self.assertFalse(d_fresh["handoff_stale"])
                    self.assertEqual(d_fresh["stale_after_sec"], 7200.0)

                    st, _, d_off = await _asgi_json(
                        app, "GET", "/v1/collab/resume", query="stale_after_sec=0", headers=auth_hdr, port=port
                    )
                    self.assertEqual(st, 200, d_off)
                    self.assertEqual(d_off["handoff_status"], "fresh")
                    self.assertFalse(d_off["handoff_stale"])
                    self.assertEqual(d_off["stale_after_sec"], 0.0)

                    # 5. Strict 400 rejection for malformed/invalid stale_after_sec query strings
                    bad_queries = [
                        "stale_after_sec=",
                        "stale_after_sec=%20%20%20",
                        "stale_after_sec=1_000",
                        "stale_after_sec=-0.0",
                        "stale_after_sec=-0",
                        "stale_after_sec=-1",
                        "stale_after_sec=nan",
                        "stale_after_sec=inf",
                        "stale_after_sec=-inf",
                        "stale_after_sec=abc",
                        "stale_after_sec=True",
                        "stale_after_sec=7776001",
                        "stale_after_sec=60&stale_after_sec=120",
                    ]
                    for bad_q in bad_queries:
                        with self.subTest(query=bad_q):
                            st, _, err_d = await _asgi_json(
                                app, "GET", "/v1/collab/resume", query=bad_q, headers=auth_hdr, port=port
                            )
                            self.assertEqual(st, 400, (bad_q, err_d))
                            self.assertFalse(err_d["ok"])
                            err_msg = str(err_d.get("error") or "")
                            self.assertIn("stale_after_sec", err_msg)
                            self.assertNotIn("could not convert", err_msg.lower())

        asyncio.run(_run())

    def test_http_spec_flushes_async_activity_and_offloads_shell_dialect(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_spec_flush_") as td:
                root = Path(td)
                home = root / "home"
                ws = root / "ws"
                ws.mkdir()
                token = secrets.token_hex(32)
                port = 18962
                app = _make_app(home, ws, token, profile="power", port=port)
                auth_hdr = {"Authorization": f"Bearer {token}", "X-GemBridge-Client": "agent-spec"}

                async with _asgi_lifespan(app):
                    ctx = app.state.ctx
                    loop_tid = threading.get_ident()
                    dialect_tids: list[int] = []
                    orig_dialect = state_routes._get_shell_dialect

                    def _spy_dialect(c):
                        dialect_tids.append(threading.get_ident())
                        return orig_dialect(c)

                    release = threading.Event()
                    orig_write = ctx.collab._write_activity_rows_locked

                    def _delayed_write(rows, *, inflight_id=None):
                        release.wait(timeout=0.06)
                        return orig_write(rows, inflight_id=inflight_id)

                    with (
                        patch.object(state_routes, "_get_shell_dialect", side_effect=_spy_dialect),
                        patch.object(ctx.collab, "_write_activity_rows_locked", side_effect=_delayed_write),
                    ):
                        ctx.collab.record_activity_async(
                            action="files_patch",
                            author="agent-spec-async",
                            principal_id="oauth:spec",
                            scope="global",
                            paths=["demo.py"],
                            summary="async spec flush check",
                        )
                        # Plain GET /v1/spec triggers auto_handoff -> beacon + get_spec_summary()
                        st1, _, sp1 = await _asgi_json(app, "GET", "/v1/spec", headers=auth_hdr, port=port)
                        self.assertEqual(st1, 200, sp1)
                        ah = sp1.get("auto_handoff") or {}
                        self.assertTrue(ah, sp1)
                        ah_acts = ah.get("recent_activity") or []
                        self.assertGreaterEqual(len(ah_acts), 1)
                        self.assertEqual(ah_acts[-1]["author"], "agent-spec-async")

                        # Enqueue another async event and call GET /v1/spec?include=memory immediately
                        ctx.collab.record_activity_async(
                            action="exec_tool",
                            author="agent-spec-mem",
                            principal_id="oauth:spec",
                            scope="global",
                            summary="include memory flush check",
                        )
                        st2, _, sp2 = await _asgi_json(
                            app, "GET", "/v1/spec", query="include=memory", headers=auth_hdr, port=port
                        )
                        self.assertEqual(st2, 200, sp2)
                        mem_acts = ((sp2.get("memory") or {}).get("collab") or {}).get("recent_activity") or []
                        self.assertTrue(
                            any(a.get("author") == "agent-spec-mem" for a in mem_acts),
                            f"Expected flushed async activity in ?include=memory, got: {mem_acts}",
                        )

                    # Verify _get_shell_dialect ran off the asyncio event loop thread
                    self.assertEqual(len(dialect_tids), 2)
                    for tid in dialect_tids:
                        self.assertNotEqual(tid, loop_tid)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
