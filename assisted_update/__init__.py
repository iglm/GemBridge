"""Actualización asistida de GemBridge: detectar, resumir, probar, decidir.

Nunca actualiza a ciegas ni aplica nada solo: produce el plan verificable
contra la línea base instalada, con checklist de licencia, dependencias,
OAuth, túnel, checkpoints y frontera de rutas, prueba aislada y reversión.
Adoptar exige palabra expresa del dueño o misión determinada.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from mission_queue import utc_now_iso


def _version_tuple(version: str) -> tuple:
    nums = re.findall(r"\d+", version or "")
    return tuple(int(n) for n in nums[:4]) or (0,)


@dataclass
class UpdateCandidate:
    current_version: str
    candidate_version: str
    license_name: str = ""
    release_notes: str = ""
    changed_areas: List[str] = field(default_factory=list)


_WATCH_AREAS = ["licencia", "dependencias", "oauth", "tunel", "checkpoints", "frontera-rutas", "herramientas"]


def plan_assisted_update(candidate: UpdateCandidate) -> Dict[str, Any]:
    current = _version_tuple(candidate.current_version)
    newer = _version_tuple(candidate.candidate_version)
    is_newer = newer > current
    license_ok = candidate.license_name.strip().upper() in {"MIT", "APACHE-2.0", "BSD-3-CLAUSE", "BSD-2-CLAUSE"}
    touched = [a for a in _WATCH_AREAS if a in {x.lower() for x in candidate.changed_areas}]
    steps = [
        "Leer release notes y diff contra la línea base instalada.",
        "Verificar licencia de código, pesos y dependencias nuevas.",
        "Probar candidata aislada: doctor, salud, 401 sin credenciales, rutas que escapan rechazadas, sensible invisible, shell deshabilitado en standard, checkpoint y rollback.",
        "Correr suite completa y comparar contra baseline de errores conocidos: cero regresiones nuevas.",
        "Tarea real pequeña en workspace saneado, verificada por agente distinto del productor.",
        "Adoptar solo con palabra expresa del dueño o misión determinada; registrar reversión a la línea base.",
    ]
    return {
        "generated_at": utc_now_iso(),
        "current_version": candidate.current_version,
        "candidate_version": candidate.candidate_version,
        "is_newer": is_newer,
        "license_ok": license_ok,
        "license_name": candidate.license_name or "[por verificar]",
        "watch_areas_touched": touched,
        "decision": "probar-aislada" if (is_newer and license_ok) else "no-adoptar-todavia",
        "auto_apply": False,
        "steps": steps,
        "rollback": f"Reinstalar línea base {candidate.current_version} y restaurar checkpoint previo; main espejo upstream, mejoras en ramas casa/*.",
        "release_notes_excerpt": (candidate.release_notes or "")[:500],
    }
