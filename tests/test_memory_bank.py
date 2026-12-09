from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from memory_bank import (
    EntryKind,
    MemoryEntry,
    WorkspaceMemoryBank,
    scan_for_secrets,
)
from memory_bank.ejemplo_flujos import build_memory_bank_workflows_example
from mission_queue import BatchQueue, MissionStatus, MissionTemplate


class MemoryBankTests(unittest.TestCase):
    def setUp(self) -> None:
        self.bank = WorkspaceMemoryBank(
            bank_id="bank-test",
            workspace_label="iglm/GemBridge",
        )

    def test_entry_schema_validation_for_all_six_kinds(self) -> None:
        # decision sin cita falla
        with self.assertRaises(ValueError):
            self.bank.add_entry(
                MemoryEntry(
                    entry_id="D-BAD",
                    kind=EntryKind.DECISION,
                    summary="Decision sin cita",
                )
            )

        # verified_fact sin fuente falla
        with self.assertRaises(ValueError):
            self.bank.add_entry(
                MemoryEntry(
                    entry_id="VF-BAD",
                    kind=EntryKind.VERIFIED_FACT,
                    summary="Hecho sin fuente",
                )
            )

        # blocker sin advances_while_blocked falla
        with self.assertRaises(ValueError):
            self.bank.add_entry(
                MemoryEntry(
                    entry_id="BLK-BAD",
                    kind=EntryKind.BLOCKER,
                    summary="Bloqueo incompleto",
                    unblocked_by="Raquel",
                    advances_while_blocked=[],
                )
            )

        # delivery sin evidence falla
        with self.assertRaises(ValueError):
            self.bank.add_entry(
                MemoryEntry(
                    entry_id="DEL-BAD",
                    kind=EntryKind.DELIVERY,
                    summary="Entrega sin evidencia",
                )
            )

        # Entradas validas de los 6 tipos
        self.bank.record_decision("D-1", "Usar bloqueo fcntl.", "mission_queue/__init__.py:59", batch_id="B-1")
        self.bank.record_verified_fact("VF-1", "Formula patron 280 g leonardita + 90 g KOH.", "parametros-base", batch_id="B-1")
        unv = self.bank.record_unverified_fact("UF-1", "Candidata 60 g KOH por verificar.", batch_id="B-1")
        self.assertEqual(unv.verification_status, "por-verificar")
        self.bank.record_convention("C-1", "No escribir secretos en JSON.", batch_id="B-1")
        self.bank.record_blocker("BLK-1", "Espera revision tecnica.", "Raquel", ["Preparar tabla comparativa"], batch_id="B-1")
        self.bank.record_delivery("DEL-1", "Modulo memory_bank implementado.", "tests/test_memory_bank.py", batch_id="B-1")

        self.assertEqual(len(self.bank.entries), 6)

    def test_search_recall_and_session_briefs(self) -> None:
        self.bank.record_convention("C-1", "Mantener pruebas unitarias en tests/.", batch_id="B-1")
        self.bank.record_decision("D-1", "Primera decision sobre tandas.", "ref-1", batch_id="B-1")
        self.bank.record_decision("D-2", "Segunda decision sobre recall.", "ref-2", batch_id="B-2")
        self.bank.record_decision("D-3", "Tercera decision sobre dosis humica.", "ref-3", batch_id="B-3")
        self.bank.record_unverified_fact("UF-1", "Candidata 60 g KOH por verificar.", batch_id="B-3")
        self.bank.record_blocker("BLK-1", "Pendiente validacion de 60 g KOH.", "Raquel", ["Revisar drench 3 cc/L"], batch_id="B-3")
        self.bank.record_delivery("DEL-1", "Entrega de ejemplo sin secretos.", "ejemplo_flujos.py", batch_id="B-3")

        recalled_two = self.bank.recall_recent_decisions(limit=2)
        self.assertEqual([d.entry_id for d in recalled_two], ["D-2", "D-3"])

        found = self.bank.search(query="60 g KOH")
        self.assertEqual({e.entry_id for e in found}, {"UF-1", "BLK-1"})

        opening = self.bank.opening_brief(recent_decisions_limit=2)
        self.assertEqual(len(opening["conventions"]), 1)
        self.assertEqual(len(opening["unverified_facts"]), 1)
        self.assertEqual(len(opening["active_blockers"]), 1)
        self.assertEqual([d["entry_id"] for d in opening["recent_decisions"]], ["D-2", "D-3"])

        closing = self.bank.closing_brief(batch_id="B-3", next_step="Verificar candidata 60 g KOH.")
        self.assertEqual(closing["deliveries_count"], 1)
        self.assertEqual(closing["decisions_count"], 1)
        self.assertEqual(closing["unverified_facts_count"], 1)
        self.assertEqual(closing["active_blockers_count"], 1)
        self.assertEqual(closing["next_step"], "Verificar candidata 60 g KOH.")

    def test_compaction_preserves_full_history(self) -> None:
        batch_id = "tanda-compactable"
        self.bank.record_decision("D-10", "Decision clave de la tanda.", "doc-1", batch_id=batch_id)
        self.bank.record_delivery("DEL-10", "Entrega intermedia 1.", "ev-1", batch_id=batch_id)
        self.bank.record_delivery("DEL-11", "Entrega intermedia 2.", "ev-2", batch_id=batch_id)

        record = self.bank.compact_batch(batch_id=batch_id)
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record.source_entry_ids, ["DEL-10", "DEL-11"])
        self.assertEqual(record.preserved_entry_ids, ["D-10"])

        # Ninguna entrada original fue borrada: sigue existiendo en bank.entries
        ids_all = [e.entry_id for e in self.bank.entries]
        for expected_id in ["D-10", "DEL-10", "DEL-11", record.digest_entry_id]:
            self.assertIn(expected_id, ids_all)

        d10 = next(e for e in self.bank.entries if e.entry_id == "D-10")
        del10 = next(e for e in self.bank.entries if e.entry_id == "DEL-10")
        self.assertIsNone(d10.compacted_into)
        self.assertEqual(del10.compacted_into, record.digest_entry_id)

        active_only = self.bank.search(batch_id=batch_id, include_compacted=False)
        self.assertNotIn("DEL-10", [e.entry_id for e in active_only])
        self.assertIn(record.digest_entry_id, [e.entry_id for e in active_only])

    def test_secret_sweep_rejects_sensitive_values(self) -> None:
        fake_gh_token = "ghp_" + ("a" * 24)
        fake_sk = "sk-" + ("b" * 24)
        self.assertTrue(len(scan_for_secrets({"note": f"token {fake_gh_token}"})) > 0)

        with self.assertRaises(ValueError):
            self.bank.record_decision(
                "D-SEC",
                f"Intento guardar clave {fake_sk}",
                "fuente-prueba",
                batch_id="B-SEC",
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            bank_path = Path(tmpdir) / "bank.json"
            self.bank.record_convention("C-OK", "Convencion limpia", batch_id="B-SEC")
            self.bank.save_json(bank_path)

            # Inyectar un secreto directamente en el JSON y comprobar rechazo al cargar
            raw_text = bank_path.read_text(encoding="utf-8")
            tampered_text = raw_text.replace("Convencion limpia", f"Bearer {fake_gh_token}1234567890")
            bank_path.write_text(tampered_text, encoding="utf-8")

            with self.assertRaises(ValueError):
                WorkspaceMemoryBank.load_json(bank_path)

    def test_concurrency_and_mission_queue_integration_and_example(self) -> None:
        tpl = MissionTemplate(
            template_id="tpl-integ",
            title="Integracion",
            objective_template="Ejecutar {{topic}}",
            required_params=["topic"],
        )
        queue = BatchQueue(queue_id="q-int", domain="test")
        m = tpl.instantiate("M-1", "B-INT", {"topic": "enlace memoria"}, status=MissionStatus.EN_CURSO)
        queue.add_mission(m)
        queue.transition(
            "B-INT",
            "M-1",
            MissionStatus.EN_VERIFICACION,
            result_data={
                "diff": ["Enlace memory_bank y mission_queue verificado."],
                "tests": ["Pruebas unitarias aprobadas."],
                "risks": ["Concurrencia alta requiere reintento en lock."],
                "next_step": "Guardar estado atomico.",
            },
        )
        queue.transition("B-INT", "M-1", MissionStatus.TERMINADA)

        linked = self.bank.link_mission_result(queue, "B-INT", "M-1")
        self.assertEqual(len(linked), 1)
        self.assertEqual(linked[0].kind, EntryKind.DELIVERY)
        self.assertEqual(linked[0].batch_id, "B-INT")
        self.assertEqual(linked[0].mission_id, "M-1")

        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "memory.json"
            errors: list[Exception] = []

            def worker(idx: int) -> None:
                try:
                    local_bank = WorkspaceMemoryBank(bank_id="bank-conc", workspace_label="iglm/GemBridge")
                    local_bank.record_verified_fact(
                        f"F-{idx}",
                        f"Hecho concurrente {idx}",
                        f"origen-{idx}",
                        batch_id="B-CONC",
                    )
                    local_bank.save_json(target)
                    reloaded = WorkspaceMemoryBank.load_json(target)
                    self.assertEqual(reloaded.bank_id, "bank-conc")
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(errors, [])
            self.assertTrue(target.exists())

        ex = build_memory_bank_workflows_example()
        self.assertEqual(ex["closing_brief"]["next_step"], "Verificar candidata de 60 g de KOH y avanzar tandas en verificacion.")
        all_summaries = " ".join(e.summary for e in WorkspaceMemoryBank(bank_id="tmp", workspace_label="tmp").entries)
        self.assertEqual(all_summaries, "")
        # Verificar datos del ejemplo en los briefs
        brief_blob = str(ex)
        self.assertIn("280 g de leonardita", brief_blob)
        self.assertIn("90 g de KOH", brief_blob)
        self.assertIn("3 cc por litro", brief_blob)
        self.assertIn("60 g de KOH por verificar", brief_blob)
        self.assertIn("280 g de leonardita en ambos escenarios", brief_blob)
        self.assertIn("tanda-cosecha-libro-01", brief_blob)
        self.assertIn("tanda-podcast-spotify-01", brief_blob)
        self.assertIn("tanda-curso-hotmart-30-01", brief_blob)
