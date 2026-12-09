import tempfile
import unittest
from pathlib import Path

from agent_metrics import AgentMetrics, AgentRun
from assisted_update import UpdateCandidate, plan_assisted_update
from memory_bank import WorkspaceMemoryBank
from mission_queue import BatchQueue, MissionItem, MissionStatus
from parallel_workspaces import ParallelWorkspaces, WorkspaceSlot
from worker_panel import build_panel, render_panel_markdown


class TestUtilidadesCasa(unittest.TestCase):
    def test_agent_metrics_ranking_y_persistencia(self):
        metrics = AgentMetrics()
        metrics.record(AgentRun("gemini", "codigo", 90, 0.0, 120, 0, True))
        metrics.record(AgentRun("opencode", "codigo", 80, 0.0, 200, 1, False))
        ranking = metrics.ranking("codigo")
        self.assertEqual(ranking[0]["agent"], "gemini")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "metrics.json"
            metrics.save_json(path)
            loaded = AgentMetrics.load_json(path)
            self.assertEqual(len(loaded.runs), 2)

    def test_agent_metrics_rechaza_secreto(self):
        metrics = AgentMetrics()
        with self.assertRaises(Exception):
            metrics.record(AgentRun("x", "codigo", 50, note="api_key=supersecreto123"))

    def test_parallel_workspaces_aislamiento(self):
        registry = ParallelWorkspaces()
        registry.allocate("cursos", "/tmp/ws-casa", "muse-7")
        registry.allocate("podcast", "/tmp/ws-casa", "muse-8")
        self.assertEqual(registry.summary()["workspaces"], 2)
        with self.assertRaises(ValueError):
            registry.register(WorkspaceSlot("malo", "/tmp/ws-casa/cursos/sub", "cursos"))
        with self.assertRaises(ValueError):
            registry.register(WorkspaceSlot("secreto", "/home/x/.ssh/ws", "codigo"))

    def test_assisted_update_nunca_auto_aplica(self):
        plan = plan_assisted_update(UpdateCandidate(
            "0.8.0", "0.9.0", "MIT", "novedades", ["oauth", "tunel"]))
        self.assertTrue(plan["is_newer"])
        self.assertTrue(plan["license_ok"])
        self.assertFalse(plan["auto_apply"])
        self.assertEqual(plan["decision"], "probar-aislada")
        self.assertIn("oauth", plan["watch_areas_touched"])
        old = plan_assisted_update(UpdateCandidate("0.8.0", "0.8.0", "", ""))
        self.assertEqual(old["decision"], "no-adoptar-todavia")

    def test_worker_panel_agrega_todo(self):
        queue = BatchQueue("q1", "casa")
        queue.add_mission(MissionItem("M-1", "tanda-1", "tpl", "Curso", "Objetivo"))
        queue.transition("tanda-1", "M-1", MissionStatus.LISTA)
        queue.transition("tanda-1", "M-1", MissionStatus.BLOQUEADA, blocker_data={
            "reason": "falta portada", "unblocked_by": "muse-7",
            "advances_while_blocked": "quiz y descripcion"})
        memory = WorkspaceMemoryBank("bank-1", "fork")
        metrics = AgentMetrics([AgentRun("gemini", "codigo", 90, verified=True)])
        workspaces = ParallelWorkspaces()
        workspaces.allocate("cursos", "/tmp/ws-casa")
        panel = build_panel(queue, memory, metrics, workspaces)
        self.assertEqual(panel["missions_by_status"]["bloqueada"], 1)
        self.assertEqual(panel["blockers"][0]["unblocked_by"], "muse-7")
        md = render_panel_markdown(panel)
        self.assertIn("Panel de obreros", md)
        self.assertIn("gemini", md)
        self.assertIn("cursos", md)


if __name__ == "__main__":
    unittest.main()
