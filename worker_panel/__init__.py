"""Panel de obreros: una vista única de tandas, agentes, bloqueos y memoria.

Agrega mission_queue, memory_bank, agent_metrics y parallel_workspaces en
un resumen mecánico (dict + Markdown) para que el supervisor vea qué hace
cada obrero, qué está bloqueado, quién desbloquea y qué sigue, sin leer
diez chats. No decide publicación ni gasta: solo muestra evidencia.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from agent_metrics import AgentMetrics
from memory_bank import WorkspaceMemoryBank
from mission_queue import BatchQueue, MissionStatus, utc_now_iso
from parallel_workspaces import ParallelWorkspaces


def build_panel(
    queue: BatchQueue,
    memory: Optional[WorkspaceMemoryBank] = None,
    metrics: Optional[AgentMetrics] = None,
    workspaces: Optional[ParallelWorkspaces] = None,
) -> Dict[str, Any]:
    batches: Dict[str, Any] = {}
    blockers: List[Dict[str, Any]] = []
    by_status: Dict[str, int] = {s.value: 0 for s in MissionStatus}
    for batch_id, missions in getattr(queue, "batches", {}).items():
        batches[batch_id] = queue.batch_summary(batch_id)
        for mission in missions.values() if isinstance(missions, dict) else missions:
            by_status[mission.status.value] = by_status.get(mission.status.value, 0) + 1
            if mission.status == MissionStatus.BLOQUEADA and mission.blocker:
                blockers.append({
                    "batch_id": batch_id,
                    "mission_id": mission.mission_id,
                    "reason": mission.blocker.reason,
                    "unblocked_by": mission.blocker.unblocked_by,
                    "advances_while_blocked": mission.blocker.advances_while_blocked,
                })
    panel: Dict[str, Any] = {
        "generated_at": utc_now_iso(),
        "missions_by_status": by_status,
        "batches": batches,
        "blockers": blockers,
        "next_actions": [
            f"Desbloquear {b['mission_id']} ({b['batch_id']}): {b['unblocked_by']}"
            for b in blockers
        ] or ["Sin bloqueos: producir siguiente tanda verificable."],
    }
    if memory is not None:
        panel["memory"] = memory.opening_brief()
    if metrics is not None:
        panel["agents"] = metrics.summary_by_agent()
        panel["ranking"] = metrics.ranking()
    if workspaces is not None:
        panel["workspaces"] = workspaces.summary()
    return panel


def render_panel_markdown(panel: Dict[str, Any]) -> str:
    lines = ["# Panel de obreros GemBridge", "", f"Generado: {panel['generated_at']}", "",
             "## Misiones por estado", ""]
    for status, count in panel["missions_by_status"].items():
        lines.append(f"- {status}: {count}")
    lines += ["", "## Bloqueos", ""]
    if panel["blockers"]:
        for b in panel["blockers"]:
            lines.append(f"- {b['batch_id']}/{b['mission_id']}: {b['reason']} "
                         f"| desbloquea: {b['unblocked_by']} | sí avanza: {b['advances_while_blocked']}")
    else:
        lines.append("- Sin bloqueos.")
    if panel.get("ranking"):
        lines += ["", "## Ranking de agentes", ""]
        for row in panel["ranking"]:
            lines.append(f"- {row['agent']}: score {row['avg_score']} "
                         f"({row['runs']} corridas, costo US${row['total_cost_usd']})")
    if panel.get("workspaces"):
        lines += ["", "## Workspaces paralelos", ""]
        for slot in panel["workspaces"]["slots"]:
            lines.append(f"- {slot['name']} [{slot['frente']}] {slot['path']}")
    lines += ["", "## Siguientes acciones", ""]
    lines += [f"- {action}" for action in panel["next_actions"]]
    return "\n".join(lines) + "\n"
