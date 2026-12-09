"""Enjambre supervisado GemBridge: roles, evaluador distinto, memoria,
presupuesto por misión, enrutamiento inteligente y panel en vivo.

Utilidad genérica (no solo editorial): varios obreros en paralelo con
roles productor/evaluador/decisor, quien produce no se aprueba, la
memoria compartida guarda decisiones y lecciones con fuente, el
presupuesto autoriza antes de gastar y el enrutador elige obrero por
capacidad, calidad medida, costo y riesgo. No ejecuta agentes ni gasta
plata por sí mismo: planifica, autoriza, registra y muestra evidencia.
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field, asdict
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent_metrics import AgentMetrics, AgentRun
from memory_bank import WorkspaceMemoryBank, assert_no_secrets
from mission_queue import BatchQueue, MissionItem, MissionStatus, StructuredResult, file_lock, utc_now_iso
from parallel_workspaces import ParallelWorkspaces
from worker_panel import build_panel, render_panel_markdown


class Role(str, Enum):
    PRODUCTOR = "productor"
    EVALUADOR = "evaluador"
    DECISOR = "decisor"
    MEMORIA = "memoria"
    DESPACHADOR = "despachador"


class Risk(str, Enum):
    BAJO = "bajo"
    MEDIO = "medio"
    ALTO = "alto"


@dataclass
class Worker:
    agent: str
    roles: List[Role]
    capabilities: List[str] = field(default_factory=list)
    quality_0_100: float = 80.0
    cost_per_run_usd: float = 0.0
    max_parallel: int = 1
    active: bool = True

    def validate(self) -> None:
        if not self.agent.strip() or not self.roles:
            raise ValueError("worker exige agent y al menos un rol")
        if not 0 <= self.quality_0_100 <= 100 or self.cost_per_run_usd < 0 or self.max_parallel < 1:
            raise ValueError("calidad 0-100, costo >=0 y max_parallel >=1")

    def can(self, role: Role, capability: str = "") -> bool:
        return self.active and role in self.roles and (not capability or capability in self.capabilities or "*" in self.capabilities)

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self); data["roles"] = [r.value for r in self.roles]; return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Worker":
        return cls(agent=data["agent"], roles=[Role(r) for r in data["roles"]],
                   capabilities=list(data.get("capabilities", [])),
                   quality_0_100=float(data.get("quality_0_100", 80)),
                   cost_per_run_usd=float(data.get("cost_per_run_usd", 0)),
                   max_parallel=int(data.get("max_parallel", 1)), active=bool(data.get("active", True)))


@dataclass
class Budget:
    total_usd: float = 0.0
    spent_usd: float = 0.0
    reserved_usd: float = 0.0
    reserve_fraction: float = 0.1

    def validate(self) -> None:
        if min(self.total_usd, self.spent_usd, self.reserved_usd) < 0 or not 0 <= self.reserve_fraction < 1:
            raise ValueError("presupuesto inválido")

    @property
    def available_usd(self) -> float:
        return round(max(0.0, self.total_usd - self.spent_usd - self.reserved_usd), 4)

    @property
    def usable_usd(self) -> float:
        return round(max(0.0, self.available_usd - self.total_usd * self.reserve_fraction), 4)

    def authorize(self, amount_usd: float) -> Dict[str, Any]:
        self.validate()
        if amount_usd <= 0:
            return {"approved": True, "amount_usd": 0.0, "reason": "obrero gratuito o sin costo"}
        if amount_usd <= self.usable_usd:
            return {"approved": True, "amount_usd": amount_usd, "reason": "dentro de presupuesto usable"}
        return {"approved": False, "amount_usd": amount_usd,
                "reason": f"supera usable US${self.usable_usd} (total US${self.total_usd}, gastado US${self.spent_usd}, reservado US${self.reserved_usd})"}

    def reserve(self, amount_usd: float) -> Dict[str, Any]:
        decision = self.authorize(amount_usd)
        if decision["approved"] and amount_usd > 0:
            self.reserved_usd = round(self.reserved_usd + amount_usd, 4)
        return decision

    def settle(self, reserved_usd: float, actual_usd: float) -> None:
        if actual_usd < 0:
            raise ValueError("gasto real no puede ser negativo")
        self.reserved_usd = round(max(0.0, self.reserved_usd - reserved_usd), 4)
        self.spent_usd = round(self.spent_usd + actual_usd, 4)

    def alerts(self) -> List[str]:
        if self.total_usd <= 0:
            return ["Sin presupuesto pago: solo obreros gratuitos o misión determinada por el dueño."]
        used = (self.spent_usd + self.reserved_usd) / self.total_usd
        if used >= 1: return ["Presupuesto agotado: no autorizar gasto nuevo."]
        if used >= 0.8: return [f"Presupuesto al {used:.0%}: vigilar antes de autorizar."]
        return []


@dataclass
class Assignment:
    mission_id: str
    batch_id: str
    producer: str
    evaluator: str
    decisor: Optional[str]
    estimated_cost_usd: float
    budget_decision: Dict[str, Any]
    rationale: str
    risk: str
    created_at: str = field(default_factory=utc_now_iso)
    status: str = "planificada"

    def to_dict(self) -> Dict[str, Any]: return asdict(self)


class SupervisedSwarm:
    """Supervisor mecánico: planifica y verifica, no se autoaprueba."""

    def __init__(self, workers: Optional[List[Worker]] = None, budget: Optional[Budget] = None,
                 queue: Optional[BatchQueue] = None, memory: Optional[WorkspaceMemoryBank] = None,
                 metrics: Optional[AgentMetrics] = None, workspaces: Optional[ParallelWorkspaces] = None) -> None:
        self.workers: Dict[str, Worker] = {}
        for worker in workers or []: self.register(worker)
        self.budget = budget or Budget()
        self.queue = queue or BatchQueue("enjambre", "gembridge")
        self.memory = memory
        self.metrics = metrics or AgentMetrics()
        self.workspaces = workspaces
        self.assignments: Dict[str, Assignment] = {}

    def register(self, worker: Worker) -> Worker:
        worker.validate(); assert_no_secrets(worker.to_dict())
        self.workers[worker.agent] = worker; return worker

    def _measured_quality(self, worker: Worker, task_kind: str) -> float:
        rows = [r for r in self.metrics.runs if r.agent == worker.agent and r.task_kind == task_kind]
        return sum(r.score() for r in rows) / len(rows) if rows else worker.quality_0_100

    def _candidates(self, role: Role, capability: str, exclude: set, task_kind: str,
                    min_quality: float, prefer_cheap: bool) -> List[Worker]:
        rows = [w for w in self.workers.values() if w.agent not in exclude and w.can(role, capability)
                and self._measured_quality(w, task_kind) >= min_quality]
        if prefer_cheap:
            return sorted(rows, key=lambda w: (w.cost_per_run_usd, -self._measured_quality(w, task_kind), w.agent))
        return sorted(rows, key=lambda w: (-self._measured_quality(w, task_kind), w.cost_per_run_usd, w.agent))

    def plan_mission(self, mission: MissionItem, capability: str = "", risk: Risk = Risk.MEDIO,
                     task_kind: str = "general", citation: str = "orden del dueño registrada en la misión") -> Assignment:
        min_q = {Risk.BAJO: 60, Risk.MEDIO: 75, Risk.ALTO: 88}[risk]
        producers = self._candidates(Role.PRODUCTOR, capability, set(), task_kind, min_q, prefer_cheap=risk != Risk.ALTO)
        if not producers:
            raise ValueError(f"Sin productor activo con capacidad '{capability}' y calidad >= {min_q}")
        # Enrutamiento con presupuesto: primero el más barato suficiente que quepa.
        producer = None; decision = None; estimated = 0.0
        for cand in producers:
            est = cand.cost_per_run_usd
            dec = self.budget.authorize(est)
            if dec["approved"]:
                producer, decision, estimated = cand, dec, est; break
        if producer is None:
            cheapest = producers[0]
            raise ValueError(f"Presupuesto no autoriza productor pago más barato ({cheapest.agent} US${cheapest.cost_per_run_usd}); "
                             "usar obrero gratuito, subir presupuesto o misión determinada por el dueño")
        evaluators = self._candidates(Role.EVALUADOR, capability, {producer.agent}, task_kind, min_q, prefer_cheap=False)
        if not evaluators:
            raise ValueError("Sin evaluador distinto del productor: quien produce no se aprueba")
        evaluator = evaluators[0]
        decisor = None
        if risk == Risk.ALTO:
            # Reservar decisor: no gastar al único decisor como evaluador si hay alternativa.
            for cand in evaluators:
                decisors = self._candidates(Role.DECISOR, "", {producer.agent, cand.agent}, task_kind, min_q, prefer_cheap=False)
                if decisors:
                    evaluator, decisor = cand, decisors[0].agent
                    break
            if decisor is None:
                raise ValueError("Riesgo alto exige decisor distinto de productor y evaluador")
        self.budget.reserve(estimated)
        mission.owner = producer.agent
        self.queue.add_mission(mission)
        assignment = Assignment(
            mission_id=mission.mission_id, batch_id=mission.batch_id, producer=producer.agent,
            evaluator=evaluator.agent, decisor=decisor, estimated_cost_usd=estimated,
            budget_decision=decision, risk=risk.value,
            rationale=(f"Productor {producer.agent} por capacidad/calidad/costo; evaluador {evaluator.agent} distinto; "
                       f"decisor {decisor or 'no requerido'}; riesgo {risk.value}; presupuesto: {decision['reason']}"))
        self.assignments[mission.mission_id] = assignment
        if self.memory is not None:
            self.memory.record_decision(
                entry_id=f"swarm-{mission.batch_id}-{mission.mission_id}",
                summary=assignment.rationale, citation=citation,
                batch_id=mission.batch_id, mission_id=mission.mission_id, tags=["enjambre", "enrutamiento"])
        return assignment

    def complete_mission(self, mission_id: str, evaluator: str, approved: bool, result: StructuredResult,
                         quality_0_100: float, actual_cost_usd: float = 0.0, seconds: float = 0.0,
                         errors: int = 0, task_kind: str = "general", lesson: str = "") -> Dict[str, Any]:
        assignment = self.assignments[mission_id]
        if evaluator == assignment.producer:
            raise ValueError("Autoaprobación prohibida: el productor no puede evaluar su misión")
        if evaluator != assignment.evaluator:
            raise ValueError(f"Evaluador asignado es {assignment.evaluator}, no {evaluator}")
        mission = self.queue.get_mission(assignment.batch_id, mission_id)
        mission.result = result
        # Pasar por en-verificacion siempre; terminada solo si evaluador aprueba.
        if mission.status == MissionStatus.EN_PREPARACION:
            self.queue.transition(assignment.batch_id, mission_id, MissionStatus.LISTA)
        if mission.status == MissionStatus.LISTA:
            self.queue.transition(assignment.batch_id, mission_id, MissionStatus.EN_CURSO)
        if mission.status == MissionStatus.EN_CURSO:
            self.queue.transition(assignment.batch_id, mission_id, MissionStatus.EN_VERIFICACION, result_data=result.to_dict())
        if approved:
            self.queue.transition(assignment.batch_id, mission_id, MissionStatus.TERMINADA, result_data=result.to_dict())
            assignment.status = "terminada"
        else:
            assignment.status = "corregir"
        self.budget.settle(assignment.estimated_cost_usd, actual_cost_usd)
        self.metrics.record(AgentRun(agent=assignment.producer, task_kind=task_kind, quality_0_100=quality_0_100,
                                     cost_usd=actual_cost_usd, seconds=seconds, errors=errors, verified=approved,
                                     note=f"evaluador {evaluator}"))
        if self.memory is not None:
            if approved:
                self.memory.record_delivery(
                    entry_id=f"swarm-delivery-{mission_id}",
                    summary=f"Misión {mission_id} aprobada por {evaluator}; productor {assignment.producer}.",
                    evidence="; ".join(result.tests), batch_id=assignment.batch_id, mission_id=mission_id,
                    tags=["enjambre", "entrega"])
            if lesson:
                self.memory.record_verified_fact(
                    entry_id=f"swarm-lesson-{mission_id}", summary=lesson,
                    source=f"verificación de {evaluator} en misión {mission_id}",
                    batch_id=assignment.batch_id, mission_id=mission_id, tags=["enjambre", "leccion"])
        return {"mission_id": mission_id, "approved": approved, "status": assignment.status,
                "producer": assignment.producer, "evaluator": evaluator, "decisor": assignment.decisor,
                "budget": asdict(self.budget), "alerts": self.budget.alerts()}

    def panel(self) -> Dict[str, Any]:
        panel = build_panel(self.queue, memory=self.memory, metrics=self.metrics, workspaces=self.workspaces)
        panel["swarm"] = {
            "workers": [w.to_dict() for w in sorted(self.workers.values(), key=lambda x: x.agent)],
            "assignments": [a.to_dict() for a in self.assignments.values()],
            "budget": {**asdict(self.budget), "available_usd": self.budget.available_usd,
                       "usable_usd": self.budget.usable_usd, "alerts": self.budget.alerts()},
            "rules": ["quien produce no se aprueba", "riesgo alto: productor, evaluador y decisor distintos",
                      "presupuesto autoriza antes de gastar", "memoria guarda decisión y lección con fuente"],
        }
        return panel

    def render_panel_markdown(self) -> str:
        panel = self.panel()
        lines = [render_panel_markdown(panel).rstrip(), "", "## Enjambre supervisado", "",
                 f"Presupuesto: total US${self.budget.total_usd}, gastado US${self.budget.spent_usd}, "
                 f"reservado US${self.budget.reserved_usd}, usable US${self.budget.usable_usd}", ""]
        for a in panel["swarm"]["assignments"]:
            lines.append(f"- {a['batch_id']}/{a['mission_id']}: produce {a['producer']}, evalúa {a['evaluator']}, "
                         f"decide {a['decisor'] or '—'}, riesgo {a['risk']}, estado {a['status']}")
        lines += ["", "Reglas: " + "; ".join(panel["swarm"]["rules"])]
        return "\n".join(lines) + "\n"

    def save_json(self, path: str | Path) -> Path:
        target = Path(path); target.parent.mkdir(parents=True, exist_ok=True)
        payload = {"workers": [w.to_dict() for w in self.workers.values()], "budget": asdict(self.budget),
                   "assignments": [a.to_dict() for a in self.assignments.values()]}
        assert_no_secrets(payload)
        with file_lock(str(target) + ".lock"):
            fd, tmp = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False, indent=2)
                os.replace(tmp, target)
            finally:
                if os.path.exists(tmp): os.unlink(tmp)
        return target

    @classmethod
    def load_json(cls, path: str | Path, **kwargs: Any) -> "SupervisedSwarm":
        with file_lock(str(path) + ".lock"):
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        swarm = cls(workers=[Worker.from_dict(w) for w in data.get("workers", [])],
                    budget=Budget(**data.get("budget", {})), **kwargs)
        for row in data.get("assignments", []):
            swarm.assignments[row["mission_id"]] = Assignment(**row)
        return swarm
