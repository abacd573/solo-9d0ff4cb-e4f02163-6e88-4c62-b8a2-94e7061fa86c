"""演练会话状态管理：录入场景、推进时钟、故障注入、重排计划。"""
from __future__ import annotations

from threading import Lock

from .scheduler import (
    EPS,
    PlanEntry,
    Port,
    Scenario,
    build_greedy_plan,
    round6,
)


class ServiceError(Exception):
    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        super().__init__(message)


class DrillService:
    def __init__(self) -> None:
        self._lock = Lock()
        self.scn: Scenario | None = None
        self.plan_feasible: bool = False
        self.plan_entries: list[PlanEntry] = []
        self.plan_reason: dict | None = None
        self.event_log: list[dict] = []

    # ------------------------------------------------------------------ #
    def reset(self) -> None:
        with self._lock:
            self.scn = None
            self.plan_feasible = False
            self.plan_entries = []
            self.plan_reason = None
            self.event_log = []

    def configure(self, budget: float, ports_in: list[dict]) -> dict:
        with self._lock:
            if budget <= 0:
                raise ServiceError(422, "供电预算必须为正数。")
            if not ports_in:
                raise ServiceError(422, "至少需要录入一个端口。")
            ids = [p["id"] for p in ports_in]
            if len(set(ids)) != len(ids):
                raise ServiceError(422, "端口 id 不允许重复。")

            scn = Scenario(budget=round6(budget))
            online_steady = 0.0
            for item in ports_in:
                pid = str(item["id"])
                role = item["role"]
                steady = round6(float(item["steady_power"]))
                if steady < 0:
                    raise ServiceError(422, f"端口 {pid} 功率不能为负。")
                if role == "ONLINE":
                    scn.ports[pid] = Port(id=pid, role="ONLINE", steady_power=steady,
                                          status="ONLINE")
                    online_steady = round6(online_steady + steady)
                elif role == "RECOVER":
                    peak = round6(float(item["peak_power"]))
                    duration = round6(float(item["startup_duration"]))
                    if peak + EPS < steady:
                        raise ServiceError(
                            422,
                            f"端口 {pid} 的启动峰值 {peak}W 不能小于稳态功率 {steady}W。",
                        )
                    if duration < 0:
                        raise ServiceError(422, f"端口 {pid} 的启动时长不能为负。")
                    scn.ports[pid] = Port(
                        id=pid, role="RECOVER", steady_power=steady,
                        peak_power=peak, startup_duration=duration, status="OFF",
                    )
                else:
                    raise ServiceError(422, f"端口 {pid} 的 role 必须是 ONLINE 或 RECOVER。")

            if online_steady > budget + EPS:
                raise ServiceError(
                    422,
                    f"原有在线端口持续供电合计 {online_steady}W，已超过预算 {budget}W。",
                )
            self.scn = scn
            self.event_log = [{
                "at": scn.now, "event": "CONFIGURED",
                "detail": {"budget": budget, "online_draw": online_steady},
            }]
            self._replan_locked()
            # 立即加开所有 power_on_at=0 的端口
            self._apply_due_power_ons([])
            return self._snapshot_locked()

    # ------------------------------------------------------------------ #
    def advance(self, minutes: float) -> dict:
        with self._lock:
            self._require_scenario()
            if minutes <= 0:
                raise ServiceError(422, "推进时长必须为正数。")
            target = round6(self.scn.now + minutes)
            events = []
            # 当前时刻先结算到点端口，再按计划顺序上电，保证与调度器的
            # “同一时刻先转稳态、再逐个加开”语义一致。
            self._settle_finishes(events)
            self._apply_due_power_ons(events)
            # 逐事件推进：启动结束 / 计划上电，保证每次重排基于实际占用
            while True:
                finish_events = [
                    p.finish_at for p in self.scn.starting_ports()
                    if p.finish_at is not None and p.finish_at <= target + EPS
                ]
                due_plan = [
                    e.power_on_at for e in self.plan_entries
                    if e.power_on_at > self.scn.now + EPS and e.power_on_at <= target + EPS
                    and self.scn.ports[e.port_id].status == "OFF"
                ]
                milestones = finish_events + due_plan
                if not milestones:
                    break
                nxt = round6(min(milestones))
                self.scn.now = nxt
                self._settle_finishes(events)
                self._apply_due_power_ons(events)
            self.scn.now = target
            self._settle_finishes(events)
            # 时钟推进后同样尝试贪心补开（例如故障导致计划失效后的空档）
            self._replan_locked()
            self._apply_due_power_ons(events)
            self.event_log.append({"at": target, "event": "CLOCK_ADVANCE",
                                   "detail": {"events": events}})
            return self._snapshot_locked()

    def fault(self, port_id: str) -> dict:
        with self._lock:
            self._require_scenario()
            # 先把已到点的启动窗口结算为稳态，避免对已完成的端口误报故障
            self._settle_finishes([])
            p = self.scn.ports.get(port_id)
            if p is None:
                raise ServiceError(404, f"端口 {port_id} 不存在。")
            if p.status != "STARTING":
                raise ServiceError(
                    400,
                    f"仅正在启动（STARTING）的端口可报故障，当前 {port_id} 状态为 {p.status}。",
                )
            p.status = "FAILED"
            self.event_log.append({
                "at": self.scn.now, "event": "PORT_FAULT",
                "detail": {"port_id": port_id, "powered_on_at": p.powered_on_at},
            })
            p.powered_on_at = None
            p.finish_at = None
            # 后续计划按实际占用重排；重排后按计划顺序加开
            self._replan_locked()
            self._apply_due_power_ons([])
            return self._snapshot_locked()

    def snapshot(self) -> dict:
        with self._lock:
            self._require_scenario()
            return self._snapshot_locked()

    # ------------------------------------------------------------------ #
    def _require_scenario(self) -> None:
        if self.scn is None:
            raise ServiceError(409, "尚未录入演练场景，请先调用 POST /scenario。")

    def _replan_locked(self) -> None:
        result = build_greedy_plan(self.scn)
        self.plan_feasible = result.feasible
        self.plan_entries = result.entries
        self.plan_reason = None if result.feasible else {
            "stalled_at": result.stalled_at,
            **result.reason,
        }
        if not result.feasible:
            self.event_log.append({
                "at": self.scn.now, "event": "NO_FEASIBLE_PLAN",
                "detail": self.plan_reason,
            })

    def _apply_due_power_ons(self, events: list[dict]) -> None:
        """把计划表中 power_on_at <= now 的 OFF 端口实际上电。

        按 plan_entries 的原顺序执行（同一时刻的先后与调度器生成计划
        的加开次序一致）。启动时长为 0 的端口上电后当刻转为 STEADY，
        因此同一时刻后续端口按已腾出的稳态余量核对，不超预算。
        """
        for e in self.plan_entries:
            p = self.scn.ports[e.port_id]
            if p.status == "OFF" and e.power_on_at <= self.scn.now + EPS:
                p.status = "STARTING"
                p.powered_on_at = e.power_on_at
                p.finish_at = e.finish_at
                events.append({"at": e.power_on_at, "event": "POWER_ON",
                               "port_id": p.id})
                self.event_log.append({
                    "at": e.power_on_at, "event": "POWER_ON",
                    "detail": {"port_id": p.id, "peak_power": p.peak_power,
                               "startup_duration": p.startup_duration},
                })
                # 零时长端口：上电当刻完成启动，立转稳态
                if e.finish_at <= e.power_on_at + EPS:
                    p.status = "STEADY"
                    events.append({"at": e.power_on_at, "event": "STEADY",
                                   "port_id": p.id})
                    self.event_log.append({
                        "at": e.power_on_at, "event": "STEADY",
                        "detail": {"port_id": p.id, "steady_power": p.steady_power},
                    })

    def _settle_finishes(self, events: list[dict]) -> None:
        for p in self.scn.starting_ports():
            if p.finish_at is not None and self.scn.now >= p.finish_at - EPS:
                p.status = "STEADY"
                events.append({"at": self.scn.now, "event": "STEADY",
                               "port_id": p.id})
                self.event_log.append({
                    "at": self.scn.now, "event": "STEADY",
                    "detail": {"port_id": p.id, "steady_power": p.steady_power},
                })

    # ------------------------------------------------------------------ #
    def _snapshot_locked(self) -> dict:
        scn = self.scn
        ports = []
        for p in sorted(scn.ports.values(), key=lambda x: x.id):
            ports.append({
                "id": p.id,
                "role": p.role,
                "status": p.status,
                "steady_power": p.steady_power,
                "peak_power": p.peak_power,
                "startup_duration": p.startup_duration,
                "powered_on_at": p.powered_on_at,
                "finish_at": p.finish_at,
                "current_draw": p.draw_at(scn.now),
            })
        return {
            "clock": round6(scn.now),
            "budget": scn.budget,
            "current_draw": scn.current_draw(),
            "headroom": round6(scn.budget - scn.current_draw()),
            "plan": {
                "feasible": self.plan_feasible,
                "power_on_schedule": [
                    {
                        "port_id": e.port_id,
                        "power_on_at": e.power_on_at,
                        "finish_at": e.finish_at,
                        "peak_power": e.peak_power,
                        "steady_power": e.steady_power,
                    }
                    for e in self.plan_entries
                ],
                "reason": self.plan_reason,
            },
            "ports": ports,
            "events": list(self.event_log),
        }


service = DrillService()
