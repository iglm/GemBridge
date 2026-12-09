"""Visual context selector: pick the files that matter, within a token budget.

Pure stdlib. Scans a workspace, skips binaries, VCS internals, dependency
trees and secret-looking filenames, scores text files against a query, and
returns a deterministic selection that fits an estimated token budget.
Nothing is uploaded anywhere; the caller decides what to share.
"""
from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, List, Sequence

SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv",
             "venv", ".tox", ".mypy_cache", ".pytest_cache", "dist", "build",
             ".gembridge-checkpoints"}
SECRET_NAME_PATTERNS = ("*.env", ".env*", "*.pem", "*.key", "id_rsa*",
                        "*credentials*", "*secret*", "*.p12", "*.pfx")
TEXT_SUFFIXES = {".py", ".md", ".txt", ".json", ".toml", ".yaml", ".yml",
                 ".js", ".ts", ".tsx", ".jsx", ".html", ".css", ".sh",
                 ".cfg", ".ini", ".csv", ".rst", ".sql", ".go", ".rs",
                 ".java", ".c", ".h", ".cpp", ".rb", ".php"}
MAX_FILE_BYTES = 512_000


def estimate_tokens(text: str) -> int:
    """Rough, deterministic estimate: ~4 chars per token."""
    return max(1, (len(text) + 3) // 4)


@dataclass
class Candidate:
    path: str
    score: float
    tokens: int
    reasons: List[str] = field(default_factory=list)


def _is_secret_name(name: str) -> bool:
    low = name.lower()
    return any(fnmatch.fnmatch(low, p) for p in SECRET_NAME_PATTERNS)


def _iter_files(root: Path) -> Iterable[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            p = Path(dirpath) / name
            if _is_secret_name(name):
                continue
            if p.suffix.lower() not in TEXT_SUFFIXES and name not in (
                    "README", "Makefile", "Dockerfile"):
                continue
            try:
                if p.stat().st_size > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            yield p


def select_context(root: str | Path, query: str = "",
                   token_budget: int = 8000,
                   pinned: Sequence[str] = ()) -> dict:
    """Return {selected:[Candidate...], total_tokens, skipped:[...]}.

    Pinned relative paths always come first (still budget-checked).
    Scoring: query term hits in path (x5) and content (x1, capped),
    plus a small bonus for README/docs entry points.
    """
    root = Path(root).resolve()
    terms = [t for t in re.findall(r"[a-z0-9_]+", query.lower()) if len(t) > 2]
    candidates: List[Candidate] = []
    for p in _iter_files(root):
        rel = p.relative_to(root).as_posix()
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if "\x00" in text[:4096]:
            continue
        score, reasons = 0.0, []
        low_path, low_text = rel.lower(), text.lower()
        for t in terms:
            if t in low_path:
                score += 5.0
                reasons.append(f"path matches '{t}'")
            hits = low_text.count(t)
            if hits:
                score += min(hits, 20) * 0.5
                reasons.append(f"{hits} content hits for '{t}'")
        if p.name.lower().startswith("readme"):
            score += 2.0
            reasons.append("readme entry point")
        if not terms:
            score += 1.0
            reasons.append("no query: baseline")
        candidates.append(Candidate(rel, round(score, 2),
                                    estimate_tokens(text), reasons))
    candidates.sort(key=lambda c: (-c.score, c.path))
    by_path = {c.path: c for c in candidates}
    selected: List[Candidate] = []
    used = 0
    for rel in pinned:
        c = by_path.get(rel)
        if c and c not in selected and used + c.tokens <= token_budget:
            selected.append(c)
            used += c.tokens
    for c in candidates:
        if c in selected or c.score <= 0:
            continue
        if used + c.tokens <= token_budget:
            selected.append(c)
            used += c.tokens
    return {"root": str(root), "query": query, "token_budget": token_budget,
            "total_tokens": used,
            "selected": [{"path": c.path, "score": c.score,
                          "tokens": c.tokens, "reasons": c.reasons}
                         for c in selected],
            "candidates_seen": len(candidates)}


def render_selection_markdown(selection: dict) -> str:
    lines = [f"# Context selection ({selection['total_tokens']}/"
             f"{selection['token_budget']} est. tokens)", ""]
    if selection.get("query"):
        lines.append(f"Query: `{selection['query']}`")
        lines.append("")
    for item in selection["selected"]:
        why = "; ".join(item["reasons"]) or "pinned"
        lines.append(f"- `{item['path']}` — {item['tokens']} tok, "
                     f"score {item['score']} ({why})")
    if not selection["selected"]:
        lines.append("- (nothing fit the budget; raise it or pin files)")
    return "\n".join(lines) + "\n"
