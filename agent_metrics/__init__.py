"""Medición comparativa de agentes: calidad, costo, velocidad y errores.

Utilidad genérica de GemBridge: registra corridas de cualquier obrero
(Gemini, Muse, Hermes, JCode, OpenCode, Freebuff) y las puntúa con una
fórmula transparente, para decidir con números y no con impresiones.
Sin secretos: el barrido de memory_bank rechaza credenciales al registrar.
"""
from __future__ import annotations

import json
import os
import statistics
import tempfile
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

from memory_bank import assert_no_secrets
from mission_queue import file_lock, utc_now_iso


@dataclass
class AgentRun:
    agent: str
    task_kind: str
    quality_0_100: float
    cost_usd: float = 0.0
    seconds: float = 0.0
    errors: int = 0
    verified: bool = False
    note: str = ""
    created_at: str = field(default_factory=utc_now_iso)

    def validate(self) -> None:
        if not self.agent.strip() or not self.task_kind.strip():
            raise ValueError("agent y task_kind son obligatorios")
        if not 0 <= self.quality_0_100 <= 100:
            raise ValueError("quality_0_100 debe estar entre 0 y 100")
        if self.cost_usd < 0 or self.seconds < 0 or self.errors < 0:
            raise ValueError("costo, segundos y errores no pueden ser negativos")

    def score(self) -> float:
        """Puntaje 0-100: calidad manda, errores y costo penalizan, verificado suma."""
        value = self.quality_0_100
        value -= min(30.0, self.errors * 6.0)
        value -= min(15.0, self.cost_usd * 3.0)
        if self.seconds > 1800:
            value -= 5.0
        if self.verified:
            value += 5.0
        return round(max(0.0, min(100.0, value)), 2)


class AgentMetrics:
    def __init__(self, runs: Optional[List[AgentRun]] = None) -> None:
        self.runs: List[AgentRun] = list(runs or [])

    def record(self, run: AgentRun) -> AgentRun:
        run.validate()
        assert_no_secrets(asdict(run))
        self.runs.append(run)
        return run

    def summary_by_agent(self) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for agent in sorted({r.agent for r in self.runs}):
            rows = [r for r in self.runs if r.agent == agent]
            out[agent] = {
                "runs": len(rows),
                "avg_quality": round(statistics.mean(r.quality_0_100 for r in rows), 2),
                "avg_score": round(statistics.mean(r.score() for r in rows), 2),
                "total_cost_usd": round(sum(r.cost_usd for r in rows), 4),
                "avg_seconds": round(statistics.mean(r.seconds for r in rows), 1),
                "total_errors": sum(r.errors for r in rows),
                "verified_runs": sum(1 for r in rows if r.verified),
            }
        return out

    def ranking(self, task_kind: Optional[str] = None) -> List[Dict[str, Any]]:
        rows = [r for r in self.runs if task_kind is None or r.task_kind == task_kind]
        agents = sorted({r.agent for r in rows})
        ranked = []
        for agent in agents:
            mine = [r for r in rows if r.agent == agent]
            ranked.append({
                "agent": agent,
                "runs": len(mine),
                "avg_score": round(statistics.mean(r.score() for r in mine), 2),
                "total_cost_usd": round(sum(r.cost_usd for r in mine), 4),
            })
        return sorted(ranked, key=lambda x: (-x["avg_score"], x["total_cost_usd"], x["agent"]))

    def save_json(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {"runs": [asdict(r) for r in self.runs]}
        assert_no_secrets(payload)
        with file_lock(str(target) + ".lock"):
            fd, tmp = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False, indent=2)
                os.replace(tmp, target)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        return target

    @classmethod
    def load_json(cls, path: str | Path) -> "AgentMetrics":
        with file_lock(str(path) + ".lock"):
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls([AgentRun(**row) for row in data.get("runs", [])])
