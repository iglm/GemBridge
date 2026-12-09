from __future__ import annotations

import json
import os
import re
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple


class MissionStatus(str, Enum):
    EN_PREPARACION = "en-preparacion"
    LISTA = "lista"
    EN_CURSO = "en-curso"
    BLOQUEADA = "bloqueada"
    EN_VERIFICACION = "en-verificacion"
    TERMINADA = "terminada"


ALLOWED_TRANSITIONS: Dict[MissionStatus, set[MissionStatus]] = {
    MissionStatus.EN_PREPARACION: {MissionStatus.LISTA, MissionStatus.BLOQUEADA},
    MissionStatus.LISTA: {MissionStatus.EN_CURSO, MissionStatus.BLOQUEADA},
    MissionStatus.EN_CURSO: {MissionStatus.EN_VERIFICACION, MissionStatus.BLOQUEADA},
    MissionStatus.BLOQUEADA: {MissionStatus.EN_PREPARACION, MissionStatus.LISTA, MissionStatus.EN_CURSO},
    MissionStatus.EN_VERIFICACION: {MissionStatus.TERMINADA, MissionStatus.BLOQUEADA, MissionStatus.EN_CURSO},
    MissionStatus.TERMINADA: set(),
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_parameter_names(params: Dict[str, Any]) -> None:
    pattern = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
    for key in params.keys():
        if not pattern.match(key):
            raise ValueError(f"Nombre de parametro invalido: '{key}'")


def render_template_text(template_text: str, parameters: Dict[str, Any]) -> str:
    validate_parameter_names(parameters)

    def replacer(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in parameters:
            raise KeyError(f"Parametro faltante para plantilla: '{name}'")
        return str(parameters[name])

    return re.sub(r"\{\{([a-zA-Z0-9_-]+)\}\}", replacer, template_text)


@contextmanager
def file_lock(lock_path: str | Path, timeout_sec: float = 5.0, poll_interval: float = 0.02) -> Iterator[None]:
    """Portable advisory file lock (no third-party dependency).

    POSIX uses fcntl.flock, Windows uses msvcrt.locking, and any other
    platform falls back to an O_EXCL spin lock. Same signature and timeout
    semantics on every platform; raises TimeoutError when the deadline
    passes. Replaces the previous fcntl-only implementation, which broke
    imports on Windows.
    """
    target = Path(lock_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_sec
    try:
        import fcntl  # POSIX only
    except ImportError:
        fcntl = None  # type: ignore[assignment]
    if fcntl is not None:
        fd = os.open(str(target), os.O_CREAT | os.O_RDWR, 0o666)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out acquiring lock '{target}'.")
                    time.sleep(poll_interval)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
        return
    try:
        import msvcrt  # Windows only
    except ImportError:
        msvcrt = None  # type: ignore[assignment]
    if msvcrt is not None:
        fd = os.open(str(target), os.O_CREAT | os.O_RDWR, 0o666)
        try:
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out acquiring lock '{target}'.")
                    time.sleep(poll_interval)
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)
        return
    # Last-resort O_EXCL spin lock.
    while True:
        try:
            fd = os.open(str(target), os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o666)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out acquiring lock '{target}'.")
            time.sleep(poll_interval)
    try:
        yield
    finally:
        os.close(fd)
        try:
            target.unlink()
        except OSError:
            pass

@dataclass
class MissionTemplate:
    template_id: str
    title: str
    objective_template: str
    required_params: List[str] = field(default_factory=list)
    verification_checks: List[str] = field(default_factory=list)
    default_owner: str = "supervisor"

    def instantiate(
        self,
        mission_id: str,
        batch_id: str,
        parameters: Dict[str, Any],
        owner: Optional[str] = None,
        status: MissionStatus = MissionStatus.LISTA,
        reopened_from: Optional[str] = None,
    ) -> "MissionItem":
        validate_parameter_names(parameters)
        missing = [p for p in self.required_params if p not in parameters or parameters[p] is None]
        if missing:
            raise ValueError(f"Faltan parametros obligatorios en plantilla '{self.template_id}': {missing}")
        rendered_objective = render_template_text(self.objective_template, parameters)
        item = MissionItem(
            mission_id=mission_id,
            batch_id=batch_id,
            template_id=self.template_id,
            title=self.title,
            objective=rendered_objective,
            parameters=dict(parameters),
            status=status,
            owner=owner or self.default_owner,
            verification_checks=list(self.verification_checks),
            reopened_from=reopened_from,
        )
        if reopened_from:
            item.record_event("reopened_link", f"Nueva mision enlazada desde mision terminada '{reopened_from}'.")
        return item


@dataclass
class BlockerInfo:
    reason: str
    unblocked_by: str
    advances_while_blocked: List[str] = field(default_factory=list)
    since: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "BlockerInfo":
        reason = str(data.get("reason", "")).strip()
        unblocked_by = str(data.get("unblocked_by", "")).strip()
        advances = [str(x).strip() for x in data.get("advances_while_blocked", []) if str(x).strip()]
        if not reason:
            raise ValueError("El bloqueo requiere 'reason' no vacio.")
        if not unblocked_by:
            raise ValueError("El bloqueo requiere 'unblocked_by' (quien desbloquea).")
        if not advances:
            raise ValueError("El bloqueo requiere 'advances_while_blocked' (que si avanza).")
        return cls(
            reason=reason,
            unblocked_by=unblocked_by,
            advances_while_blocked=advances,
            since=str(data.get("since") or utc_now_iso()),
        )


@dataclass
class StructuredResult:
    diff: List[str]
    tests: List[str]
    risks: List[str]
    next_step: str
    recorded_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "StructuredResult":
        diff = [str(x).strip() for x in data.get("diff", []) if str(x).strip()]
        tests = [str(x).strip() for x in data.get("tests", []) if str(x).strip()]
        risks = [str(x).strip() for x in data.get("risks", []) if str(x).strip()]
        next_step = str(data.get("next_step", "")).strip()
        if not diff:
            raise ValueError("El resultado estructurado exige al menos una entrada en 'diff'.")
        if not tests:
            raise ValueError("El resultado estructurado exige al menos una entrada en 'tests'.")
        if not risks:
            raise ValueError("El resultado estructurado exige al menos una entrada en 'risks'.")
        if not next_step:
            raise ValueError("El resultado estructurado exige 'next_step' no vacio.")
        return cls(
            diff=diff,
            tests=tests,
            risks=risks,
            next_step=next_step,
            recorded_at=str(data.get("recorded_at") or utc_now_iso()),
        )


@dataclass
class MissionItem:
    mission_id: str
    batch_id: str
    template_id: str
    title: str
    objective: str
    parameters: Dict[str, Any] = field(default_factory=dict)
    status: MissionStatus = MissionStatus.EN_PREPARACION
    owner: str = "supervisor"
    verification_checks: List[str] = field(default_factory=list)
    blocker: Optional[BlockerInfo] = None
    result: Optional[StructuredResult] = None
    reopened_from: Optional[str] = None
    history: List[Dict[str, Any]] = field(default_factory=list)

    def record_event(self, event_type: str, detail: str) -> None:
        self.history.append(
            {
                "timestamp": utc_now_iso(),
                "event": event_type,
                "status": self.status.value,
                "detail": detail,
            }
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mission_id": self.mission_id,
            "batch_id": self.batch_id,
            "template_id": self.template_id,
            "title": self.title,
            "objective": self.objective,
            "parameters": dict(self.parameters),
            "status": self.status.value,
            "owner": self.owner,
            "verification_checks": list(self.verification_checks),
            "blocker": self.blocker.to_dict() if self.blocker else None,
            "result": self.result.to_dict() if self.result else None,
            "reopened_from": self.reopened_from,
            "history": list(self.history),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MissionItem":
        status = MissionStatus(data["status"])
        blocker_raw = data.get("blocker")
        result_raw = data.get("result")
        return cls(
            mission_id=str(data["mission_id"]),
            batch_id=str(data["batch_id"]),
            template_id=str(data["template_id"]),
            title=str(data["title"]),
            objective=str(data["objective"]),
            parameters=dict(data.get("parameters", {})),
            status=status,
            owner=str(data.get("owner", "supervisor")),
            verification_checks=list(data.get("verification_checks", [])),
            blocker=BlockerInfo.from_dict(blocker_raw) if blocker_raw else None,
            result=StructuredResult.from_dict(result_raw) if result_raw else None,
            reopened_from=data.get("reopened_from"),
            history=list(data.get("history", [])),
        )


@dataclass
class BatchQueue:
    queue_id: str
    domain: str
    batches: Dict[str, List[MissionItem]] = field(default_factory=dict)

    def add_mission(self, mission: MissionItem) -> None:
        bucket = self.batches.setdefault(mission.batch_id, [])
        if any(m.mission_id == mission.mission_id for m in bucket):
            raise ValueError(f"Mision duplicada '{mission.mission_id}' en tanda '{mission.batch_id}'.")
        mission.record_event("created", f"Agregada a tanda {mission.batch_id} en estado {mission.status.value}")
        bucket.append(mission)

    def get_mission(self, batch_id: str, mission_id: str) -> MissionItem:
        for m in self.batches.get(batch_id, []):
            if m.mission_id == mission_id:
                return m
        raise KeyError(f"Mision '{mission_id}' no encontrada en tanda '{batch_id}'.")

    def transition(
        self,
        batch_id: str,
        mission_id: str,
        target_status: MissionStatus,
        blocker_data: Optional[Dict[str, Any]] = None,
        result_data: Optional[Dict[str, Any]] = None,
    ) -> MissionItem:
        mission = self.get_mission(batch_id, mission_id)
        current = mission.status
        if target_status not in ALLOWED_TRANSITIONS[current]:
            raise ValueError(
                f"Transicion no permitida de '{current.value}' a '{target_status.value}' para '{mission_id}'."
            )

        if target_status == MissionStatus.BLOQUEADA:
            if not blocker_data:
                raise ValueError("Pasar a 'bloqueada' exige blocker_data con reason, unblocked_by y advances_while_blocked.")
            mission.blocker = BlockerInfo.from_dict(blocker_data)
            mission.status = MissionStatus.BLOQUEADA
            mission.record_event(
                "blocked",
                f"Bloqueada por: {mission.blocker.reason} | Desbloquea: {mission.blocker.unblocked_by}",
            )
            return mission

        if current == MissionStatus.BLOQUEADA and target_status != MissionStatus.BLOQUEADA:
            mission.blocker = None
            mission.record_event("unblocked", f"Desbloqueada hacia {target_status.value}")

        if target_status == MissionStatus.EN_VERIFICACION:
            if not result_data:
                raise ValueError(
                    "Pasar a 'en-verificacion' exige result_data estructurado (diff, tests, risks, next_step)."
                )
            mission.result = StructuredResult.from_dict(result_data)
            mission.status = MissionStatus.EN_VERIFICACION
            mission.record_event("submitted_for_verification", "Resultado estructurado registrado para verificacion.")
            return mission

        if target_status == MissionStatus.TERMINADA:
            if mission.result is None and not result_data:
                raise ValueError("No se puede marcar 'terminada' sin resultado estructurado (diff, tests, risks, next_step).")
            if result_data:
                mission.result = StructuredResult.from_dict(result_data)
            mission.status = MissionStatus.TERMINADA
            mission.record_event("completed", "Mision verificada y marcada como terminada.")
            return mission

        mission.status = target_status
        mission.record_event("status_change", f"Estado actualizado a {target_status.value}")
        return mission

    def reopen_completed_mission(
        self,
        batch_id: str,
        completed_mission_id: str,
        new_mission_id: str,
        reason: str,
        target_batch_id: Optional[str] = None,
        parameter_overrides: Optional[Dict[str, Any]] = None,
        owner: Optional[str] = None,
        initial_status: MissionStatus = MissionStatus.LISTA,
    ) -> MissionItem:
        """Mantiene intacta la mision terminada y crea una nueva mision enlazada."""
        source = self.get_mission(batch_id, completed_mission_id)
        if source.status != MissionStatus.TERMINADA:
            raise ValueError(
                f"Solo se reabren misiones en estado 'terminada'; '{completed_mission_id}' esta en '{source.status.value}'."
            )
        reason_clean = reason.strip()
        if not reason_clean:
            raise ValueError("Reabrir una mision terminada exige un motivo ('reason') no vacio.")

        merged_params = dict(source.parameters)
        if parameter_overrides:
            validate_parameter_names(parameter_overrides)
            merged_params.update(parameter_overrides)

        dest_batch = target_batch_id or batch_id
        new_mission = MissionItem(
            mission_id=new_mission_id,
            batch_id=dest_batch,
            template_id=source.template_id,
            title=source.title,
            objective=render_template_text(source.objective, {}) if "{{" not in source.objective else source.objective,
            parameters=merged_params,
            status=initial_status,
            owner=owner or source.owner,
            verification_checks=list(source.verification_checks),
            reopened_from=completed_mission_id,
        )
        new_mission.record_event("reopened_from_completed", f"Enlazada desde '{completed_mission_id}'. Motivo: {reason_clean}")
        self.add_mission(new_mission)
        source.record_event("spawned_follow_up", f"Generada mision enlazada '{new_mission_id}' en tanda '{dest_batch}'.")
        return new_mission

    def verify_mission(self, batch_id: str, mission_id: str) -> Tuple[bool, List[str]]:
        """Verificacion mecanica de integridad y completitud para un supervisor."""
        errors: List[str] = []
        mission = self.get_mission(batch_id, mission_id)

        if not mission.mission_id.strip():
            errors.append("mission_id vacio")
        if not mission.batch_id.strip():
            errors.append("batch_id vacio")
        if not mission.objective.strip():
            errors.append("objective vacio")

        if mission.status == MissionStatus.BLOQUEADA:
            if mission.blocker is None:
                errors.append("estado bloqueada sin BlockerInfo")
            else:
                if not mission.blocker.reason.strip():
                    errors.append("blocker.reason vacio")
                if not mission.blocker.unblocked_by.strip():
                    errors.append("blocker.unblocked_by vacio")
                if not mission.blocker.advances_while_blocked:
                    errors.append("blocker.advances_while_blocked vacio")

        if mission.status in {MissionStatus.EN_VERIFICACION, MissionStatus.TERMINADA}:
            if mission.result is None:
                errors.append(f"estado {mission.status.value} sin StructuredResult")
            else:
                if not mission.result.diff:
                    errors.append("result.diff vacio")
                if not mission.result.tests:
                    errors.append("result.tests vacio")
                if not mission.result.risks:
                    errors.append("result.risks vacio")
                if not mission.result.next_step.strip():
                    errors.append("result.next_step vacio")

        return (len(errors) == 0, errors)

    def batch_summary(self, batch_id: str) -> Dict[str, Any]:
        items = self.batches.get(batch_id, [])
        counts = {st.value: 0 for st in MissionStatus}
        verified_ok = 0
        verified_issues: Dict[str, List[str]] = {}

        for m in items:
            counts[m.status.value] += 1
            ok, errs = self.verify_mission(batch_id, m.mission_id)
            if ok:
                verified_ok += 1
            else:
                verified_issues[m.mission_id] = errs

        return {
            "queue_id": self.queue_id,
            "domain": self.domain,
            "batch_id": batch_id,
            "total_missions": len(items),
            "status_counts": counts,
            "mechanically_verified_ok": verified_ok,
            "verification_issues": verified_issues,
        }

    def save_json(self, path: str | Path, lock_timeout_sec: float = 5.0) -> Path:
        target = Path(path)
        lock_file = target.parent / f".{target.name}.lock"
        with file_lock(lock_file, timeout_sec=lock_timeout_sec):
            target.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "queue_id": self.queue_id,
                "domain": self.domain,
                "batches": {
                    b_id: [m.to_dict() for m in m_list]
                    for b_id, m_list in self.batches.items()
                },
            }
            temp_file = target.parent / f".{target.name}.tmp.{os.getpid()}"
            temp_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(temp_file, target)
        return target

    @classmethod
    def load_json(cls, path: str | Path, lock_timeout_sec: float = 5.0) -> "BatchQueue":
        target = Path(path)
        lock_file = target.parent / f".{target.name}.lock"
        with file_lock(lock_file, timeout_sec=lock_timeout_sec):
            raw = json.loads(target.read_text(encoding="utf-8"))
        queue = cls(queue_id=str(raw["queue_id"]), domain=str(raw["domain"]))
        for b_id, m_list in raw.get("batches", {}).items():
            for m_data in m_list:
                queue.add_mission(MissionItem.from_dict(m_data))
        return queue
