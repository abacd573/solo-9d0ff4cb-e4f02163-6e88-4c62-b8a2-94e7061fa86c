"""HTTP API 层自测：路由、校验、端到端复电/时钟/故障流程。

运行（本机已把 fastapi 等依赖装在 /tmp/pylibs）：
    PYTHONPATH=/tmp/pylibs python3 -m unittest tests.test_api -v
Docker 镜像内可改为：python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from starlette.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.service import service  # noqa: E402

client = TestClient(app)

DEMO_SCENARIO = {
    "budget": 400,
    "ports": [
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
    ],
}


class TestApi(unittest.TestCase):
    def setUp(self):
        service.reset()

    def test_health(self):
        r = client.get("/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "ok")

    def test_state_before_configure_returns_409(self):
        r = client.get("/state")
        self.assertEqual(r.status_code, 409)

    def test_validation_peak_below_steady(self):
        r = client.post("/scenario", json={
            "budget": 300,
            "ports": [
                {"id": "C1", "role": "RECOVER", "steady_power": 80,
                 "peak_power": 70, "startup_duration": 2},
            ],
        })
        self.assertEqual(r.status_code, 422)
        self.assertIn("峰值", r.json()["error"])

    def test_online_overflow_rejected(self):
        r = client.post("/scenario", json={
            "budget": 100,
            "ports": [{"id": "O1", "role": "ONLINE", "steady_power": 120}],
        })
        self.assertEqual(r.status_code, 422)

    def test_duplicate_port_id_rejected(self):
        r = client.post("/scenario", json={
            "budget": 300,
            "ports": [
                {"id": "X", "role": "ONLINE", "steady_power": 10},
                {"id": "X", "role": "RECOVER", "steady_power": 10,
                 "peak_power": 12, "startup_duration": 1},
            ],
        })
        self.assertEqual(r.status_code, 422)

    def test_end_to_end_power_recovery(self):
        r = client.post("/scenario", json=DEMO_SCENARIO)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["plan"]["feasible"])
        status = {p["id"]: p["status"] for p in body["ports"]}
        self.assertEqual(status["C1"], "STARTING")
        self.assertEqual(status["C4"], "OFF")
        self.assertLessEqual(body["current_draw"], 400)

        r = client.post("/clock/advance", json={"minutes": 3})
        body = r.json()
        self.assertEqual(body["clock"], 3)
        status = {p["id"]: p["status"] for p in body["ports"]}
        self.assertEqual(status["C3"], "STEADY")
        self.assertEqual(status["C4"], "STARTING")

    def test_fault_then_replan(self):
        client.post("/scenario", json=DEMO_SCENARIO)
        client.post("/clock/advance", json={"minutes": 1})
        r = client.post("/ports/C1/fault")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(next(p for p in body["ports"] if p["id"] == "C1")["status"],
                         "FAILED")
        # 已上电的其他端口照常运行
        self.assertEqual(next(p for p in body["ports"] if p["id"] == "C2")["status"],
                         "STARTING")
        # 重复故障 / 对不存在端口报故障均报错
        self.assertEqual(client.post("/ports/C1/fault").status_code, 400)
        self.assertEqual(client.post("/ports/nope/fault").status_code, 404)

    def test_infeasible_keeps_ports_off(self):
        r = client.post("/scenario", json={
            "budget": 200,
            "ports": [
                {"id": "O1", "role": "ONLINE", "steady_power": 90},
                {"id": "C1", "role": "RECOVER", "peak_power": 80,
                 "startup_duration": 2, "steady_power": 70},
                {"id": "C2", "role": "RECOVER", "peak_power": 80,
                 "startup_duration": 2, "steady_power": 70},
            ],
        })
        body = r.json()
        self.assertFalse(body["plan"]["feasible"])
        self.assertEqual(body["plan"]["reason"]["code"], "STEADY_OVERFLOW")
        self.assertTrue(all(
            p["status"] == "OFF"
            for p in body["ports"] if p["role"] == "RECOVER"
        ))

    def test_advance_validation(self):
        client.post("/scenario", json=DEMO_SCENARIO)
        self.assertEqual(
            client.post("/clock/advance", json={"minutes": 0}).status_code, 422)

    def test_zero_duration_same_instant_power_on(self):
        # 复现场景：A 启动时长 0，B 同刻上电；修复前接口返回 160W/预算 100W。
        r = client.post("/scenario", json={
            "budget": 100,
            "ports": [
                {"id": "A", "role": "RECOVER", "peak_power": 80,
                 "startup_duration": 0, "steady_power": 20},
                {"id": "B", "role": "RECOVER", "peak_power": 80,
                 "startup_duration": 1, "steady_power": 80},
            ],
        })
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertLessEqual(body["current_draw"], 100)
        self.assertEqual(body["current_draw"], 100)
        status = {p["id"]: p["status"] for p in body["ports"]}
        # 已完成启动的零时长端口返回时显示稳态
        self.assertEqual(status["A"], "STEADY")
        self.assertEqual(status["B"], "STARTING")
        # 事件日志按实际先后：A 上电 -> A 转稳态 -> B 上电
        seq = [(e["event"], e["detail"].get("port_id")) for e in body["events"]
               if e["event"] in ("POWER_ON", "STEADY")]
        self.assertEqual(seq, [("POWER_ON", "A"), ("STEADY", "A"),
                               ("POWER_ON", "B")])
        # 计划同刻次序与实际执行一致
        plan0 = [e["port_id"] for e in body["plan"]["power_on_schedule"]
                 if e["power_on_at"] == 0]
        self.assertEqual(plan0, ["A", "B"])

    def test_zero_duration_infeasible_keeps_ports_off(self):
        # 上电前按峰值核对：A 峰值 80 占用下，B 峰值 70 合计 150 > 100，
        # 且稳态合计 130 > 100，无完整方案 -> 全部保持断电。
        r = client.post("/scenario", json={
            "budget": 100,
            "ports": [
                {"id": "A", "role": "RECOVER", "peak_power": 80,
                 "startup_duration": 0, "steady_power": 60},
                {"id": "B", "role": "RECOVER", "peak_power": 70,
                 "startup_duration": 0, "steady_power": 70},
            ],
        })
        body = r.json()
        self.assertFalse(body["plan"]["feasible"])
        self.assertTrue(all(
            p["status"] == "OFF"
            for p in body["ports"] if p["role"] == "RECOVER"
        ))
        self.assertEqual(body["current_draw"], 0)


if __name__ == "__main__":
    unittest.main()
