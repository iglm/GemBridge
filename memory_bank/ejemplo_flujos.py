from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from memory_bank import WorkspaceMemoryBank
from mission_queue import BatchQueue, MissionStatus
from mission_queue.fabrica_flujos import get_workflow_templates


def build_memory_bank_workflows_example() -> Dict[str, Any]:
    """Ejecuta un ejemplo completo de memory_bank + mission_queue sin datos sensibles."""
    templates = get_workflow_templates()
    queue = BatchQueue(queue_id="q-gembridge-memoria", domain="flujos-operativos")
    bank = WorkspaceMemoryBank(
        bank_id="mem-iglm-gembridge",
        workspace_label="iglm/GemBridge",
    )

    # Convencion de workspace para evitar repetir errores entre sesiones
    bank.record_convention(
        entry_id="CONV-01",
        summary="Toda mision pasa por en-verificacion con diff, tests, risks y next_step antes de terminada; reaperturas crean mision enlazada.",
        batch_id="global",
        tags=["convencion", "mission_queue"],
    )

    # 1. Cosecha por libro
    b_cosecha = "tanda-cosecha-libro-01"
    m_cosecha = templates["cosecha_maxima_libro"].instantiate(
        mission_id="COS-01",
        batch_id=b_cosecha,
        parameters={
            "book_title": "Manual de Sistemas Operativos",
            "chapters_count": 6,
            "target_application": "plantillas de estudio y listas de verificacion",
        },
        status=MissionStatus.EN_CURSO,
    )
    queue.add_mission(m_cosecha)
    queue.transition(
        b_cosecha,
        "COS-01",
        MissionStatus.EN_VERIFICACION,
        result_data={
            "diff": ["Extraidos 9 principios y 3 plantillas de los 6 capitulos."],
            "tests": ["Comprobada correspondencia capitulo-principio en 9/9 items."],
            "risks": ["Algunos ejemplos requieren ajuste a casos locales."],
            "next_step": "Revisar plantillas extraidas en la siguiente tanda.",
        },
    )
    queue.transition(b_cosecha, "COS-01", MissionStatus.TERMINADA)
    bank.record_decision(
        entry_id="DEC-COS-01",
        summary="Agrupar ideas de cosecha por libro en plantillas reutilizables antes de redactar guiones.",
        citation="cierre-tanda:tanda-cosecha-libro-01/COS-01",
        batch_id=b_cosecha,
        mission_id="COS-01",
        tags=["cosecha", "libro"],
    )
    bank.link_mission_result(queue, b_cosecha, "COS-01")

    # 2. Podcast
    b_podcast = "tanda-podcast-spotify-01"
    m_podcast = templates["podcast_spotify"].instantiate(
        mission_id="POD-02",
        batch_id=b_podcast,
        parameters={
            "show_name": "Notas de Taller",
            "episode_code": "EP-02",
            "episode_title": "Memoria de proyecto entre sesiones",
            "duration_minutes": 16,
        },
        status=MissionStatus.EN_CURSO,
    )
    queue.add_mission(m_podcast)
    queue.transition(
        b_podcast,
        "POD-02",
        MissionStatus.EN_VERIFICACION,
        result_data={
            "diff": ["Creada escaleta de 16 minutos y notas del episodio EP-02."],
            "tests": ["Verificada duracion estimada y ausencia de datos sensibles."],
            "risks": ["Pendiente grabacion de voz y mezcla final."],
            "next_step": "Grabar locucion piloto y validar marcas de tiempo.",
        },
    )
    bank.record_verified_fact(
        entry_id="FACT-POD-02",
        summary="La escaleta de EP-02 quedo estructurada en 3 bloques para 16 minutos.",
        source="mission_queue:tanda-podcast-spotify-01/POD-02",
        batch_id=b_podcast,
        mission_id="POD-02",
        tags=["podcast", "spotify"],
    )
    bank.link_mission_result(queue, b_podcast, "POD-02")

    # 3. Hotmart
    b_hotmart = "tanda-curso-hotmart-30-01"
    m_hotmart = templates["curso_hotmart_30usd"].instantiate(
        mission_id="HOT-02",
        batch_id=b_hotmart,
        parameters={
            "course_title": "Tandas y Memoria Operativa",
            "module_code": "MOD-02",
            "module_title": "Cierre verificable y registro de decisiones",
            "price_usd": 30,
            "deliverable_format": "leccion corta + guia descargable",
        },
        status=MissionStatus.EN_CURSO,
    )
    queue.add_mission(m_hotmart)
    queue.transition(
        b_hotmart,
        "HOT-02",
        MissionStatus.EN_VERIFICACION,
        result_data={
            "diff": ["Definido modulo MOD-02 del curso de US$30 con plantilla de cierre."],
            "tests": ["Validada alineacion entre objetivo del modulo y entregable descargable."],
            "risks": ["Aun no se prueba con estudiantes externos."],
            "next_step": "Completar ejercicio practico del modulo MOD-02.",
        },
    )
    bank.record_decision(
        entry_id="DEC-HOT-02",
        summary="Mantener cada modulo del curso de US$30 acotado a un entregable practico verificable.",
        citation="diseno-curso:tanda-curso-hotmart-30-01/HOT-02",
        batch_id=b_hotmart,
        mission_id="HOT-02",
        tags=["hotmart", "curso"],
    )
    bank.link_mission_result(queue, b_hotmart, "HOT-02")

    # 4. Dosis humica (patron 280 g leonardita + 90 g KOH, drench 3 cc por litro, candidata 60 g KOH por verificar, leonardita 280 g en ambos escenarios)
    b_humica = "tanda-dosis-humica-01"
    m_humica = templates["calculadora_dosis_humica"].instantiate(
        mission_id="HUM-02",
        batch_id=b_humica,
        parameters={
            "target_volume_l": 100,
            "drench_cc_per_l": 3,
            "leonardite_pattern_g": 280,
            "koh_pattern_g": 90,
            "candidate_koh_g": 60,
        },
        status=MissionStatus.EN_CURSO,
    )
    queue.add_mission(m_humica)
    bank.record_verified_fact(
        entry_id="FACT-HUM-PATRON",
        summary="Formula patron registrada: 280 g de leonardita + 90 g de KOH, con drench de 3 cc por litro.",
        source="parametros-formula:calculadora_dosis_humica",
        batch_id=b_humica,
        mission_id="HUM-02",
        tags=["dosis-humica", "patron"],
    )
    bank.record_unverified_fact(
        entry_id="UNV-HUM-60G-KOH",
        summary="Candidata de 60 g de KOH por verificar (leonardita se mantiene en 280 g en ambos escenarios; drench 3 cc por litro).",
        batch_id=b_humica,
        mission_id="HUM-02",
        tags=["dosis-humica", "koh", "por-verificar"],
    )
    queue.transition(
        b_humica,
        "HUM-02",
        MissionStatus.BLOQUEADA,
        blocker_data={
            "reason": "Candidata de 60 g de KOH por verificar frente al patron de 280 g de leonardita + 90 g de KOH (drench 3 cc por litro); leonardita sigue en 280 g en ambos escenarios.",
            "unblocked_by": "Raquel y validacion tecnica de formulacion",
            "advances_while_blocked": [
                "Preparar planilla de calculo de drench a 3 cc por litro.",
                "Documentar comparativa manteniendo 280 g de leonardita en ambos escenarios.",
            ],
        },
    )
    bank.link_mission_result(queue, b_humica, "HUM-02")

    return {
        "opening_brief": bank.opening_brief(recent_decisions_limit=5),
        "closing_brief": bank.closing_brief(next_step="Verificar candidata de 60 g de KOH y avanzar tandas en verificacion."),
        "recent_decisions": [d.to_dict() for d in bank.recall_recent_decisions(limit=5)],
        "total_entries": len(bank.entries),
    }


def main() -> None:
    print(json.dumps(build_memory_bank_workflows_example(), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
