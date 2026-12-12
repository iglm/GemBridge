"""Regression tests for incremental polling cursors (`next_since_seq` / `has_more`)
across CollabStore, MemoryStore, REST endpoints, local UI bridge, and MCP."""

from __future__ import annotations

import asyncio
from pathlib import Path
import secrets
import sqlite3
import tempfile
import time
import unittest

from gateway.collab_store import CollabStore
from gateway.memory_store import MemoryStore
from tests.test_collab_structured_gate import _asgi_json, _asgi_lifespan, _make_app


class TestCollabCursorEdgeCases(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="gb_cursor_collab_")
        self.store = CollabStore(Path(self._td.name) / "collab.db")

    def tearDown(self) -> None:
        self.store.close()
        self._td.cleanup()

    def _post(self, **kwargs):
        kwargs.setdefault("author", "agent-a")
        kwargs.setdefault("principal_id", "oauth:test")
        return self.store.post_message(**kwargs)

    def test_empty_board_and_empty_filtered_cold_start(self) -> None:
        # Brand-new empty board: max_seq=0, next_since_seq=0, has_more=False.
        empty = self.store.read_posts(limit=2)
        self.assertEqual(empty["items"], [])
        self.assertEqual(empty["max_seq"], 0)
        self.assertEqual(empty["next_since_seq"], 0)
        self.assertFalse(empty["has_more"])

        # Another scope has posts, target scope is empty on initial since_seq=0 poll.
        other_seqs = [self._post(body=f"demo {i}", scope="project:demo")["seq"] for i in range(3)]
        cold = self.store.read_posts(scope="global", since_seq=0, limit=2)
        self.assertEqual(cold["items"], [])
        self.assertEqual(cold["max_seq"], other_seqs[-1])
        self.assertEqual(cold["next_since_seq"], other_seqs[-1])
        self.assertFalse(cold["has_more"])

        # Burst of >limit global posts arrives; following next_since_seq enters ASC paging with zero drops.
        global_seqs = [self._post(body=f"global {i}", scope="global")["seq"] for i in range(4)]
        p1 = self.store.read_posts(scope="global", since_seq=cold["next_since_seq"], limit=2)
        self.assertEqual([i["seq"] for i in p1["items"]], global_seqs[:2])
        self.assertEqual(p1["next_since_seq"], global_seqs[1])
        self.assertTrue(p1["has_more"])

        p2 = self.store.read_posts(scope="global", since_seq=p1["next_since_seq"], limit=2)
        self.assertEqual([i["seq"] for i in p2["items"]], global_seqs[2:])
        self.assertEqual(p2["next_since_seq"], global_seqs[-1])
        self.assertFalse(p2["has_more"])

    def test_non_empty_filtered_boundary_does_not_leak_other_scope_has_more(self) -> None:
        g1 = self._post(body="g1", scope="global")["seq"]
        g2 = self._post(body="g2", scope="global")["seq"]
        g3 = self._post(body="g3", scope="global")["seq"]
        other = self._post(body="other", scope="project:demo")["seq"]

        # Exact limit hit (2 items matching scope='global'), newer row exists only in project:demo.
        page = self.store.read_posts(scope="global", since_seq=g1, limit=2)
        self.assertEqual([i["seq"] for i in page["items"]], [g2, g3])
        self.assertEqual(page["next_since_seq"], g3)
        self.assertEqual(page["max_seq"], other)
        self.assertFalse(page["has_more"])

    def test_limit_bounds_and_huge_or_negative_since_seq(self) -> None:
        seqs = [self._post(body=f"p{i}")["seq"] for i in range(205)]

        # limit=1 single-item paging
        one = self.store.read_posts(since_seq=seqs[0], limit=1)
        self.assertEqual([i["seq"] for i in one["items"]], [seqs[1]])
        self.assertEqual(one["next_since_seq"], seqs[1])
        self.assertTrue(one["has_more"])

        # limit > 200 clamps to 200 and trims eff_limit + 1 accurately
        capped = self.store.read_posts(since_seq=seqs[0], limit=999)
        self.assertEqual(capped["count"], 200)
        self.assertEqual(capped["next_since_seq"], seqs[200])
        self.assertTrue(capped["has_more"])

        tail = self.store.read_posts(since_seq=capped["next_since_seq"], limit=200)
        self.assertEqual([i["seq"] for i in tail["items"]], seqs[201:])
        self.assertFalse(tail["has_more"])

        # Negative since_seq acts like 0 (latest window); > int64 max clamps cleanly without OverflowError
        neg = self.store.read_posts(since_seq=-42, limit=2)
        self.assertEqual([i["seq"] for i in neg["items"]], seqs[-2:])
        self.assertFalse(neg["has_more"])

        huge = self.store.read_posts(since_seq=1 << 80, limit=10)
        self.assertEqual(huge["items"], [])
        self.assertEqual(huge["next_since_seq"], (1 << 63) - 1)
        self.assertFalse(huge["has_more"])

    def test_ttl_expiry_between_polls_never_regresses_cursor(self) -> None:
        seqs = [self._post(body=f"ttl {i}")["seq"] for i in range(4)]
        first = self.store.read_posts(since_seq=seqs[0], limit=1)
        self.assertEqual(first["next_since_seq"], seqs[1])
        self.assertTrue(first["has_more"])

        # Expire every post in the table so max_seq drops to 0.
        conn = sqlite3.connect(str(self.store.db_path))
        try:
            conn.execute("UPDATE collab_posts SET expires_at = ?", (time.time() - 10.0,))
            conn.commit()
        finally:
            conn.close()

        after_expiry = self.store.read_posts(since_seq=first["next_since_seq"], limit=10)
        self.assertEqual(after_expiry["items"], [])
        self.assertEqual(after_expiry["max_seq"], 0)
        self.assertEqual(after_expiry["next_since_seq"], seqs[1])
        self.assertFalse(after_expiry["has_more"])

        # AUTOINCREMENT guarantees the next post gets seq > old max and is delivered cleanly.
        fresh_seq = self._post(body="fresh after expiry")["seq"]
        self.assertGreater(fresh_seq, seqs[-1])
        resumed = self.store.read_posts(since_seq=after_expiry["next_since_seq"], limit=10)
        self.assertEqual([i["seq"] for i in resumed["items"]], [fresh_seq])
        self.assertEqual(resumed["next_since_seq"], fresh_seq)
        self.assertFalse(resumed["has_more"])


