"""调度核心与服务层自测（标准库 unittest，运行：python -m unittest discover -s tests -v）。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.scheduler import Port, Scenario, build_greedy_plan, feasible_sequence  # noqa: E402
from app.service import DrillService, ServiceError  # noqa: E402


def make_scenario(budget, online, recovers, now=0.0):
    """online: [(id, watts)]; recovers: [(id, peak, duration, steady)]."""
    scn = Scenario(budget=budget, now=now)
    for pid, w in online:
        scn.ports[pid] = Port(id=pid, role="ONLINE", steady_power=w, status="ONLINE")
    for pid, peak, dur, steady in recovers:
        scn.ports[pid] = Port(id=pid, role="RECOVER", steady_power=steady,
                              peak_power=peak, startup_duration=dur)
    return scn


class TestFeasibility(unittest.TestCase):
    def test_all_immediate_when_budget_allows(self):
        scn = make_scenario(400, [("O1", 90)],
                            [("C1", 90, 4, 60), ("C2", 75, 2, 55)])
        plan = build_greedy_plan(scn)
        self.assertTrue(plan.feasible)
        self.assertEqual([e.port_id for e in plan.entries], ["C1", "C2"])
        self.assertTrue(all(e.power_on_at == 0 for e in plan.entries))

    def test_staggered_start_respects_peak_budget(self):
        # 预算 400，在线 90；C1/C2/C3 可在 t=0 同启（峰值合计 270+90=360），
        # C4 需等 t=3 C3 转稳态后才能启动（t=0 同启将达 455W 超限）。
        scn = make_scenario(400, [("O1", 90)], [
            ("C1", 90, 4, 60), ("C2", 75, 2, 55),
            ("C3", 105, 3, 40), ("C4", 95, 5, 30),
        ])
        plan = build_greedy_plan(scn)
        self.assertTrue(plan.feasible)
        at = {e.port_id: e.power_on_at for e in plan.entries}
        self.assertEqual(at, {"C1": 0, "C2": 0, "C3": 0, "C4": 3})
        # 手工核对每个事件时刻的总占用均不超预算
        sim = scn.snapshot()
        for t in sorted({e.power_on_at for e in plan.entries}
                        | {e.finish_at for e in plan.entries}):
            sim.now = t
            for p in list(sim.ports.values()):
                if p.status == "STARTING" and p.finish_at <= t:
                    p.status = "STEADY"
            for e in plan.entries:
                p = sim.ports[e.port_id]
                if p.status == "OFF" and e.power_on_at <= t:
                    p.status, p.powered_on_at, p.finish_at = (
                        "STARTING", e.power_on_at, e.finish_at)
            self.assertLessEqual(sim.current_draw(), 400 + 1e-9)

    def test_steady_overflow_has_no_plan(self):
        scn = make_scenario(200, [("O1", 90)], [
            ("C1", 80, 2, 70), ("C2", 80, 2, 70),
        ])
        plan = build_greedy_plan(scn)
        self.assertFalse(plan.feasible)
        self.assertEqual(plan.reason["code"], "STEADY_OVERFLOW")

    def test_peak_not_sequenceable(self):
        # 稳态合计可容纳，但任意端口启动瞬间都超预算
        scn = make_scenario(150, [("O1", 90)], [
            ("C1", 70, 2, 30), ("C2", 70, 2, 30),
        ])
        plan = build_greedy_plan(scn)
        self.assertFalse(plan.feasible)
        self.assertEqual(plan.reason["code"], "PEAK_NOT_SEQUENCEABLE")
        self.assertFalse(feasible_sequence(150, 90, scn.remaining_ports()))

    def test_backtracks_when_first_candidate_leads_to_dead_end(self):
        # 预算 100：X 峰值 90/稳态 90/启动 1（启动后不会释放任何空间）；
        # Y、Z 各峰值 20/稳态 10/启动 1。
        # t=0 若按 id 先开 X（90W），Y/Z 任何时刻都无法再启动 -> 死分支；
        # 必须回退，改开 Y、Z，待二者稳态（20W）后仍无法启动 X（20+90>100），
        # 故该数据整体不可行——断言给出不可行原因且不产生上电表。
        scn = make_scenario(100, [], [
            ("X", 90, 1, 90),
            ("Y", 20, 1, 10),
            ("Z", 20, 1, 10),
        ])
        plan = build_greedy_plan(scn)
        self.assertFalse(plan.feasible)
        self.assertEqual(plan.reason["code"], "STEADY_OVERFLOW")
        self.assertEqual(plan.entries, [])

    def test_backtrack_finds_alternative_feasible_order(self):
        # 预算 100：A 峰值 90/稳态 80（启动 1）；B 峰值 20/稳态 10（启动 1）。
        # 先 A 后 B 可行（t=1：80+20=100），先 B 后 A 也可行（t=1：10+90=100）。
        # 两种次序都应被搜索接受，且任意时刻不超预算。
        scn = make_scenario(100, [], [
            ("A", 90, 1, 80),
            ("B", 20, 1, 10),
        ])
        plan = build_greedy_plan(scn)
        self.assertTrue(plan.feasible)
        self.assertEqual(sorted(e.port_id for e in plan.entries), ["A", "B"])
        self.assertEqual({e.power_on_at for e in plan.entries}, {0.0, 1.0})

    def test_backtrack_required_when_first_ordering_blocks_peaks(self):
        # 预算 120：稳态合计 110 可容纳，但 A 峰值 90/稳态 80，
        # B、C 各峰值 30/稳态 15、启动 1。
        # t=0 若先开 A（90W），B/C 峰值 30 此刻加不进来（90+30>120）；
        # 正确次序是 B/C 先开（60W），t=1 转稳态（30W）后 A 再启动（30+90=120）。
        scn = make_scenario(120, [], [
            ("A", 90, 1, 80),
            ("B", 30, 1, 15),
            ("C", 30, 1, 15),
        ])
        plan = build_greedy_plan(scn)
        self.assertTrue(plan.feasible)
        at = {e.port_id: e.power_on_at for e in plan.entries}
        self.assertEqual(at["B"], 0)
        self.assertEqual(at["C"], 0)
        self.assertEqual(at["A"], 1)  # 回溯后 A 被推迟到 B/C 转稳态

    def test_no_port_can_start_now_but_starts_later(self):
        # 在线 50，预算 100：
        # A 峰值 50，t=0 可开（50+50=100），t=1 转稳态 10；
        # B 峰值 40，t=0 开不了，t=1 占用 50+10+40=100 可以开。
        scn = make_scenario(100, [("O1", 50)], [
            ("A", 50, 1, 10),
            ("B", 40, 1, 40),
        ])
        plan = build_greedy_plan(scn)
        self.assertTrue(plan.feasible)
        at = {e.port_id: e.power_on_at for e in plan.entries}
        self.assertEqual(at["A"], 0)
        self.assertEqual(at["B"], 1)

    def test_ordering_search_finds_non_obvious_sequence(self):
        # 需要特定次序才能串行启动的场景
        scn = make_scenario(100, [], [
            ("A", 100, 1, 10),
            ("B", 90, 1, 80),
        ])
        # A 先启动：峰值 100 可行 -> 稳态 10；再 B：10+90=100 可行
        self.assertTrue(feasible_sequence(100, 0, scn.remaining_ports()))
        plan = build_greedy_plan(scn)
        self.assertTrue(plan.feasible)
        self.assertEqual(plan.entries[0].port_id, "A")

    def test_peak_must_be_at_least_steady(self):
        svc = DrillService()
        with self.assertRaises(ServiceError) as cm:
            svc.configure(300, [
                {"id": "C1", "role": "RECOVER", "steady_power": 80,
                 "peak_power": 70, "startup_duration": 2},
            ])
        self.assertEqual(cm.exception.status_code, 422)


class TestServiceLifecycle(unittest.TestCase):
    def setUp(self):
        self.svc = DrillService()

    def _demo(self):
        return self.svc.configure(400, [
            {"id": "O1", "role": "ONLINE", "steady_power": 60},
            {"id": "O2", "role": "ONLINE", "steady_power": 30},
            {"id": "C1", "role": "RECOVER", "peak_power": 90,
             "startup_duration": 4, "steady_power": 60},
            {"id": "C2", "role": "RECOVER", "peak_power": 75,
             "startup_duration": 2, "steady_power": 55},
            {"id": "C3", "role": "RECOVER", "peak_power": 105,
             "startup_duration": 3, "steady_power": 40},
            {"id": "C4", "role": "RECOVER", "peak_power": 95,
             "startup_duration": 5, "steady_power": 30},
        ])

    def test_configure_and_immediate_power_on(self):
        snap = self._demo()
        self.assertTrue(snap["plan"]["feasible"])
        # t=0：C1/C2/C3 同时启动均安全（90+90+75+105=360 <= 400），C4 待错峰
        status = {p["id"]: p["status"] for p in snap["ports"]}
        self.assertEqual(status["C1"], "STARTING")
        self.assertEqual(status["C2"], "STARTING")
        self.assertEqual(status["C3"], "STARTING")
        self.assertEqual(status["C4"], "OFF")
        self.assertEqual(snap["current_draw"], 90 + 90 + 75 + 105)
        self.assertLessEqual(snap["current_draw"], 400)

    def test_advance_settles_and_powers_due_ports(self):
        self._demo()
        snap = self.svc.advance(3)  # t=2 C2 稳态；t=3 C3 稳态且 C4 上电
        status = {p["id"]: p["status"] for p in snap["ports"]}
        self.assertEqual(status["C1"], "STARTING")
        self.assertEqual(status["C2"], "STEADY")
        self.assertEqual(status["C3"], "STEADY")
        self.assertEqual(status["C4"], "STARTING")
        self.assertEqual(snap["clock"], 3)
        # 在线 90 + C1 峰值 90 + C2 稳态 55 + C3 稳态 40 + C4 峰值 95 = 370
        self.assertEqual(snap["current_draw"], 370)

        snap = self.svc.advance(1)  # t=4：C1 转稳态
        status = {p["id"]: p["status"] for p in snap["ports"]}
        self.assertEqual(status["C1"], "STEADY")
        self.assertEqual(status["C4"], "STARTING")
        self.assertEqual(snap["current_draw"], 90 + 60 + 55 + 40 + 95)

        snap = self.svc.advance(4)  # t=8：C4 转稳态，全部 STEADY
        self.assertTrue(all(
            p["status"] == "STEADY" for p in snap["ports"] if p["role"] == "RECOVER"
        ))
        self.assertEqual(snap["current_draw"], 90 + 60 + 55 + 40 + 30)

    def test_fault_replans_on_actual_occupancy(self):
        self._demo()
        self.svc.advance(1)  # C1/C2 仍在 STARTING
        snap = self.svc.fault("C1")  # C1 故障退出，释放 90W 峰值
        status = {p["id"]: p["status"] for p in snap["ports"]}
        self.assertEqual(status["C1"], "FAILED")
        self.assertEqual(status["C2"], "STARTING")
        # 释放预算后 C3 可在 t=1 立即上电（90 在线 + 75 C2 + 105 C3 = 270 <= 400）
        self.assertEqual(status["C3"], "STARTING")
        # 后续计划不再包含故障端口
        self.assertNotIn("C1", [e["port_id"] for e in snap["plan"]["power_on_schedule"]])
        # 故障端口不允许重复报故障
        with self.assertRaises(ServiceError):
            self.svc.fault("C1")
        with self.assertRaises(ServiceError):
            self.svc.fault("not-exist")

    def test_infeasible_keeps_recover_ports_off(self):
        snap = self.svc.configure(200, [
            {"id": "O1", "role": "ONLINE", "steady_power": 90},
            {"id": "C1", "role": "RECOVER", "peak_power": 80,
             "startup_duration": 2, "steady_power": 70},
            {"id": "C2", "role": "RECOVER", "peak_power": 80,
             "startup_duration": 2, "steady_power": 70},
        ])
        self.assertFalse(snap["plan"]["feasible"])
        self.assertEqual(snap["plan"]["reason"]["code"], "STEADY_OVERFLOW")
        self.assertTrue(all(
            p["status"] == "OFF" for p in snap["ports"] if p["role"] == "RECOVER"
        ))
        self.assertEqual(snap["current_draw"], 90)  # 待恢复端口保持断电

    def test_budget_never_exceeded_under_random_mix(self):
        import random
        rng = random.Random(42)
        for _ in range(200):
            budget = rng.uniform(200, 500)
            online = [("O", rng.uniform(20, 120))]
            rec = []
            for i in range(rng.randint(1, 6)):
                steady = rng.uniform(10, 80)
                peak = steady + rng.uniform(0, 60)
                rec.append((f"R{i}", peak, rng.randint(1, 5), steady))
            scn = make_scenario(budget, online, rec)
            plan = build_greedy_plan(scn)
            if not plan.feasible:
                continue
            sim = scn.snapshot()
            events = sorted({e.power_on_at for e in plan.entries}
                            | {e.finish_at for e in plan.entries})
            for t in events:
                sim.now = t
                for p in list(sim.ports.values()):
                    if p.status == "STARTING" and p.finish_at <= t:
                        p.status = "STEADY"
                for e in plan.entries:
                    p = sim.ports[e.port_id]
                    if p.status == "OFF" and e.power_on_at <= t:
                        p.status, p.powered_on_at, p.finish_at = (
                            "STARTING", e.power_on_at, e.finish_at)
                self.assertLessEqual(sim.current_draw(), budget + 1e-9)


if __name__ == "__main__":
    unittest.main()
