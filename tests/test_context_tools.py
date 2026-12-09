"""Tests for context_tools: selector, checkpoint diff/rollback, resume."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from context_tools import (build_resume_cards, create_checkpoint,
                           diff_checkpoint, estimate_tokens,
                           opening_brief_text, render_cards_html,
                           rollback, select_context)


class SelectorTests(unittest.TestCase):
    def _tree(self, td: str) -> Path:
        root = Path(td)
        (root / "auth.py").write_text("def login():\n    return 'auth token'\n" * 5)
        (root / "notes.md").write_text("unrelated shopping list\n")
        (root / ".env").write_text("SECRET=should-never-be-selected\n")
        (root / "blob.bin").write_bytes(b"\x00\x01\x02")
        return root

    def test_query_ranks_relevant_and_skips_secrets(self):
        with tempfile.TemporaryDirectory() as td:
            sel = select_context(self._tree(td), query="auth token",
                                 token_budget=10_000)
            paths = [s["path"] for s in sel["selected"]]
            self.assertEqual(paths[0], "auth.py")
            self.assertNotIn(".env", paths)
            self.assertNotIn("blob.bin", paths)

    def test_budget_is_respected(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._tree(td)
            (root / "big.py").write_text("auth " * 5000)
            sel = select_context(root, query="auth", token_budget=50)
            self.assertLessEqual(sel["total_tokens"], 50)

    def test_estimate_tokens_positive(self):
        self.assertGreaterEqual(estimate_tokens("x"), 1)


class CheckpointTests(unittest.TestCase):
    def test_diff_and_rollback_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.txt").write_text("one\n")
            ck = create_checkpoint(root, ["a.txt", "new.txt"], label="base")
            (root / "a.txt").write_text("two\n")
            (root / "new.txt").write_text("created later\n")
            diff = diff_checkpoint(root, ck["id"])
            self.assertIn("-one", diff)
            self.assertIn("+two", diff)
            result = rollback(root, ck["id"])
            self.assertEqual((root / "a.txt").read_text(), "one\n")
            self.assertFalse((root / "new.txt").exists())
            self.assertIn("a.txt", result["restored"])
            # rollback itself is reversible via its safety checkpoint
            rollback(root, result["safety_checkpoint"])
            self.assertEqual((root / "a.txt").read_text(), "two\n")

    def test_path_escape_refused(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                create_checkpoint(td, ["../outside.txt"])

    def test_unknown_checkpoint_fails_loud(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(FileNotFoundError):
                diff_checkpoint(td, "nope")


class ResumeTests(unittest.TestCase):
    def test_cards_from_snapshots(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            queue = {"batches": {"B1": [
                {"mission_id": "M1", "title": "Ship it", "status": "en-curso"},
                {"mission_id": "M2", "title": "Wait", "status": "bloqueada",
                 "blocker": {"reason": "needs review"}}]}}
            memory = {"entries": [
                {"kind": "decision", "summary": "Use SQLite later"}]}
            (root / "q.json").write_text(json.dumps(queue))
            (root / "m.json").write_text(json.dumps(memory))
            resume = build_resume_cards(root / "q.json", root / "m.json")
            self.assertEqual(resume["active"], 1)
            self.assertEqual(resume["blocked"], 1)
            self.assertIn("Use SQLite later", opening_brief_text(resume))
            self.assertIn("resume-card", render_cards_html(resume))

    def test_corrupt_and_missing_warn_not_crash(self):
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "q.json"
            bad.write_text("{nope")
            resume = build_resume_cards(bad, Path(td) / "missing.json")
            self.assertEqual(len(resume["warnings"]), 2)
            self.assertEqual(resume["active"], 0)


if __name__ == "__main__":
    unittest.main()
