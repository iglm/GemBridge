from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional

from mission_queue import BatchQueue, MissionItem, MissionStatus, file_lock, utc_now_iso


class EntryKind(str, Enum):
    DECISION = "decision"
    VERIFIED_FACT = "verified_fact"
    UNVERIFIED_FACT = "unverified_fact"
    CONVENTION = "convention"
    BLOCKER = "blocker"
    DELIVERY = "delivery"


_SECRET_PATTERNS: List[tuple[str, re.Pattern[str]]] = [
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]+=*\b", re.IGNORECASE)),
    ("openai_or_stripe_key", re.compile(r"\b(?:sk|pk|rk)-(?:proj-|live-|test-)?[A-Za-z0-9_-]{16,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z\-_]{25,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("password_assignment", re.compile(r"(?i)\b(?:password|passwd|api_key|apikey|secret_key|access_token)\s*[:=]\s*['\"]?[^\s'\";,]{8,}")),
]


def scan_for_secrets(payload: Any) -> List[str]:
    """Detecta posibles secretos o tokens en texto/estructuras antes de persistir."""
    findings: List[str] = []

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                key_str = str(k)
                if re.search(r"(?i)(api[_-]?key|secret|token|password|passwd|private[_-]?key)", key_str) and isinstance(v, str) and len(v.strip()) >= 8:
                    findings.append(f"{path}.{key_str}: clave sensible detectada")
                _walk(v, f"{path}.{key_str}")
        elif isinstance(node, (list, tuple)):
            for idx, v in enumerate(node):
                _walk(v, f"{path}[{idx}]")
        elif isinstance(node, str):
            for label, pattern in _SECRET_PATTERNS:
                if pattern.search(node):
                    findings.append(f"{path}: patron de secreto ({label})")

    _walk(payload, "entry")
    return findings


def assert_no_secrets(payload: Any) -> None:
    hits = scan_for_secrets(payload)
    if hits:
        raise ValueError(f"Escritura rechazada por barrido de secretos: {'; '.join(hits)}")


@dataclass
class MemoryEntry:
    entry_id: str
    kind: EntryKind
    summary: str
    tags: List[str] = field(default_factory=list)
    batch_id: Optional[str] = None
    mission_id: Optional[str] = None
    source_or_citation: Optional[str] = None
    evidence: Optional[str] = None
    unblocked_by: Optional[str] = None
    advances_while_blocked: List[str] = field(default_factory=list)
    verification_status: Optional[str] = None
    created_at: str = field(default_factory=utc_now_iso)
    compacted_into: Optional[str] = None

    def validate(self) -> None:
        if not self.entry_id.strip():
            raise ValueError("entry_id no puede estar vacio.")
        if not self.summary.strip():
            raise ValueError("summary no puede estar vacio.")
        if self.kind == EntryKind.DECISION and not (self.source_or_citation or "").strip():
            raise ValueError("Una entrada de tipo 'decision' exige 'source_or_citation' (cita o fundamento).")
        if self.kind == EntryKind.VERIFIED_FACT and not (self.source_or_citation or "").strip():
            raise ValueError("Una entrada de tipo 'verified_fact' exige 'source_or_citation' (fuente).")
        if self.kind == EntryKind.UNVERIFIED_FACT:
            status_val = (self.verification_status or "por-verificar").strip()
            if not status_val:
                raise ValueError("Una entrada de tipo 'unverified_fact' exige estado de verificacion.")
            self.verification_status = status_val
        if self.kind == EntryKind.BLOCKER:
            if not (self.unblocked_by or "").strip():
                raise ValueError("Una entrada de tipo 'blocker' exige 'unblocked_by'.")
            if not self.advances_while_blocked:
                raise ValueError("Una entrada de tipo 'blocker' exige 'advances_while_blocked'.")
        if self.kind == EntryKind.DELIVERY and not (self.evidence or "").strip():
            raise ValueError("Una entrada de tipo 'delivery' exige 'evidence'.")

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["kind"] = self.kind.value
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MemoryEntry":
        item = cls(
            entry_id=str(data["entry_id"]),
            kind=EntryKind(data["kind"]),
            summary=str(data["summary"]),
            tags=[str(t) for t in data.get("tags", [])],
            batch_id=data.get("batch_id"),
            mission_id=data.get("mission_id"),
            source_or_citation=data.get("source_or_citation"),
            evidence=data.get("evidence"),
            unblocked_by=data.get("unblocked_by"),
            advances_while_blocked=[str(a) for a in data.get("advances_while_blocked", [])],
            verification_status=data.get("verification_status"),
            created_at=str(data.get("created_at") or utc_now_iso()),
            compacted_into=data.get("compacted_into"),
        )
        item.validate()
        return item


