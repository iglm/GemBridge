"""Session resume cards: recover context in under 30 seconds.

Reads mission_queue / memory_bank JSON snapshots if present (plain dicts,
no imports from those packages), tolerates missing or corrupt files with
warnings instead of crashing, and renders opening-brief cards as dict,
Markdown or a small self-contained HTML fragment for /ui embedding.
"""
from __future__ import annotations

import html
import json
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional


def _load_json(path: Optional[str | Path], warnings: List[str]) -> Any:
    if not path:
        return None
    p = Path(path)
    if not p.is_file():
        warnings.append(f"missing: {p.name}")
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        warnings.append(f"unreadable {p.name}: {type(exc).__name__}")
        return None


def _missions(queue: Any) -> List[Dict[str, Any]]:
    if not isinstance(queue, dict):
        return []
    out: List[Dict[str, Any]] = []
    batches = queue.get("batches") or queue.get("missions") or {}
    if isinstance(batches, dict):
        for batch_id, items in batches.items():
            if isinstance(items, dict):
                items = list(items.values())
            for m in items or []:
                if isinstance(m, dict):
                    out.append({**m, "batch_id": m.get("batch_id", batch_id)})
    elif isinstance(batches, list):
        out = [m for m in batches if isinstance(m, dict)]
    return out


def build_resume_cards(queue_json: Optional[str | Path] = None,
                       memory_json: Optional[str | Path] = None,
                       recent_decisions: int = 5) -> Dict[str, Any]:
    warnings: List[str] = []
    missions = _missions(_load_json(queue_json, warnings))
    memory = _load_json(memory_json, warnings)
    by_status = Counter(str(m.get("status", "unknown")) for m in missions)
    active = [m for m in missions
              if m.get("status") in ("en-curso", "en-verificacion", "lista")]
    blocked = [m for m in missions if m.get("status") == "bloqueada"]
    decisions: List[Dict[str, Any]] = []
    if isinstance(memory, dict):
        entries = memory.get("entries") or []
        decisions = [e for e in entries if isinstance(e, dict)
                     and e.get("kind") in ("decision", "decisión")][-recent_decisions:]
    cards = [
        {"title": "Missions by status",
         "body": ", ".join(f"{k}: {v}" for k, v in sorted(by_status.items()))
                 or "no queue snapshot found"},
        {"title": f"Active ({len(active)})",
         "body": "; ".join(str(m.get("title") or m.get("mission_id"))
                           for m in active[:8]) or "none"},
        {"title": f"Blocked ({len(blocked)})",
         "body": "; ".join(
             f"{m.get('mission_id')}: "
             f"{(m.get('blocker') or {}).get('reason', 'see queue')}"
             for m in blocked[:8]) or "none"},
        {"title": "Recent decisions",
         "body": "; ".join(str(d.get("summary", "")) for d in decisions)
                 or "none recorded"},
    ]
    return {"cards": cards, "by_status": dict(by_status),
            "active": len(active), "blocked": len(blocked),
            "warnings": warnings}


def render_cards_markdown(resume: Dict[str, Any]) -> str:
    lines = ["# Session resume", ""]
    for card in resume["cards"]:
        lines += [f"## {card['title']}", "", card["body"], ""]
    for w in resume.get("warnings", []):
        lines.append(f"> warning: {w}")
    return "\n".join(lines).rstrip() + "\n"


def render_cards_html(resume: Dict[str, Any]) -> str:
    parts = ['<section class="gembridge-resume-cards">']
    for card in resume["cards"]:
        parts.append(
            '<article class="resume-card"><h3>'
            + html.escape(card["title"]) + "</h3><p>"
            + html.escape(card["body"]) + "</p></article>")
    parts.append("</section>")
    return "\n".join(parts)


def opening_brief_text(resume: Dict[str, Any]) -> str:
    """One paragraph an agent can ingest at session start."""
    return ("Resuming session. " + " ".join(
        f"{c['title']}: {c['body']}." for c in resume["cards"]))
