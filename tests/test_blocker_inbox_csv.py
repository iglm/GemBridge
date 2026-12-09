"""Tests: blocker inbox (M8 top-3) and generic CSV ranges (M6 top-3, core)."""
from __future__ import annotations

import unittest
from datetime import datetime, timezone

from blocker_inbox import build_blocker_inbox, render_blocker_inbox_markdown
from context_tools.csv_table import compare_csv_to_ranges, profile_csv
from mission_queue import BatchQueue, MissionItem, MissionStatus


def _queue() -> BatchQueue:
    q = BatchQueue(queue_id="q1", domain="generic")
    for mid, since in [("M-old", "2026-12-07T00:00:00+00:00"),
                       ("M-new", "2026-12-09T00:00:00+00:00")]:
        q.add_mission(MissionItem(mission_id=mid, batch_id="B1", template_id="t",
                                  title=mid, objective="work",
                                  status=MissionStatus.LISTA, owner="agent-a"))
        q.transition("B1", mid, MissionStatus.BLOQUEADA, blocker_data={
            "reason": "waiting review", "unblocked_by": "reviewer",
            "advances_while_blocked": ["docs"], "since": since})
    return q


class BlockerInboxTests(unittest.TestCase):
    def test_sorted_by_age_with_owner_and_unblocker(self):
        inbox = build_blocker_inbox(
            _queue(), now=datetime(2026, 12, 9, 12, tzinfo=timezone.utc))
        self.assertEqual(inbox["blocked_total"], 2)
        self.assertEqual(inbox["items"][0]["mission_id"], "M-old")
        self.assertGreater(inbox["items"][0]["age_hours"], 48)
        self.assertEqual(inbox["items"][0]["unblocked_by"], "reviewer")
        self.assertIn("M-old", render_blocker_inbox_markdown(inbox))

    def test_empty_and_snapshot_dict(self):
        self.assertEqual(build_blocker_inbox({"batches": {}})["blocked_total"], 0)
        snap = {"batches": {"B": [{"mission_id": "X", "title": "x", "owner": "o",
                                   "status": "bloqueada", "blocker": {"reason": "r"}}]}}
        inbox = build_blocker_inbox(snap)
        self.assertEqual(inbox["incomplete_blockers"], 1)


class CsvTableTests(unittest.TestCase):
    CSV = "metric_a,metric_b,note\n5,50,hello\n7,,world\n"

    def test_profile_counts_and_numeric(self):
        p = profile_csv(self.CSV)
        self.assertEqual(p["rows"], 2)
        self.assertEqual(p["profile"]["metric_a"]["mean"], 6.0)
        self.assertEqual(p["profile"]["metric_b"]["empty"], 1)

    def test_compare_requires_source_and_marks_unverified(self):
        out = compare_csv_to_ranges(self.CSV, {
            "metric_a": {"min": 1, "max": 10, "source": "Example Manual 2026, table 2"}})
        by_col = {r["column"]: r for r in out["results"]}
        self.assertEqual(by_col["metric_a"]["status"], "within")
        self.assertEqual(by_col["metric_b"]["status"], "unverified")
        self.assertIsNone(by_col["metric_b"]["recommendation"])
        with self.assertRaises(ValueError):
            compare_csv_to_ranges(self.CSV, {"metric_a": {"min": 1, "max": 10}})

    def test_malformed_csv_fails_loud(self):
        with self.assertRaises(ValueError):
            profile_csv("a,b\n1\n")
        with self.assertRaises(ValueError):
            profile_csv("a,b\n")


if __name__ == "__main__":
    unittest.main()
