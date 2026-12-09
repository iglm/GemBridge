"""Tests for the optional structured blocker inbox / verification gate on collab_board."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

from gateway.collab_store import CollabStore
from gateway.mcp_server import MCP_TOOL_DEFINITIONS

BLOCKED = {
    "blocked_by": "waiting on API key from the account owner",
    "unblocked_by": "account owner provides the key",
    "advances_while_blocked": "docs and tests can proceed",
}
DONE = {
    "diff": "gateway/collab_store.py +42/-3",
    "tests": "pytest tests/test_collab_structured_gate.py: all passed",
    "risks": "none known; opt-in only",
    "next_step": "reviewer checks the inbox ordering",
}


class TestCollabStructuredGate(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="gb_structured_gate_")
        self.store = CollabStore(Path(self._td.name) / "collab.db")

    def tearDown(self) -> None:
        self.store.close()
        self._td.cleanup()

    def _post(self, **kwargs):
        kwargs.setdefault("author", "agent-a")
        kwargs.setdefault("principal_id", "oauth:test")
        return self.store.post_message(**kwargs)

    def test_free_form_posts_unchanged_by_default(self) -> None:
        res = self._post(body="finished the thing", kind="done")
        self.assertEqual(res["post"]["structured"], {})
        res = self._post(body="stuck", kind="blocked")
        self.assertEqual(res["post"]["kind"], "blocked")
        self.assertEqual(res["post"]["structured"], {})

    def test_structured_blocked_and_done_round_trip(self) -> None:
        res = self._post(body="blocked on key", kind="blocked", structured=dict(BLOCKED))
        self.assertEqual(res["post"]["structured"], BLOCKED)
        res = self._post(body="shipped", kind="done", structured=dict(DONE), require_structured=True)
        self.assertEqual(res["post"]["structured"], DONE)
        items = self.store.read_posts(kind="done")["items"]
        self.assertEqual(items[-1]["structured"], DONE)

    def test_require_structured_rejects_missing_object(self) -> None:
        with self.assertRaisesRegex(ValueError, "blocked_by"):
            self._post(body="stuck", kind="blocked", require_structured=True)
        with self.assertRaisesRegex(ValueError, "next_step"):
            self._post(body="done", kind="done", require_structured=True)
        # The gate only applies to blocked/done; other kinds stay free-form.
        self._post(body="note", kind="finding", require_structured=True)

    def test_incomplete_or_unknown_fields_rejected_actionably(self) -> None:
        incomplete = dict(BLOCKED)
        del incomplete["unblocked_by"]
        with self.assertRaisesRegex(ValueError, "unblocked_by"):
            self._post(body="stuck", kind="blocked", structured=incomplete)
        with self.assertRaisesRegex(ValueError, "risks"):
            self._post(body="done", kind="done", structured={**DONE, "risks": "  "})
        with self.assertRaisesRegex(ValueError, "unknown.*eta"):
            self._post(body="stuck", kind="blocked", structured={**BLOCKED, "eta": "soon"})
        with self.assertRaisesRegex(ValueError, "only supported"):
            self._post(body="note", kind="finding", structured=dict(BLOCKED))
        with self.assertRaisesRegex(ValueError, "must be an object"):
            self._post(body="stuck", kind="blocked", structured="blocked_by: x")  # type: ignore[arg-type]

    def test_blocker_inbox_oldest_first_with_age_and_scope(self) -> None:
        self._post(body="first blocker", kind="blocked", structured=dict(BLOCKED))
        self._post(body="a finding", kind="finding")
        self._post(body="second blocker", kind="blocked", structured=dict(BLOCKED))
        self._post(body="other scope", kind="blocked", scope="project:demo", structured=dict(BLOCKED))
        inbox = self.store.blocker_inbox(scope="global")
        self.assertEqual([i["body"] for i in inbox["items"]], ["first blocker", "second blocker"])
        self.assertTrue(all(i["age_sec"] >= 0 for i in inbox["items"]))
        self.assertEqual(inbox["items"][0]["structured"], BLOCKED)
        self.assertEqual(self.store.blocker_inbox()["count"], 3)

    def test_old_database_without_structured_column_is_migrated(self) -> None:
        db = Path(self._td.name) / "old.db"
        now = time.time()
        conn = sqlite3.connect(str(db))
        conn.execute(
            """
            CREATE TABLE collab_posts (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_id TEXT NOT NULL, scope TEXT NOT NULL DEFAULT 'global',
                kind TEXT NOT NULL DEFAULT 'finding', author TEXT NOT NULL,
                principal_id TEXT NOT NULL, trust_tier TEXT NOT NULL DEFAULT 'agent',
                to_author TEXT NOT NULL DEFAULT '', refs_json TEXT NOT NULL DEFAULT '[]',
                worktree_path TEXT NOT NULL DEFAULT '', branch TEXT NOT NULL DEFAULT '',
                body TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO collab_posts (thread_id, author, principal_id, body, created_at, expires_at)"
            " VALUES ('default', 'agent-a', 'oauth:test', 'legacy post', ?, ?)",
            (now, now + 86400),
        )
        conn.commit()
        conn.close()

        store = CollabStore(db)
        try:
            items = store.read_posts()["items"]
            self.assertEqual(items[0]["body"], "legacy post")
            self.assertEqual(items[0]["structured"], {})
            res = store.post_message(
                body="new blocker", kind="blocked", structured=dict(BLOCKED),
                author="agent-a", principal_id="oauth:test",
            )
            self.assertEqual(res["post"]["structured"], BLOCKED)
        finally:
            store.close()

    def test_mcp_schema_exposes_blockers_action_and_gate_fields(self) -> None:
        tool = next(t for t in MCP_TOOL_DEFINITIONS if t["name"] == "collab_board")
        props = tool["inputSchema"]["properties"]
        self.assertIn("blockers", props["action"]["enum"])
        self.assertIn("blocked", props["kind"]["enum"])
        self.assertIn("structured", props)
        self.assertIn("require_structured", props)


if __name__ == "__main__":
    unittest.main()