class TestMemoryIncrementalCursor(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="gb_cursor_mem_")
        self.mem = MemoryStore(Path(self._td.name) / "memory.db")

    def tearDown(self) -> None:
        self._td.cleanup()

    def _save(self, title: str, **kwargs) -> int:
        kwargs.setdefault("content", f"content for {title}")
        kwargs.setdefault("author", "agent-a")
        kwargs.setdefault("principal_id", "oauth:test")
        res = self.mem.save_memory(title=title, **kwargs)
        return int(res["item"]["seq"])

    def test_incremental_paging_is_ascending_and_lossless_even_with_pinned(self) -> None:
        seqs = [
            self._save("mem-1", pinned=False),
            self._save("mem-2", pinned=False),
            self._save("mem-3", pinned=False),
            self._save("mem-4", pinned=False),
            self._save("mem-5-pinned", pinned=True, trust_tier="human"),
        ]

        # Incremental poll (query="", since_seq > 0) must return seq ASC, NOT pinned DESC / seq DESC.
        p1 = self.mem.search_memories(since_seq=seqs[0], limit=2)
        self.assertEqual([i["seq"] for i in p1["items"]], seqs[1:3])
        self.assertEqual(p1["max_seq"], seqs[-1])
        self.assertEqual(p1["next_since_seq"], seqs[2])
        self.assertTrue(p1["has_more"])

        p2 = self.mem.search_memories(since_seq=p1["next_since_seq"], limit=2)
        self.assertEqual([i["seq"] for i in p2["items"]], seqs[3:5])
        self.assertEqual(p2["next_since_seq"], seqs[-1])
        self.assertFalse(p2["has_more"])

        empty = self.mem.search_memories(since_seq=p2["next_since_seq"], limit=2)
        self.assertEqual(empty["items"], [])
        self.assertEqual(empty["next_since_seq"], seqs[-1])
        self.assertFalse(empty["has_more"])

        # Default browse (since_seq=0, query="") preserves pinned-first ordering and reports max returned seq.
        browse = self.mem.search_memories(limit=3)
        self.assertEqual(browse["items"][0]["seq"], seqs[-1])
        self.assertEqual(browse["next_since_seq"], seqs[-1])
        self.assertFalse(browse["has_more"])

        # Scope-filtered has_more ignores newer rows in other scopes.
        other_seq = self._save("other-scope", scope="project:demo")
        scoped = self.mem.search_memories(scope="global", since_seq=seqs[2], limit=2)
        self.assertEqual([i["seq"] for i in scoped["items"]], seqs[3:5])
        self.assertEqual(scoped["max_seq"], other_seq)
        self.assertEqual(scoped["next_since_seq"], seqs[-1])
        self.assertFalse(scoped["has_more"])

        # Empty filtered cold-start (since_seq=0) advances to snapshot max_seq cleanly.
        cold = self.mem.search_memories(scope="project:empty", since_seq=0, limit=2)
        self.assertEqual(cold["items"], [])
        self.assertEqual(cold["next_since_seq"], other_seq)
        self.assertFalse(cold["has_more"])

        # Huge since_seq clamps cleanly without OverflowError.
        huge = self.mem.search_memories(since_seq=1 << 80, limit=5)
        self.assertEqual(huge["items"], [])
        self.assertEqual(huge["next_since_seq"], (1 << 63) - 1)
        self.assertFalse(huge["has_more"])


