"""Workspaces paralelos por frente, con aislamiento verificable.

Cada frente (cursos, podcast, código, datos, libros) trabaja en su propio
workspace saneado, con checkpoint propio y sin pisar a los demás. El
registro valida rutas distintas, nombres seguros y ausencia de rutas
sensibles conocidas; no crea secretos ni toca el host fuera de lo dado.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from memory_bank import assert_no_secrets
from mission_queue import utc_now_iso

_FORBIDDEN_PARTS = {".ssh", ".env", "credentials", "secrets", "caso-luisa", "bot-juan-carlos"}
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,40}$")


@dataclass
class WorkspaceSlot:
    name: str
    path: str
    frente: str
    owner_agent: str = ""
    checkpoint_id: str = ""
    created_at: str = field(default_factory=utc_now_iso)

    def validate(self) -> None:
        if not _NAME_RE.match(self.name):
            raise ValueError(f"nombre de workspace inválido: {self.name!r}")
        parts = {p.lower() for p in Path(self.path).parts}
        bad = parts & _FORBIDDEN_PARTS
        if bad:
            raise ValueError(f"workspace apunta a ruta sensible: {sorted(bad)}")
        if not self.frente.strip():
            raise ValueError("frente es obligatorio")


class ParallelWorkspaces:
    def __init__(self) -> None:
        self.slots: Dict[str, WorkspaceSlot] = {}

    def register(self, slot: WorkspaceSlot) -> WorkspaceSlot:
        slot.validate()
        assert_no_secrets({"name": slot.name, "path": slot.path, "frente": slot.frente})
        resolved = str(Path(slot.path).resolve()) if Path(slot.path).is_absolute() else slot.path
        for existing in self.slots.values():
            other = str(Path(existing.path).resolve()) if Path(existing.path).is_absolute() else existing.path
            if existing.name == slot.name:
                raise ValueError(f"workspace duplicado: {slot.name}")
            if other == resolved:
                raise ValueError(f"ruta ya usada por {existing.name}: {slot.path}")
            if resolved.startswith(other.rstrip("/") + "/") or other.startswith(resolved.rstrip("/") + "/"):
                raise ValueError(f"workspaces anidados no permitidos: {existing.name} y {slot.name}")
        self.slots[slot.name] = slot
        return slot

    def allocate(self, frente: str, base_dir: str, owner_agent: str = "") -> WorkspaceSlot:
        slug = re.sub(r"[^a-z0-9]+", "-", frente.lower()).strip("-") or "frente"
        name = slug
        suffix = 2
        while name in self.slots:
            name = f"{slug}-{suffix}"
            suffix += 1
        return self.register(WorkspaceSlot(
            name=name, path=str(Path(base_dir) / name), frente=frente, owner_agent=owner_agent))

    def by_frente(self, frente: str) -> List[WorkspaceSlot]:
        return [s for s in self.slots.values() if s.frente == frente]

    def summary(self) -> Dict[str, Any]:
        return {
            "workspaces": len(self.slots),
            "frentes": sorted({s.frente for s in self.slots.values()}),
            "slots": [
                {"name": s.name, "path": s.path, "frente": s.frente,
                 "owner_agent": s.owner_agent, "checkpoint_id": s.checkpoint_id}
                for s in sorted(self.slots.values(), key=lambda x: x.name)
            ],
        }
