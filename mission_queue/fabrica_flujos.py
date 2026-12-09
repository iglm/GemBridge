from __future__ import annotations

"""DOMAIN EXAMPLES -- not core.

The 9 templates below are one operator's real workflows (courses, podcast,
field sheets, dosing). They stay as worked examples of MissionTemplate;
the generic, upstream-friendly registry is
mission_queue/templates_generic.py. Do not add domain vocabulary to core
modules; add it here or under examples/ instead.
"""

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mission_queue import BatchQueue, MissionStatus, MissionTemplate


def get_workflow_templates() -> Dict[str, MissionTemplate]:
    """Devuelve las 9 plantillas parametrizadas para los flujos operativos solicitados."""
    return {
        "cosecha_maxima_libro": MissionTemplate(
            template_id="tpl-cosecha-maxima-libro-v1",
            title="Cosecha maxima de ideas y estructura por libro",
            objective_template=(
                "Extraer tesis centrales, frameworks y casos aplicables del libro '{{book_title}}' "
                "({{chapters_count}} capitulos) enfocados en '{{target_application}}'."
            ),
            required_params=["book_title", "chapters_count", "target_application"],
            verification_checks=[
                "Resumen sintetico por capitulo sin relleno",
                "Al menos 3 ideas accionables con contexto de aplicacion",
                "Cita o referencia exacta de capitulo/seccion por idea",
            ],
            default_owner="editor-conocimiento",
        ),
        "podcast_spotify": MissionTemplate(
            template_id="tpl-podcast-spotify-v1",
            title="Produccion y verificacion de episodio de podcast en Spotify",
            objective_template=(
                "Preparar guion, escaleta y metadatos de publicacion para '{{show_name}}' "
                "episodio '{{episode_code}}: {{episode_title}}' ({{duration_minutes}} min)."
            ),
            required_params=["show_name", "episode_code", "episode_title", "duration_minutes"],
            verification_checks=[
                "Gancho inicial, bloques tematicos y cierre definidos",
                "Descripcion para Spotify y marcas de tiempo verificadas",
                "Revision libre de datos sensibles o no verificados",
            ],
            default_owner="productor-audio",
        ),
        "curso_hotmart_30usd": MissionTemplate(
            template_id="tpl-curso-hotmart-30usd-v1",
            title="Diseno y empaquetado de modulo de curso Hotmart (US$30)",
            objective_template=(
                "Construir modulo '{{module_code}}: {{module_title}}' para el curso '{{course_title}}' "
                "(precio de referencia US${{price_usd}}, entrega '{{deliverable_format}}')."
            ),
            required_params=["course_title", "module_code", "module_title", "price_usd", "deliverable_format"],
            verification_checks=[
                "Promesa clara del modulo alineada con oferta US$30",
                "Ejercicio practico o plantilla descargable completa",
                "Criterios de cierre comprobados por supervisor",
            ],
            default_owner="disenador-curso",
        ),
        "ficha_campo_cafetera": MissionTemplate(
            template_id="tpl-ficha-campo-cafetera-v1",
            title="Ficha tecnica de campo cafetera por lote",
            objective_template=(
                "Consolidar ficha de campo del lote '{{lot_code}}' en zona '{{zone_label}}' "
                "(variedad '{{variety}}', fenologia '{{phenology_stage}}')."
            ),
            required_params=["lot_code", "zone_label", "variety", "phenology_stage"],
            verification_checks=[
                "Variables agronomicas registradas con unidades explicitas",
                "Observaciones fitosanitarias y de manejo separadas de supuestos",
                "Recomendacion de campo verificada por agronomia",
            ],
            default_owner="extension-campo",
        ),
        "inventario_sin_duplicados": MissionTemplate(
            template_id="tpl-inventario-sin-duplicados-v1",
            title="Depuracion y consolidacion de inventario sin duplicados",
            objective_template=(
                "Normalizar y deduplicar inventario '{{inventory_name}}' usando clave canonica '{{dedup_key}}' "
                "para '{{items_count}}' registros de origen."
            ),
            required_params=["inventory_name", "dedup_key", "items_count"],
            verification_checks=[
                "Cero claves canonicas duplicadas en salida final",
                "Trazabilidad de registros fusionados o descartados",
                "Totales conciliados antes y despues de deduplicar",
            ],
            default_owner="operaciones-datos",
        ),
        "detector_afirmaciones_sin_fuente": MissionTemplate(
            template_id="tpl-detector-afirmaciones-sin-fuente-v1",
            title="Auditoria de afirmaciones sin fuente en borrador tecnico",
            objective_template=(
                "Detectar y marcar afirmaciones sin respaldo verificable en el documento '{{doc_ref}}' "
                "(secciones revisadas: {{sections_count}}, umbral de evidencia: '{{evidence_rule}}')."
            ),
            required_params=["doc_ref", "sections_count", "evidence_rule"],
            verification_checks=[
                "Cada afirmacion sin fuente tiene ubicacion y estado marcado",
                "No se inventan citas ni fuentes inexistentes",
                "Lista de pendientes de verificacion priorizada",
            ],
            default_owner="revisor-tecnico",
        ),
        "calculadora_dosis_humica": MissionTemplate(
            template_id="tpl-calculadora-dosis-humica-v1",
            title="Calculo y verificacion de dosis humica y drench",
            objective_template=(
                "Calcular preparacion humica para '{{target_volume_l}}' L de drench a {{drench_cc_per_l}} cc por litro "
                "(patron: {{leonardite_pattern_g}} g leonardita + {{koh_pattern_g}} g KOH; candidata: {{candidate_koh_g}} g KOH por verificar; "
                "leonardita se mantiene en {{leonardite_pattern_g}} g en ambos escenarios)."
            ),
            required_params=[
                "target_volume_l",
                "drench_cc_per_l",
                "leonardite_pattern_g",
                "koh_pattern_g",
                "candidate_koh_g",
            ],
            verification_checks=[
                "Patron de 280 g leonardita + 90 g KOH y drench de 3 cc por litro explicitados",
                "Candidata de 60 g KOH marcada explicitamente como por verificar, manteniendo 280 g de leonardita en ambos escenarios",
                "Unidades y volumen total de drench comprobados sin ambiguedad",
            ],
            default_owner="nutricion-suelos",
        ),
        "evaluacion_agentes": MissionTemplate(
            template_id="tpl-evaluacion-agentes-v1",
            title="Evaluacion objetiva de desempeno de agente",
            objective_template=(
                "Evaluar agente '{{agent_label}}' en suite '{{benchmark_suite}}' "
                "({{tasks_evaluated}} tareas, criterio principal: '{{primary_metric}}')."
            ),
            required_params=["agent_label", "benchmark_suite", "tasks_evaluated", "primary_metric"],
            verification_checks=[
                "Resultados medidos sobre casos reproducibles",
                "Fallos y limitaciones documentados sin sesgo",
                "Recomendacion concreta de ajuste o aprobacion",
            ],
            default_owner="calidad-agentes",
        ),
        "tablero_obreros": MissionTemplate(
            template_id="tpl-tablero-obreros-v1",
            title="Tablero operativo de cuadrilla y jornales por tanda",
            objective_template=(
                "Organizar tablero de jornales '{{board_id}}' para frente '{{work_front}}' "
                "({{workers_count}} obreros, jornada '{{shift_window}}')."
            ),
            required_params=["board_id", "work_front", "workers_count", "shift_window"],
            verification_checks=[
                "Asignaciones claras por frente sin solapamientos confusos",
                "Bloqueos de cuadrilla con responsable y avance paralelo definido",
                "Cierre de jornada listo para verificacion del supervisor",
            ],
            default_owner="coordinador-cuadrilla",
        ),
    }