class TestCursorEndToEndSurfaces(unittest.TestCase):
    def test_rest_ui_bridge_mcp_and_spec_expose_incremental_cursors(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="gb_cursor_e2e_") as td:
                root = Path(td)
                home = root / "home"
                ws = root / "ws"
                ws.mkdir()
                token = secrets.token_hex(32)
                port = 18949
                app = _make_app(home, ws, token, profile="power", port=port)
                auth_hdr = {"Authorization": f"Bearer {token}", "X-GemBridge-Client": "agent-cursor"}

                async with _asgi_lifespan(app):
                    # Seed 4 collab posts & 4 memories
                    post_seqs: list[int] = []
                    for i in range(1, 5):
                        st, _, res = await _asgi_json(
                            app,
                            "POST",
                            "/v1/collab/posts",
                            {"body": f"collab post {i}", "kind": "finding"},
                            headers=auth_hdr,
                            port=port,
                        )
                        self.assertEqual(st, 200, res)
                        post_seqs.append(int(res["seq"]))

                    mem_seqs: list[int] = []
                    for i in range(1, 5):
                        st, _, res = await _asgi_json(
                            app,
                            "POST",
                            "/v1/memory",
                            {"title": f"rule {i}", "content": f"body {i}"},
                            headers=auth_hdr,
                            port=port,
                        )
                        self.assertEqual(st, 200, res)
                        mem_seqs.append(int(res["item"]["seq"]))

                    # 1) REST /v1/collab/posts + huge since_seq returns 200 (not 500)
                    st, _, cp = await _asgi_json(
                        app,
                        "GET",
                        "/v1/collab/posts",
                        query=f"since_seq={post_seqs[0]}&limit=2",
                        headers=auth_hdr,
                        port=port,
                    )
                    self.assertEqual(st, 200, cp)
                    self.assertEqual([i["seq"] for i in cp["items"]], post_seqs[1:3])
                    self.assertEqual(cp["next_since_seq"], post_seqs[2])
                    self.assertTrue(cp["has_more"])

                    st_h, _, cp_h = await _asgi_json(
                        app,
                        "GET",
                        "/v1/collab/posts",
                        query=f"since_seq={1 << 80}&limit=2",
                        headers=auth_hdr,
                        port=port,
                    )
                    self.assertEqual(st_h, 200, cp_h)
                    self.assertEqual(cp_h["items"], [])
                    self.assertFalse(cp_h["has_more"])

                    # 2) Local UI bridge /_local/api/collab & /_local/api/memory
                    st_uc, _, uc = await _asgi_json(
                        app,
                        "GET",
                        "/_local/api/collab",
                        query=f"since_seq={post_seqs[0]}&limit=2",
                        port=port,
                    )
                    self.assertEqual(st_uc, 200, uc)
                    self.assertEqual([i["seq"] for i in uc["posts"]], post_seqs[1:3])
                    self.assertEqual(uc["next_since_seq"], post_seqs[2])
                    self.assertTrue(uc["has_more"])

                    st_um, _, um = await _asgi_json(
                        app,
                        "GET",
                        "/_local/api/memory",
                        query=f"since_seq={mem_seqs[0]}&limit=2",
                        port=port,
                    )
                    self.assertEqual(st_um, 200, um)
                    self.assertEqual([i["seq"] for i in um["items"]], mem_seqs[1:3])
                    self.assertEqual(um["next_since_seq"], mem_seqs[2])
                    self.assertTrue(um["has_more"])

                    # 3) REST /v1/memory + huge since_seq
                    st_m, _, mp = await _asgi_json(
                        app,
                        "GET",
                        "/v1/memory",
                        query=f"since_seq={mem_seqs[0]}&limit=2",
                        headers=auth_hdr,
                        port=port,
                    )
                    self.assertEqual(st_m, 200, mp)
                    self.assertEqual([i["seq"] for i in mp["items"]], mem_seqs[1:3])
                    self.assertEqual(mp["next_since_seq"], mem_seqs[2])
                    self.assertTrue(mp["has_more"])

                    st_mh, _, mp_h = await _asgi_json(
                        app,
                        "GET",
                        "/v1/memory",
                        query=f"since_seq={1 << 80}&limit=2",
                        headers=auth_hdr,
                        port=port,
                    )
                    self.assertEqual(st_mh, 200, mp_h)
                    self.assertEqual(mp_h["items"], [])
                    self.assertFalse(mp_h["has_more"])

                    # 4) /v1/spec documents next_since_seq & has_more
                    st_sp, _, sp = await _asgi_json(app, "GET", "/v1/spec", headers=auth_hdr, port=port)
                    self.assertEqual(st_sp, 200, sp)
                    eps = sp.get("endpoints") or {}
                    self.assertIn("next_since_seq", eps["GET /v1/collab/posts"])
                    self.assertIn("has_more", eps["GET /v1/collab/posts"])
                    self.assertIn("next_since_seq", eps["GET /v1/memory"])
                    self.assertIn("has_more", eps["GET /v1/memory"])

                    # 5) MCP tools/list schemas + tools/call structuredContent forwarding
                    st_l, _, lres = await _asgi_json(
                        app,
                        "POST",
                        "/mcp",
                        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                        headers=auth_hdr,
                        port=port,
                    )
                    self.assertEqual(st_l, 200, lres)
                    tools_by_name = {t["name"]: t for t in (lres["result"]["tools"] or [])}
                    cb_desc = tools_by_name["collab_board"]["inputSchema"]["properties"]["since_seq"]["description"]
                    mm_desc = tools_by_name["memory_manage"]["inputSchema"]["properties"]["since_seq"]["description"]
                    self.assertIn("next_since_seq", cb_desc)
                    self.assertIn("has_more", cb_desc)
                    self.assertIn("next_since_seq", mm_desc)
                    self.assertIn("has_more", mm_desc)

                    st_cb, _, cb_res = await _asgi_json(
                        app,
                        "POST",
                        "/mcp",
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": {
                                "name": "collab_board",
                                "arguments": {"action": "read", "since_seq": post_seqs[0], "limit": 2},
                            },
                        },
                        headers=auth_hdr,
                        port=port,
                    )
                    self.assertEqual(st_cb, 200, cb_res)
                    cb_sc = cb_res["result"]["structuredContent"]
                    self.assertEqual([i["seq"] for i in cb_sc["items"]], post_seqs[1:3])
                    self.assertEqual(cb_sc["next_since_seq"], post_seqs[2])
                    self.assertTrue(cb_sc["has_more"])

                    st_mm, _, mm_res = await _asgi_json(
                        app,
                        "POST",
                        "/mcp",
                        {
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "tools/call",
                            "params": {
                                "name": "memory_manage",
                                "arguments": {"action": "search", "since_seq": mem_seqs[0], "limit": 2},
                            },
                        },
                        headers=auth_hdr,
                        port=port,
                    )
                    self.assertEqual(st_mm, 200, mm_res)
                    mm_sc = mm_res["result"]["structuredContent"]
                    self.assertEqual([i["seq"] for i in mm_sc["items"]], mem_seqs[1:3])
                    self.assertEqual(mm_sc["next_since_seq"], mem_seqs[2])
                    self.assertTrue(mm_sc["has_more"])

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
