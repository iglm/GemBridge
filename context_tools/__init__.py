"""Context tools (casa core): selector, checkpoint diff/rollback, resume.

Generic, dependency-free utilities that any GemBridge user can adopt:
pick context within a token budget, see and undo changes per checkpoint,
and recover session state from queue/memory snapshots.
"""
from .selector import estimate_tokens, render_selection_markdown, select_context
from .diff_rollback import (create_checkpoint, diff_checkpoint,
                            list_checkpoints, rollback)
from .session_resume import (build_resume_cards, opening_brief_text,
                             render_cards_html, render_cards_markdown)
from .csv_table import compare_csv_to_ranges, profile_csv

__all__ = ["estimate_tokens", "render_selection_markdown", "select_context",
           "create_checkpoint", "diff_checkpoint", "list_checkpoints",
           "rollback", "build_resume_cards", "opening_brief_text",
           "render_cards_html", "render_cards_markdown",
           "profile_csv", "compare_csv_to_ranges"]
