"""Tests de fallos reales del nucleo casa (evaluacion externa 2026-12-09).

No happy path: JSON corrupto, transiciones ilegales, secretos con formatos
variados, compactacion que no borra, reapertura trazable y lock presente.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from memory_bank import WorkspaceMemoryBank, scan_for_secrets
from mission_queue import BatchQueue, MissionStatus, MissionTemplate, file_lock


def _queue_with_mission() -> BatchQueue:
    q = BatchQueue(queue_id="q-fallos", domain="pruebas")
    tpl = MissionTemplate(
        template_id="t1", title="Tarea {{nombre}}",
        objective_template="Hacer {{nombre}}", required_params=["nombre"])
    q.add_mission(tpl.instantiate(
        batch_id="B1", mission_id="M1", parameters={"nombre": "prueba"}, status=MissionStatus.EN_PREPARACION))
    return q


class FailureModesTests(unittest.TestCase):
    def test_corrupt_json_fails_loud_not_silent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "queue.json"
            bad.write_text("{esto no es json", encoding="utf-8")
            with self.assertRaises((json.JSONDecodeError, ValueError)):
                BatchQueue.load_json(bad)
            bad2 = Path(td) / "bank.json"
            bad2.write_text("[1,2", encoding="utf-8")
            with self.assertRaises((json.JSONDecodeError, ValueError)):
                WorkspaceMemoryBank.load_json(bad2)

    def test_illegal_transition_en_curso_to_terminada_rejected(self) -> None:
        q = _queue_with_mission()
        q.transition("B1", "M1", MissionStatus.LISTA)
        q.transition("B1", "M1", MissionStatus.EN_CURSO)
        with self.assertRaises(ValueError):
            q.transition("B1", "M1", MissionStatus.TERMINADA)

    def test_blocked_without_blocker_info_rejected(self) -> None:
        q = _queue_with_mission()
        q.transition("B1", "M1", MissionStatus.LISTA)
        with self.assertRaises(ValueError):
            q.transition("B1", "M1", MissionStatus.BLOQUEADA)

    def test_secret_scan_catches_common_formats(self) -> None:
        samples = [
            {"k": "ghp_" + "A" * 36},
            {"h": "Authorization: Bearer " + "x" * 24},
            {"api_key": "sk-" + "b" * 32},
            {"pem": "-----BEGIN PRIVATE KEY-----"},
        ]
        for s in samples:
            self.assertTrue(scan_for_secrets(s), f"no detecto: {list(s)}")
        self.assertFalse(scan_for_secrets(
            {"nota": "release 1.2.3 shipped on friday, no secrets here"}))

    def test_memory_rejects_secret_entry(self) -> None:
        bank = WorkspaceMemoryBank(bank_id="b", workspace_label="w")
        with self.assertRaises(ValueError):
            bank.record_convention("C-BAD", "token ghp_" + "A" * 36)

    def test_compaction_never_deletes_history(self) -> None:
        bank = WorkspaceMemoryBank(bank_id="b", workspace_label="w")
        bank.record_decision("D1", "Decision.", "ref", batch_id="B1")
        bank.record_delivery("E1", "Entrega.", "evidencia", batch_id="B1")
        before = len(bank.entries)
        bank.compact_batch(batch_id="B1")
        self.assertGreaterEqual(len(bank.entries), before)
        self.assertIn("E1", [e.entry_id for e in bank.entries])

    def test_save_load_roundtrip_and_lock_file(self) -> None:
        q = _queue_with_mission()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "queue.json"
            q.save_json(path)
            loaded = BatchQueue.load_json(path)
            self.assertEqual(
                loaded.get_mission("B1", "M1").mission_id, "M1")
            # Escritura atomica: no queda temporal huerfano con contenido parcial
            leftovers = [p for p in Path(td).iterdir()
                         if p.suffix == ".tmp"]
            self.assertEqual(leftovers, [])

    def test_lock_contention_times_out_not_hangs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / "x.lock"
            with file_lock(lock, timeout_sec=1.0):
                with self.assertRaises(TimeoutError):
                    with file_lock(lock, timeout_sec=0.2):
                        pass

    def test_missing_parameter_rejected(self) -> None:
        tpl = MissionTemplate(
            template_id="t", title="X {{a}}", objective_template="Y {{a}}",
            required_params=["a"])
        with self.assertRaises(ValueError):
            tpl.instantiate(batch_id="B", mission_id="M", parameters={})


if __name__ == "__main__":
    unittest.main()
