import tempfile, unittest
from pathlib import Path
from memory_bank import WorkspaceMemoryBank
from mission_queue import MissionItem, StructuredResult
from supervised_swarm import Budget, Risk, Role, SupervisedSwarm, Worker

def workers():
    return [
        Worker("gemini", [Role.PRODUCTOR], ["codigo"], 90, 0.0),
        Worker("raquel", [Role.EVALUADOR, Role.MEMORIA], ["codigo"], 92, 0.01),
        Worker("muse", [Role.DECISOR, Role.EVALUADOR], ["codigo"], 96, 0.05),
        Worker("pago", [Role.PRODUCTOR], ["codigo"], 95, 10.0),
    ]

def mission(mid="M-1"):
    return MissionItem(mission_id=mid, batch_id="tanda-1", template_id="t", title="T", objective="O")

class SwarmTests(unittest.TestCase):
    def test_routing_free_producer_distinct_evaluator_memory(self):
        memory = WorkspaceMemoryBank("b", "ws")
        swarm = SupervisedSwarm(workers(), Budget(total_usd=1), memory=memory)
        a = swarm.plan_mission(mission(), capability="codigo", risk=Risk.MEDIO, task_kind="codigo")
        self.assertEqual(a.producer, "gemini"); self.assertNotEqual(a.evaluator, a.producer)
        self.assertTrue(memory.search("enjambre") or memory.entries)
    def test_budget_blocks_paid_without_free(self):
        swarm = SupervisedSwarm([w for w in workers() if w.agent != "gemini"], Budget(total_usd=1))
        with self.assertRaises(ValueError): swarm.plan_mission(mission(), capability="codigo")
    def test_high_risk_three_distinct_and_no_self_approval(self):
        swarm = SupervisedSwarm(workers(), Budget(total_usd=10))
        a = swarm.plan_mission(mission(), capability="codigo", risk=Risk.ALTO, task_kind="codigo")
        self.assertEqual(len({a.producer, a.evaluator, a.decisor}), 3)
        result = StructuredResult(diff=["x"], tests=["ok"], risks=["r"], next_step="seguir")
        with self.assertRaises(ValueError):
            swarm.complete_mission("M-1", a.producer, True, result, 90)
        out = swarm.complete_mission("M-1", a.evaluator, True, result, 90, lesson="Re-correr suite tras reescribir.")
        self.assertEqual(out["status"], "terminada")
    def test_panel_and_persistence(self):
        swarm = SupervisedSwarm(workers(), Budget(total_usd=5))
        swarm.plan_mission(mission(), capability="codigo")
        panel = swarm.panel(); self.assertIn("swarm", panel)
        self.assertIn("Enjambre supervisado", swarm.render_panel_markdown())
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "swarm.json"; swarm.save_json(path)
            loaded = SupervisedSwarm.load_json(path)
            self.assertIn("M-1", loaded.assignments)

if __name__ == "__main__": unittest.main()
