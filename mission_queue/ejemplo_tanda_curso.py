from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mission_queue import BatchQueue, MissionStatus, MissionTemplate


def build_course_batch_demo() -> Dict[str, Any]:
    """Genera una tanda de ejemplo para produccion de episodios/modulos de un curso tecnico."""
    template = MissionTemplate(
        template_id="tpl-curso-modulo-v1",
        title="Preparar y verificar modulo de curso tecnico",
        objective_template=(
            "Estructurar guion, ejercicios practicos y rubrica del modulo '{{module_code}}: {{module_title}}' "
            "para el curso '{{course_name}}' (duracion objetivo: {{target_minutes}} min)."
        ),
        required_params=["course_name", "module_code", "module_title", "target_minutes"],
        verification_checks=[
            "Guion completo con objetivos medibles",
            "Caso practico reproducible sin dependencias externas",
            "Rubrica de evaluacion revisada por supervisor",
        ],
        default_owner="productor-curso",
    )

    queue = BatchQueue(queue_id="q-cursos-abiertos", domain="cursos-tecnicos")
    batch_id = "tanda-curso-01"

    # Mision 1: en-preparacion -> lista -> en-curso -> en-verificacion -> terminada
    m1 = template.instantiate(
        mission_id="MOD-01",
        batch_id=batch_id,
        parameters={
            "course_name": "Fundamentos de Automatizacion y Flujos",
            "module_code": "M01",
            "module_title": "Modelado de Tareas y Estados",
            "target_minutes": 25,
        },
        status=MissionStatus.EN_PREPARACION,
    )
    queue.add_mission(m1)
    queue.transition(batch_id, "MOD-01", MissionStatus.LISTA)
    queue.transition(batch_id, "MOD-01", MissionStatus.EN_CURSO)
    queue.transition(
        batch_id,
        "MOD-01",
        MissionStatus.EN_VERIFICACION,
        result_data={
            "diff": [
                "Creado borrador de guion M01 (24 min estimados).",
                "Agregado laboratorio practico con 3 casos de prueba.",
            ],
            "tests": [
                "Validacion de estructura de leccion: 4/4 secciones completas.",
                "Simulacion de laboratorio ejecutada de inicio a fin sin errores.",
            ],
            "risks": [
                "El tiempo estimado puede extenderse 3 minutos si el alumno rehace el paso 2.",
            ],
            "next_step": "Aprobacion final de Raquel para publicar MOD-01 en la tanda.",
        },
    )
    queue.transition(batch_id, "MOD-01", MissionStatus.TERMINADA)

    # Mision 2: bloqueada con bloqueo codificado (quien desbloquea + que si avanza)
    m2 = template.instantiate(
        mission_id="MOD-02",
        batch_id=batch_id,
        parameters={
            "course_name": "Fundamentos de Automatizacion y Flujos",
            "module_code": "M02",
            "module_title": "Verificacion Mecanica de Entregables",
            "target_minutes": 30,
        },
        status=MissionStatus.LISTA,
    )
    queue.add_mission(m2)
    queue.transition(batch_id, "MOD-02", MissionStatus.EN_CURSO)
    queue.transition(
        batch_id,
        "MOD-02",
        MissionStatus.BLOQUEADA,
        blocker_data={
            "reason": "Pendiente confirmacion del temario definitivo de evaluacion practica.",
            "unblocked_by": "Raquel (coordinadora academica)",
            "advances_while_blocked": [
                "Redaccion de notas de apoyo y glosario tecnico del modulo M02.",
                "Preparacion de plantilla base de ejercicios y casos limite.",
            ],
        },
    )

    # Mision 3: queda en-preparacion
    m3 = template.instantiate(
        mission_id="MOD-03",
        batch_id=batch_id,
        parameters={
            "course_name": "Fundamentos de Automatizacion y Flujos",
            "module_code": "M03",
            "module_title": "Cierre, Retroalimentacion y Siguiente Iteracion",
            "target_minutes": 20,
        },
        status=MissionStatus.EN_PREPARACION,
    )
    queue.add_mission(m3)

    summary = queue.batch_summary(batch_id)
    verifications = {
        m.mission_id: queue.verify_mission(batch_id, m.mission_id)
        for m in queue.batches[batch_id]
    }
    return {
        "summary": summary,
        "verifications": {k: {"ok": v[0], "errors": v[1]} for k, v in verifications.items()},
        "missions": [m.to_dict() for m in queue.batches[batch_id]],
    }


def main() -> None:
    report = build_course_batch_demo()
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
