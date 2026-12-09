"""Blocker inbox: one read-only view of every blocked mission.

Generic core utility (no domain vocabulary): aggregates blocked missions
from a mission_queue BatchQueue (or its JSON snapshot dict), sorted by
blocker age, with owner, who unblocks, and what still advances. Complements
the upstream collab_board (free-form posts) with workflow guarantees:
a mission cannot be blocked without reason/unblocked_by/advances.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


def _parse_ts(value: Any) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _age_hours(since: Any, now: datetime) -> Optional[float]:
    dt = _parse_ts(since)
    if dt is None:
        return None
    return round(max(0.0, (now - dt).total_seconds() / 3600.0), 2)


def build_blocker_inbox(queue: Any, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Build the inbox from a BatchQueue or a queue snapshot dict."""
    now = now or datetime.now(timezone.utc)
    batches = getattr(queue, "batches", None)
    if batches is None and isinstance(queue, dict):
        batches = queue.get("batches", {})
    items: List[Dict[str, Any]] = []
    for batch_id, missions in (batches or {}).items():
        iterable = missions.values() if isinstance(missions, dict) else missions
        for mission in iterable:
            if isinstance(mission, dict):
                status = str(mission.get("status", ""))
                blocker = mission.get("blocker") or {}
                get = mission.get
            else:
                status = getattr(getattr(mission, "status", None), "value", "")
                b = getattr(mission, "blocker", None)
                blocker = b.to_dict() if b is not None else {}
                get = lambda k, d=None: getattr(mission, k, d)  # noqa: E731
            if status != "bloqueada":
                continue
            since = blocker.get("since")
            items.append({
                "batch_id": str(batch_id),
                "mission_id": str(get("mission_id", "")),
                "title": str(get("title", "")),
                "owner": str(get("owner", "")),
                "reason": str(blocker.get("reason", "")),
                "unblocked_by": str(blocker.get("unblocked_by", "")),
                "advances_while_blocked": list(blocker.get("advances_while_blocked") or []),
                "since": since,
                "age_hours": _age_hours(since, now),
                "complete": bool(blocker.get("reason") and blocker.get("unblocked_by")
                                 and blocker.get("advances_while_blocked")),
            })
    items.sort(key=lambda x: (x["age_hours"] is None, -(x["age_hours"] or 0.0),
                              x["batch_id"], x["mission_id"]))
    return {
        "generated_at": now.isoformat(),
        "blocked_total": len(items),
        "incomplete_blockers": sum(1 for i in items if not i["complete"]),
        "items": items,
        "next_actions": [
            f"Unblock {i['batch_id']}/{i['mission_id']}: {i['unblocked_by'] or 'assign an unblocker'}"
            for i in items
        ] or ["No blockers: produce the next verifiable batch."],
    }


def render_blocker_inbox_markdown(inbox: Dict[str, Any]) -> str:
    lines = ["# Blocker inbox", "",
             f"Generated: {inbox['generated_at']} | Blocked: {inbox['blocked_total']} "
             f"| Incomplete blockers: {inbox['incomplete_blockers']}", ""]
    if not inbox["items"]:
        lines.append("- No blockers.")
    for i in inbox["items"]:
        age = f"{i['age_hours']}h" if i["age_hours"] is not None else "unknown age"
        advances = ", ".join(i["advances_while_blocked"]) or "nothing declared"
        lines.append(
            f"- [{age}] {i['batch_id']}/{i['mission_id']} ({i['owner']}): {i['reason']} "
            f"| unblocked by: {i['unblocked_by'] or 'UNASSIGNED'} | still advances: {advances}")
    lines += ["", "## Next actions", ""] + [f"- {a}" for a in inbox["next_actions"]]
    return "\n".join(lines) + "\n"


__all__ = ["build_blocker_inbox", "render_blocker_inbox_markdown"]
