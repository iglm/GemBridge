"""Tests for additive resume-bundle freshness fields on collab_board."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

from gateway.collab_store import CollabStore


class TestCollabResumeFreshness(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="gb_resume_fresh_")
        self.db = Path(self._td.name) / "collab.db"
        self.store = CollabStore(self.db)

    def tearDown(self) -> None:
        self.store.close()
        self._td.cleanup()

    def _handoff(self, age_sec: float) -> None:
        self.store.post_message(
            body="handoff body", kind="handoff", author="agent-a", principal_id="oauth:test"
        )
        past = time.time() - age_sec
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("UPDATE collab_posts SET created_at = ? WHERE kind = 'handoff'", (past,))
            conn.commit()
        finally:
            conn.close()

    def test_fresh_handoff_not_stale(self) -> None:
        self._handoff(age_sec=60)
        bundle = self.store.get_resume_bundle()
        self.assertFalse(bundle["stale"])
        self.assertGreaterEqual(bundle["latest_handoff_age_sec"], 55)
        self.assertLessEqual(bundle["latest_handoff_age_sec"], 120)
        self.assertEqual(bundle["stale_after_sec"], 86400.0)
        self.assertAlmostEqual(bundle["generated_at"], time.time(), delta=30)
        self.assertEqual(bundle["latest_handoff"]["body"], "handoff body")

    def test_old_handoff_stale_by_default(self) -> None:
        self._handoff(age_sec=3 * 86400)
        bundle = self.store.get_resume_bundle()
        self.assertTrue(bundle["stale"])
        self.assertGreater(bundle["latest_handoff_age_sec"], 86400)

    def test_custom_threshold(self) -> None:
        self._handoff(age_sec=3600)
        self.assertTrue(self.store.get_resume_bundle(stale_after_sec=60)["stale"])
        fresh = self.store.get_resume_bundle(stale_after_sec=7200)
        self.assertFalse(fresh["stale"])
        self.assertEqual(fresh["stale_after_sec"], 7200.0)

    def test_no_handoff_is_stale_with_null_age(self) -> None:
        bundle = self.store.get_resume_bundle()
        self.assertIsNone(bundle["latest_handoff"])
        self.assertIsNone(bundle["latest_handoff_age_sec"])
        self.assertTrue(bundle["stale"])
        self.assertEqual(bundle["leases_expiring_soon_count"], 0)

    def test_leases_expiring_soon_counted(self) -> None:
        self.store.claim_lease(
            paths=["src/a.py"], owner_principal="oauth:test", owner_author="agent-a", ttl_sec=3600
        )
        self.store.claim_lease(
            paths=["src/b.py"], owner_principal="oauth:test", owner_author="agent-a", ttl_sec=3600
        )
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                "UPDATE file_leases SET lease_until = ? WHERE path_key LIKE '%a.py'",
                (time.time() + 120,),
            )
            conn.commit()
        finally:
            conn.close()
        bundle = self.store.get_resume_bundle()
        self.assertEqual(len(bundle["active_leases"]), 2)
        self.assertEqual(bundle["leases_expiring_soon_count"], 1)

    def test_invalid_threshold_rejected(self) -> None:
        for bad in (-1, float("nan"), float("inf"), "60", True, 10**9):
            with self.assertRaises(ValueError, msg=f"stale_after_sec={bad!r}"):
                self.store.get_resume_bundle(stale_after_sec=bad)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