def _sample_result(diff_item: str, test_item: str, risk_item: str, next_step: str) -> Dict[str, Any]:
    return {
        "diff": [diff_item],
        "tests": [test_item],
        "risks": [risk_item],
        "next_step": next_step,
    }


def build_all_workflows_factory() -> Dict[str, Any]:
    """Construye una cola con tandas y ejemplos completos para los 9 flujos solicitados."""
    templates = get_workflow_templates()
    queue = BatchQueue(queue_id="q-utilidades-reales", domain="fabrica-flujos")

    # 1. Cosecha maxima por libro (terminada + reapertura enlazada)
    b_libro = "tanda-cosecha-libro-01"
    m_libro_1 = templates["cosecha_maxima_libro"].instantiate(
        mission_id="LIB-01",
        batch_id=b_libro,
        parameters={
            "book_title": "Sistemas de Trabajo Iterativo",
            "chapters_count": 8,
            "target_application": "manuales practicos y flujos de trabajo",
        },
        status=MissionStatus.EN_PREPARACION,
    )
    queue.add_mission(m_libro_1)
    queue.transition(b_libro, "LIB-01", MissionStatus.LISTA)
    queue.transition(b_libro, "LIB-01", MissionStatus.EN_CURSO)
    queue.transition(
        b_libro,
        "LIB-01",
        MissionStatus.EN_VERIFICACION,
        result_data=_sample_result(
            "Extraidos 12 principios y 4 matrices aplicables de los 8 capitulos.",
            "Verificada trazabilidad capitulo-principio en los 12 elementos.",
            "Algunas analogias requieren adaptacion al contexto local antes de usarse.",
            "Raquel aprueba el cierre de LIB-01 o solicita edicion enlazada.",
        ),
    )
    queue.transition(b_libro, "LIB-01", MissionStatus.TERMINADA)
    m_libro_2 = queue.reopen_completed_mission(
        batch_id=b_libro,
        completed_mission_id="LIB-01",
        new_mission_id="LIB-01-REV1",
        reason="Ampliar ejemplos practicos de cierre de capitulo tras revision.",
        parameter_overrides={"target_application": "guias breves de estudio y plantillas"},
        initial_status=MissionStatus.LISTA,
    )

    # 2. Podcast Spotify (en-verificacion)
    b_pod = "tanda-podcast-spotify-01"
    m_pod = templates["podcast_spotify"].instantiate(
        mission_id="POD-01",
        batch_id=b_pod,
        parameters={
            "show_name": "Bitacora de Flujos",
            "episode_code": "EP-01",
            "episode_title": "Tandas claras sin caos operativo",
            "duration_minutes": 18,
        },
        status=MissionStatus.LISTA,
    )
    queue.add_mission(m_pod)
    queue.transition(b_pod, "POD-01", MissionStatus.EN_CURSO)
    queue.transition(
        b_pod,
        "POD-01",
        MissionStatus.EN_VERIFICACION,
        result_data=_sample_result(
            "Redactado guion de 18 min, escaleta de 3 bloques y descripcion para Spotify.",
            "Comprobada duracion estimada por conteo de palabras y marcas de tiempo.",
            "Ajuste fino de ritmo de locucion pendiente de grabacion.",
            "Raquel revisa guion y escaleta para pasar POD-01 a terminada.",
        ),
    )

    # 3. Curso Hotmart US$30 (lista)
    b_cur = "tanda-curso-hotmart-30-01"
    m_cur = templates["curso_hotmart_30usd"].instantiate(
        mission_id="HOT-01",
        batch_id=b_cur,
        parameters={
            "course_title": "Organizacion Operativa con Tandas",
            "module_code": "MOD-01",
            "module_title": "De idea suelta a entrega verificable",
            "price_usd": 30,
            "deliverable_format": "leccion + plantilla descargable",
        },
        status=MissionStatus.EN_PREPARACION,
    )
    queue.add_mission(m_cur)
    queue.transition(b_cur, "HOT-01", MissionStatus.LISTA)

    # 4. Ficha de campo cafetera (en-curso)
    b_caf = "tanda-ficha-cafetera-01"
    m_caf = templates["ficha_campo_cafetera"].instantiate(
        mission_id="CAF-01",
        batch_id=b_caf,
        parameters={
            "lot_code": "LOTE-A",
            "zone_label": "Ladera Media",
            "variety": "Variedad Mejorada",
            "phenology_stage": "llenado de grano",
        },
        status=MissionStatus.LISTA,
    )
    queue.add_mission(m_caf)
    queue.transition(b_caf, "CAF-01", MissionStatus.EN_CURSO)

    # 5. Inventario sin duplicados (terminada)
    b_inv = "tanda-inventario-sin-duplicados-01"
    m_inv = templates["inventario_sin_duplicados"].instantiate(
        mission_id="INV-01",
        batch_id=b_inv,
        parameters={
            "inventory_name": "Insumos y Herramientas de Tanda",
            "dedup_key": "codigo_item_normalizado",
            "items_count": 45,
        },
        status=MissionStatus.LISTA,
    )
    queue.add_mission(m_inv)
    queue.transition(b_inv, "INV-01", MissionStatus.EN_CURSO)
    queue.transition(
        b_inv,
        "INV-01",
        MissionStatus.EN_VERIFICACION,
        result_data=_sample_result(
            "Consolidados 45 registros en 41 items unicos con log de 4 duplicados fusionados.",
            "Prueba automatizada confirma 0 duplicados por clave canonica.",
            "Registros con codigo manual mal escrito requieren revision puntual.",
            "Archivar catalogo depurado y usar como base de la siguiente tanda.",
        ),
    )
    queue.transition(b_inv, "INV-01", MissionStatus.TERMINADA)

    # 6. Detector de afirmaciones sin fuente (en-verificacion)
    b_af = "tanda-afirmaciones-sin-fuente-01"
    m_af = templates["detector_afirmaciones_sin_fuente"].instantiate(
        mission_id="AF-01",
        batch_id=b_af,
        parameters={
            "doc_ref": "borrador_guia_tecnica_v1",
            "sections_count": 6,
            "evidence_rule": "toda cifra o afirmacion causal requiere fuente explicita",
        },
        status=MissionStatus.LISTA,
    )
    queue.add_mission(m_af)
    queue.transition(b_af, "AF-01", MissionStatus.EN_CURSO)
    queue.transition(
        b_af,
        "AF-01",
        MissionStatus.EN_VERIFICACION,
        result_data=_sample_result(
            "Marcadas 5 afirmaciones sin cita explicita en secciones 2 y 4.",
            "Revision por reglas de oraciones numericas y causales ejecutada sobre 6 secciones.",
            "Un parrafo ambiguo puede requerir criterio de dominio para decidir si necesita fuente.",
            "Completar fuentes faltantes o suavizar redaccion antes de cerrar AF-01.",
        ),
    )

    # 7. Calculadora de dosis humica (bloqueada con patron 280g leonardita + 90g KOH, drench 3 cc/L, candidata 60g KOH por verificar, leonardita 280g en ambos escenarios)
    b_hum = "tanda-dosis-humica-01"
    m_hum = templates["calculadora_dosis_humica"].instantiate(
        mission_id="HUM-01",
        batch_id=b_hum,
        parameters={
            "target_volume_l": 200,
            "drench_cc_per_l": 3,
            "leonardite_pattern_g": 280,
            "koh_pattern_g": 90,
            "candidate_koh_g": 60,
        },
        status=MissionStatus.LISTA,
    )
    queue.add_mission(m_hum)
    queue.transition(b_hum, "HUM-01", MissionStatus.EN_CURSO)
    queue.transition(
        b_hum,
        "HUM-01",
        MissionStatus.BLOQUEADA,
        blocker_data={
            "reason": (
                "La candidata de 60 g KOH esta por verificar frente al patron de 280 g de leonardita + 90 g de KOH "
                "y drench de 3 cc por litro; leonardita sigue en 280 g en ambos escenarios."
            ),
            "unblocked_by": "Raquel y validacion tecnica de formulacion",
            "advances_while_blocked": [
                "Calcular volumen total de drench requerido (200 L x 3 cc por litro = 600 cc de preparado) y planilla de mezclado.",
                "Preparar tabla comparativa manteniendo 280 g de leonardita en ambos escenarios y la candidata de 60 g KOH por verificar.",
            ],
        },
    )

    # 8. Evaluacion de agentes (en-verificacion)
    b_ag = "tanda-evaluacion-agentes-01"
    m_ag = templates["evaluacion_agentes"].instantiate(
        mission_id="AGE-01",
        batch_id=b_ag,
        parameters={
            "agent_label": "agente-resumen-v2",
            "benchmark_suite": "suite-extraccion-estructurada",
            "tasks_evaluated": 15,
            "primary_metric": "completitud de campos obligatorios",
        },
        status=MissionStatus.LISTA,
    )
    queue.add_mission(m_ag)
    queue.transition(b_ag, "AGE-01", MissionStatus.EN_CURSO)
    queue.transition(
        b_ag,
        "AGE-01",
        MissionStatus.EN_VERIFICACION,
        result_data=_sample_result(
            "Registrados resultados de 15/15 casos con metricas por categoria.",
            "Ejecucion repetible de la suite de evaluacion completada.",
            "En 2 casos extensos se alargo el formato de salida y requiere ajuste de prompt.",
            "Aplicar ajuste de formato y reevaluar los 2 casos observados.",
        ),
    )

    # 9. Tablero de obreros (en-curso)
    b_obr = "tanda-tablero-obreros-01"
    m_obr = templates["tablero_obreros"].instantiate(
        mission_id="OBR-01",
        batch_id=b_obr,
        parameters={
            "board_id": "TAB-JORNADA-01",
            "work_front": "Adecuacion de senderos y drenajes",
            "workers_count": 6,
            "shift_window": "07:00-15:00",
        },
        status=MissionStatus.LISTA,
    )
    queue.add_mission(m_obr)
    queue.transition(b_obr, "OBR-01", MissionStatus.EN_CURSO)

    batch_ids: List[str] = [
        b_libro,
        b_pod,
        b_cur,
        b_caf,
        b_inv,
        b_af,
        b_hum,
        b_ag,
        b_obr,
    ]
    summaries = {bid: queue.batch_summary(bid) for bid in batch_ids}
    return {
        "queue_id": queue.queue_id,
        "domain": queue.domain,
        "workflows_count": len(templates),
        "reopened_link_check": {
            "source_mission_id": m_libro_1.mission_id,
            "source_status": m_libro_1.status.value,
            "new_mission_id": m_libro_2.mission_id,
            "reopened_from": m_libro_2.reopened_from,
        },
        "batch_summaries": summaries,
    }


def main() -> None:
    print(json.dumps(build_all_workflows_factory(), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
