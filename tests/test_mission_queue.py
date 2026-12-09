from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from mission_queue import (
    BatchQueue,
    MissionStatus,
    MissionTemplate,
    render_template_text,
)
from mission_queue.ejemplo_tanda_curso import build_course_batch_demo
from mission_queue.fabrica_flujos import (
    build_all_workflows_factory,
    get_workflow_templates,
)


class MissionQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.template = MissionTemplate(
            template_id="tpl-test-v1",
            title="Tarea parametrizada",
            objective_template="Procesar lote {{batch_code}} en {{channel}} con limite {{max_items}}.",
            required_params=["batch_code", "channel", "max_items"],
            verification_checks=["Salida valida", "Sin datos sensibles"],
            default_owner="agente-test",
        )
        self.queue = BatchQueue(queue_id="q-test", domain="pruebas")

    def test_template_rendering_and_missing_param(self) -> None:
        rendered = render_template_text(
            "Canal {{channel}} / Lote {{batch_code}}",
            {"channel": "podcast", "batch_code": "EP-04"},
        )
        self.assertEqual(rendered, "Canal podcast / Lote EP-04")

        with self.assertRaises(ValueError):
            self.template.instantiate(
                mission_id="M-1",
                batch_id="B-1",
                parameters={"batch_code": "B1", "channel": "curso"},
            )

    def test_all_six_statuses_and_mechanical_verification(self) -> None:
        m = self.template.instantiate(
            mission_id="M-10",
            batch_id="B-1",
            parameters={"batch_code": "B1", "channel": "curso", "max_items": 5},
            status=MissionStatus.EN_PREPARACION,
        )
        self.queue.add_mission(m)
        self.assertEqual(m.status, MissionStatus.EN_PREPARACION)

        self.queue.transition("B-1", "M-10", MissionStatus.LISTA)
        self.assertEqual(m.status, MissionStatus.LISTA)

        self.queue.transition("B-1", "M-10", MissionStatus.EN_CURSO)
        self.assertEqual(m.status, MissionStatus.EN_CURSO)

        self.queue.transition(
            "B-1",
            "M-10",
            MissionStatus.BLOQUEADA,
            blocker_data={
                "reason": "Falta validacion de escaleta por parte de supervision.",
                "unblocked_by": "Raquel",
                "advances_while_blocked": ["Preparar notas complementarias", "Revisar duracion"],
            },
        )
        self.assertEqual(m.status, MissionStatus.BLOQUEADA)
        ok_blocked, errs_blocked = self.queue.verify_mission("B-1", "M-10")
        self.assertTrue(ok_blocked, f"Errores inesperados en bloqueada: {errs_blocked}")

        self.queue.transition("B-1", "M-10", MissionStatus.EN_CURSO)
        self.assertIsNone(m.blocker)
        self.queue.transition(
            "B-1",
            "M-10",
            MissionStatus.EN_VERIFICACION,
            result_data={
                "diff": ["Agregado modulo mission_queue/__init__.py"],
                "tests": ["unittest suite pasa al 100%"],
                "risks": ["Requiere revision humana de criterios de dominio"],
                "next_step": "Raquel revisa y aprueba cierre de M-10",
            },
        )
        self.assertEqual(m.status, MissionStatus.EN_VERIFICACION)
        self.queue.transition("B-1", "M-10", MissionStatus.TERMINADA)
        self.assertEqual(m.status, MissionStatus.TERMINADA)

        ok_done, errs_done = self.queue.verify_mission("B-1", "M-10")
        self.assertTrue(ok_done, f"Errores inesperados en terminada: {errs_done}")

    def test_rejects_incomplete_blocker_and_incomplete_result(self) -> None:
        m = self.template.instantiate(
            mission_id="M-20",
            batch_id="B-2",
            parameters={"batch_code": "B2", "channel": "podcast", "max_items": 3},
            status=MissionStatus.EN_CURSO,
        )
        self.queue.add_mission(m)

        with self.assertRaises(ValueError):
            self.queue.transition(
                "B-2",
                "M-20",
                MissionStatus.BLOQUEADA,
                blocker_data={
                    "reason": "Falta insumo",
                    "unblocked_by": "Raquel",
                    "advances_while_blocked": [],
                },
            )

        with self.assertRaises(ValueError):
            self.queue.transition(
                "B-2",
                "M-20",
                MissionStatus.EN_VERIFICACION,
                result_data={
                    "diff": ["Cambio A"],
                    "tests": ["Prueba A"],
                    "risks": ["Riesgo A"],
                    "next_step": "",
                },
            )

    def test_reopen_completed_creates_linked_mission_without_mutating_completed(self) -> None:
        m = self.template.instantiate(
            mission_id="M-30",
            batch_id="B-3",
            parameters={"batch_code": "B3", "channel": "curso", "max_items": 10},
            status=MissionStatus.EN_CURSO,
        )
        self.queue.add_mission(m)
        self.queue.transition(
            "B-3",
            "M-30",
            MissionStatus.EN_VERIFICACION,
            result_data={
                "diff": ["Entrega inicial completada"],
                "tests": ["Verificacion inicial aprobada"],
                "risks": ["Posible actualizacion futura de temario"],
                "next_step": "Cerrar tanda B-3",
            },
        )
        self.queue.transition("B-3", "M-30", MissionStatus.TERMINADA)
        linked = self.queue.reopen_completed_mission(
            batch_id="B-3",
            completed_mission_id="M-30",
            new_mission_id="M-30-R1",
            reason="Ajustar ejercicios practicos con nueva retroalimentacion.",
            parameter_overrides={"max_items": 12},
            initial_status=MissionStatus.LISTA,
        )
        completed_after = self.queue.get_mission("B-3", "M-30")
        self.assertEqual(completed_after.status, MissionStatus.TERMINADA)
        self.assertEqual(linked.reopened_from, "M-30")
        self.assertEqual(linked.parameters["max_items"], 12)
        self.assertEqual(linked.status, MissionStatus.LISTA)

        # No permite reabrir una mision que no este terminada
        with self.assertRaises(ValueError):
            self.queue.reopen_completed_mission(
                batch_id="B-3",
                completed_mission_id="M-30-R1",
                new_mission_id="M-30-R2",
                reason="Intento invalido desde lista",
            )

    def test_persistence_with_lock_and_course_batch_example(self) -> None:
        report = build_course_batch_demo()
        self.assertEqual(report["summary"]["total_missions"], 3)
        self.assertEqual(report["summary"]["mechanically_verified_ok"], 3)
        self.assertEqual(report["summary"]["verification_issues"], {})

        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "queue.json"
            self.queue.add_mission(
                self.template.instantiate(
                    mission_id="M-40",
                    batch_id="B-4",
                    parameters={"batch_code": "B4", "channel": "podcast", "max_items": 2},
                )
            )
            errors: list[Exception] = []

            def worker(idx: int) -> None:
                try:
                    q = BatchQueue(queue_id="q-concurrente", domain="pruebas")
                    q.add_mission(
                        self.template.instantiate(
                            mission_id=f"M-W-{idx}",
                            batch_id="B-CONC",
                            parameters={"batch_code": f"W{idx}", "channel": "curso", "max_items": idx + 1},
                        )
                    )
                    q.save_json(target)
                    loaded = BatchQueue.load_json(target)
                    self.assertEqual(loaded.queue_id, "q-concurrente")
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(errors, [])
            self.assertTrue(target.exists())

    def test_all_nine_workflows_factory_and_humic_pattern(self) -> None:
        templates = get_workflow_templates()
        expected_keys = {
            "cosecha_maxima_libro",
            "podcast_spotify",
            "curso_hotmart_30usd",
            "ficha_campo_cafetera",
            "inventario_sin_duplicados",
            "detector_afirmaciones_sin_fuente",
            "calculadora_dosis_humica",
            "evaluacion_agentes",
            "tablero_obreros",
        }
        self.assertEqual(set(templates.keys()), expected_keys)

        humic_tpl = templates["calculadora_dosis_humica"]
        self.assertIn("candidate_koh_g", humic_tpl.required_params)
        self.assertNotIn("candidate_leonardite_g", humic_tpl.required_params)

        humic_mission = humic_tpl.instantiate(
            mission_id="HUM-CHECK",
            batch_id="tanda-dosis-humica-01",
            parameters={
                "target_volume_l": 100,
                "drench_cc_per_l": 3,
                "leonardite_pattern_g": 280,
                "koh_pattern_g": 90,
                "candidate_koh_g": 60,
            },
        )
        self.assertEqual(humic_mission.parameters["leonardite_pattern_g"], 280)
        self.assertEqual(humic_mission.parameters["koh_pattern_g"], 90)
        self.assertEqual(humic_mission.parameters["drench_cc_per_l"], 3)
        self.assertEqual(humic_mission.parameters["candidate_koh_g"], 60)
        self.assertIn("280 g leonardita", humic_mission.objective)
        self.assertIn("90 g KOH", humic_mission.objective)
        self.assertIn("3 cc por litro", humic_mission.objective)
        self.assertIn("60 g KOH por verificar", humic_mission.objective)
        self.assertIn("280 g en ambos escenarios", humic_mission.objective)

        factory_report = build_all_workflows_factory()
        self.assertEqual(factory_report["workflows_count"], 9)
        self.assertEqual(len(factory_report["batch_summaries"]), 9)
        for batch_id, summary in factory_report["batch_summaries"].items():
            self.assertEqual(
                summary["mechanically_verified_ok"],
                summary["total_missions"],
                f"Fallo de verificacion en {batch_id}: {summary}",
            )


if __name__ == "__main__":
    unittest.main()