@dataclass
class BatchCompactionRecord:
    compaction_id: str
    batch_id: str
    compacted_at: str
    source_entry_ids: List[str]
    preserved_entry_ids: List[str]
    digest_entry_id: str
    digest_summary: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "BatchCompactionRecord":
        return cls(
            compaction_id=str(data["compaction_id"]),
            batch_id=str(data["batch_id"]),
            compacted_at=str(data["compacted_at"]),
            source_entry_ids=[str(x) for x in data.get("source_entry_ids", [])],
            preserved_entry_ids=[str(x) for x in data.get("preserved_entry_ids", [])],
            digest_entry_id=str(data["digest_entry_id"]),
            digest_summary=str(data["digest_summary"]),
        )


@dataclass
class WorkspaceMemoryBank:
    bank_id: str
    workspace_label: str
    entries: List[MemoryEntry] = field(default_factory=list)
    compactions: List[BatchCompactionRecord] = field(default_factory=list)

    def add_entry(self, entry: MemoryEntry) -> MemoryEntry:
        entry.validate()
        assert_no_secrets(entry.to_dict())
        if any(e.entry_id == entry.entry_id for e in self.entries):
            raise ValueError(f"Entrada duplicada '{entry.entry_id}' en banco '{self.bank_id}'.")
        self.entries.append(entry)
        return entry

    def record_decision(
        self,
        entry_id: str,
        summary: str,
        citation: str,
        batch_id: Optional[str] = None,
        mission_id: Optional[str] = None,
        tags: Optional[List[str]] = None,
    ) -> MemoryEntry:
        return self.add_entry(
            MemoryEntry(
                entry_id=entry_id,
                kind=EntryKind.DECISION,
                summary=summary,
                source_or_citation=citation,
                batch_id=batch_id,
                mission_id=mission_id,
                tags=list(tags or []),
            )
        )

    def record_verified_fact(
        self,
        entry_id: str,
        summary: str,
        source: str,
        batch_id: Optional[str] = None,
        mission_id: Optional[str] = None,
        tags: Optional[List[str]] = None,
    ) -> MemoryEntry:
        return self.add_entry(
            MemoryEntry(
                entry_id=entry_id,
                kind=EntryKind.VERIFIED_FACT,
                summary=summary,
                source_or_citation=source,
                batch_id=batch_id,
                mission_id=mission_id,
                tags=list(tags or []),
            )
        )

    def record_unverified_fact(
        self,
        entry_id: str,
        summary: str,
        batch_id: Optional[str] = None,
        mission_id: Optional[str] = None,
        tags: Optional[List[str]] = None,
    ) -> MemoryEntry:
        return self.add_entry(
            MemoryEntry(
                entry_id=entry_id,
                kind=EntryKind.UNVERIFIED_FACT,
                summary=summary,
                verification_status="por-verificar",
                batch_id=batch_id,
                mission_id=mission_id,
                tags=list(tags or []),
            )
        )

    def record_convention(
        self,
        entry_id: str,
        summary: str,
        batch_id: Optional[str] = None,
        mission_id: Optional[str] = None,
        tags: Optional[List[str]] = None,
    ) -> MemoryEntry:
        return self.add_entry(
            MemoryEntry(
                entry_id=entry_id,
                kind=EntryKind.CONVENTION,
                summary=summary,
                batch_id=batch_id,
                mission_id=mission_id,
                tags=list(tags or []),
            )
        )

    def record_blocker(
        self,
        entry_id: str,
        summary: str,
        unblocked_by: str,
        advances_while_blocked: List[str],
        batch_id: Optional[str] = None,
        mission_id: Optional[str] = None,
        tags: Optional[List[str]] = None,
    ) -> MemoryEntry:
        return self.add_entry(
            MemoryEntry(
                entry_id=entry_id,
                kind=EntryKind.BLOCKER,
                summary=summary,
                unblocked_by=unblocked_by,
                advances_while_blocked=list(advances_while_blocked),
                batch_id=batch_id,
                mission_id=mission_id,
                tags=list(tags or []),
            )
        )

    def record_delivery(
        self,
        entry_id: str,
        summary: str,
        evidence: str,
        batch_id: Optional[str] = None,
        mission_id: Optional[str] = None,
        tags: Optional[List[str]] = None,
    ) -> MemoryEntry:
        return self.add_entry(
            MemoryEntry(
                entry_id=entry_id,
                kind=EntryKind.DELIVERY,
                summary=summary,
                evidence=evidence,
                batch_id=batch_id,
                mission_id=mission_id,
                tags=list(tags or []),
            )
        )

    def search(
        self,
        query: Optional[str] = None,
        kind: Optional[EntryKind] = None,
        batch_id: Optional[str] = None,
        mission_id: Optional[str] = None,
        include_compacted: bool = True,
    ) -> List[MemoryEntry]:
        q_norm = (query or "").strip().lower()
        results: List[MemoryEntry] = []
        for entry in self.entries:
            if not include_compacted and entry.compacted_into is not None:
                continue
            if kind is not None and entry.kind != kind:
                continue
            if batch_id is not None and entry.batch_id != batch_id:
                continue
            if mission_id is not None and entry.mission_id != mission_id:
                continue
            if q_norm:
                haystack = " ".join(
                    [
                        entry.entry_id,
                        entry.kind.value,
                        entry.summary,
                        " ".join(entry.tags),
                        entry.source_or_citation or "",
                        entry.evidence or "",
                        entry.unblocked_by or "",
                        " ".join(entry.advances_while_blocked),
                    ]
                ).lower()
                if q_norm not in haystack:
                    continue
            results.append(entry)
        return results

    def recall_recent_decisions(self, limit: int = 5, batch_id: Optional[str] = None) -> List[MemoryEntry]:
        decisions = self.search(kind=EntryKind.DECISION, batch_id=batch_id, include_compacted=True)
        return decisions[-limit:] if limit > 0 else []

    def link_mission_result(
        self,
        queue: BatchQueue,
        batch_id: str,
        mission_id: str,
        entry_prefix: Optional[str] = None,
    ) -> List[MemoryEntry]:
        """Enlaza mision, tanda y resultado estructurado (o bloqueo) de mission_queue al banco."""
        mission: MissionItem = queue.get_mission(batch_id, mission_id)
        prefix = entry_prefix or f"MEM-{batch_id}-{mission_id}"
        created: List[MemoryEntry] = []

        if mission.status == MissionStatus.BLOQUEADA and mission.blocker is not None:
            blk = self.record_blocker(
                entry_id=f"{prefix}-BLK",
                summary=f"[{batch_id}/{mission_id}] Bloqueada: {mission.blocker.reason}",
                unblocked_by=mission.blocker.unblocked_by,
                advances_while_blocked=list(mission.blocker.advances_while_blocked),
                batch_id=batch_id,
                mission_id=mission_id,
                tags=["mission_queue", "bloqueada", mission.template_id],
            )
            created.append(blk)

        if mission.result is not None:
            evidence_text = (
                f"Estado={mission.status.value} | "
                f"Diff: {'; '.join(mission.result.diff)} | "
                f"Tests: {'; '.join(mission.result.tests)} | "
                f"Riesgos: {'; '.join(mission.result.risks)} | "
                f"Siguiente paso: {mission.result.next_step}"
            )
            dlv = self.record_delivery(
                entry_id=f"{prefix}-RES",
                summary=f"[{batch_id}/{mission_id}] Resultado ({mission.status.value}): {mission.result.next_step}",
                evidence=evidence_text,
                batch_id=batch_id,
                mission_id=mission_id,
                tags=["mission_queue", mission.status.value, mission.template_id],
            )
            created.append(dlv)

        return created

    def compact_batch(
        self,
        batch_id: str,
        compaction_id: Optional[str] = None,
        keep_kinds: Optional[set[EntryKind]] = None,
    ) -> Optional[BatchCompactionRecord]:
        """Compacta entradas antiguas de una tanda en un digest sin borrar historia."""
        active_keep = keep_kinds if keep_kinds is not None else {
            EntryKind.DECISION,
            EntryKind.VERIFIED_FACT,
            EntryKind.UNVERIFIED_FACT,
            EntryKind.CONVENTION,
            EntryKind.BLOCKER,
        }
        batch_entries = [
            e for e in self.entries
            if e.batch_id == batch_id and e.compacted_into is None
        ]
        if not batch_entries:
            return None

        comp_id = compaction_id or f"cmp-{batch_id}-{len(self.compactions) + 1}"
        digest_id = f"DIGEST-{batch_id}-{len(self.compactions) + 1}"
        source_ids: List[str] = []
        preserved_ids: List[str] = []

        for entry in batch_entries:
            if entry.kind in active_keep:
                preserved_ids.append(entry.entry_id)
            else:
                entry.compacted_into = digest_id
                source_ids.append(entry.entry_id)

        digest_summary = (
            f"Compactacion tanda '{batch_id}': {len(source_ids)} entregas compactadas en '{digest_id}' "
            f"(historia conservada sin borrado); {len(preserved_ids)} entradas clave mantenidas activas."
        )
        digest_entry = MemoryEntry(
            entry_id=digest_id,
            kind=EntryKind.VERIFIED_FACT,
            summary=digest_summary,
            source_or_citation=f"compaction:{comp_id}",
            batch_id=batch_id,
            tags=["compaction", "digest", batch_id],
        )
        assert_no_secrets(digest_entry.to_dict())
        self.entries.append(digest_entry)

        record = BatchCompactionRecord(
            compaction_id=comp_id,
            batch_id=batch_id,
            compacted_at=utc_now_iso(),
            source_entry_ids=source_ids,
            preserved_entry_ids=preserved_ids,
            digest_entry_id=digest_id,
            digest_summary=digest_summary,
        )
        self.compactions.append(record)
        return record

    def opening_brief(self, recent_decisions_limit: int = 5) -> Dict[str, Any]:
        """Resumen de apertura de sesion con convenciones, pendientes por verificar, bloqueos y decisiones."""
        return {
            "bank_id": self.bank_id,
            "workspace_label": self.workspace_label,
            "total_entries": len(self.entries),
            "conventions": [e.to_dict() for e in self.search(kind=EntryKind.CONVENTION)],
            "unverified_facts": [e.to_dict() for e in self.search(kind=EntryKind.UNVERIFIED_FACT)],
            "active_blockers": [e.to_dict() for e in self.search(kind=EntryKind.BLOCKER, include_compacted=False)],
            "recent_decisions": [e.to_dict() for e in self.recall_recent_decisions(limit=recent_decisions_limit)],
        }

    def closing_brief(self, batch_id: Optional[str] = None, next_step: str = "Continuar siguiente tanda verificada.") -> Dict[str, Any]:
        """Resumen de cierre de sesion con entregas, decisiones, hechos por verificar y siguiente paso."""
        scoped = self.search(batch_id=batch_id) if batch_id else list(self.entries)
        deliveries = [e.to_dict() for e in scoped if e.kind == EntryKind.DELIVERY]
        decisions = [e.to_dict() for e in scoped if e.kind == EntryKind.DECISION]
        unverified = [e.to_dict() for e in scoped if e.kind == EntryKind.UNVERIFIED_FACT]
        blockers = [e.to_dict() for e in scoped if e.kind == EntryKind.BLOCKER and e.compacted_into is None]
        return {
            "bank_id": self.bank_id,
            "batch_id": batch_id,
            "deliveries_count": len(deliveries),
            "decisions_count": len(decisions),
            "unverified_facts_count": len(unverified),
            "active_blockers_count": len(blockers),
            "deliveries": deliveries,
            "unverified_facts": unverified,
            "active_blockers": blockers,
            "next_step": next_step,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bank_id": self.bank_id,
            "workspace_label": self.workspace_label,
            "entries": [e.to_dict() for e in self.entries],
            "compactions": [c.to_dict() for c in self.compactions],
        }

    def save_json(self, path: str | Path, lock_timeout_sec: float = 5.0) -> Path:
        target = Path(path)
        payload = self.to_dict()
        assert_no_secrets(payload)
        lock_file = target.parent / f".{target.name}.lock"
        with file_lock(lock_file, timeout_sec=lock_timeout_sec):
            target.parent.mkdir(parents=True, exist_ok=True)
            temp_file = target.parent / f".{target.name}.tmp.{os.getpid()}"
            temp_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(temp_file, target)
        return target

    @classmethod
    def load_json(cls, path: str | Path, lock_timeout_sec: float = 5.0) -> "WorkspaceMemoryBank":
        target = Path(path)
        lock_file = target.parent / f".{target.name}.lock"
        with file_lock(lock_file, timeout_sec=lock_timeout_sec):
            raw = json.loads(target.read_text(encoding="utf-8"))
        assert_no_secrets(raw)
        bank = cls(
            bank_id=str(raw["bank_id"]),
            workspace_label=str(raw["workspace_label"]),
        )
        for item in raw.get("entries", []):
            bank.entries.append(MemoryEntry.from_dict(item))
        for comp in raw.get("compactions", []):
            bank.compactions.append(BatchCompactionRecord.from_dict(comp))
        return bank
