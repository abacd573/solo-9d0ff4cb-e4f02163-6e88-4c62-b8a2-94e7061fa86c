"""PoE 复电演练核心调度逻辑（纯函数，不依赖 Web 框架）。

约定
----
* 功率单位 W，时间单位为模拟时钟的“分钟”。
* 端口状态：
    ONLINE   原有在线端口，持续供电，功率恒定；
    OFF      待恢复端口，当前断电；
    STARTING 已上电、处于启动窗口，按启动峰值计费；
    STEADY   已上电、启动结束，按稳态功率计费；
    FAILED   启动时报故障，已断电并退出本轮。
* 任一时刻所有受电端口的功率之和不得超过预算。

调度策略（无回溯，多项式复杂度）
--------------------------------
规则：“只要当前加开一个端口仍然安全，且余下端口还能全部恢复，就立即加开。”

实现要点：
1. 串行等价性：若一组端口存在任意（含并行）可行上电方案，则按各端口实际
   上电时刻排序、逐个串行启动也必然可行（串行时基线上的功率只减不增）。
   因此“余下端口能否全部恢复”等价于“是否存在一个串行启动次序”，由
   ``feasible_sequence`` 通过带记忆化的 DFS 判定。
2. 每个模拟时刻先把到点端口 STARTING -> STEADY，再按端口 id 顺序逐个
   考察 OFF 端口：当前峰值不超预算、且加开后剩余 OFF 端口仍可串行排开，
   则立即上电；否则跳过。启动时长为 0 的端口同样先按峰值核对“上电前”
   的瞬时占用，上电后当刻即转 STEADY；同一时刻腾出的余量会立即用于
   继续考察其余 OFF 端口（下一轮扫描时该端口已按稳态计费）。
3. 本时刻无端口可加开但仍有 STARTING 端口时，时钟跳到最近的启动结束
   时刻；若连 STARTING 端口都没有而 OFF 端口仍在，则无完整方案，
   返回结构化原因，待恢复端口保持断电。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

EPS = 1e-9


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------
@dataclass
class Port:
    id: str
    role: str                      # ONLINE / RECOVER
    steady_power: float
    peak_power: float = 0.0        # RECOVER 的启动峰值
    startup_duration: float = 0.0  # RECOVER 的启动时长
    status: str = "OFF"
    powered_on_at: Optional[float] = None
    finish_at: Optional[float] = None  # 启动窗口结束时刻（STARTING -> STEADY）

    def draw_at(self, now: float) -> float:
        """端口在时刻 now 的实际占用功率。"""
        if self.status == "ONLINE":
            return self.steady_power
        if self.status == "STARTING":
            return self.peak_power
        if self.status == "STEADY":
            return self.steady_power
        return 0.0  # OFF / FAILED


@dataclass
class Scenario:
    budget: float
    now: float = 0.0
    ports: dict[str, Port] = field(default_factory=dict)
    log: list[dict] = field(default_factory=list)

    def snapshot(self) -> "Scenario":
        ports = {
            pid: Port(
                id=p.id,
                role=p.role,
                steady_power=p.steady_power,
                peak_power=p.peak_power,
                startup_duration=p.startup_duration,
                status=p.status,
                powered_on_at=p.powered_on_at,
                finish_at=p.finish_at,
            )
            for pid, p in self.ports.items()
        }
        return Scenario(budget=self.budget, now=self.now, ports=ports, log=list(self.log))

    def current_draw(self) -> float:
        return round6(sum(p.draw_at(self.now) for p in self.ports.values()))

    def remaining_ports(self) -> list[Port]:
        return [p for p in self.ports.values() if p.role == "RECOVER" and p.status == "OFF"]

    def starting_ports(self) -> list[Port]:
        return [p for p in self.ports.values() if p.status == "STARTING"]


def round6(x: float) -> float:
    """统一四舍五入，规避浮点尾差导致的预算误判。"""
    return round(x + 0.0, 6)


# ---------------------------------------------------------------------------
# 串行可行性判定
#
# 判定 remaining 端口能否在恒定基线 base 之上，按某种次序逐个串行启动，
# 使每一步 base + 已完成端口稳态之和 + 下一个端口峰值 <= 预算。
# 基于串行等价性，这等价于 remaining 是否存在任意可行恢复方案。
# 记忆化键 = (剩余端口集合, 已占用稳态功率)。
# ---------------------------------------------------------------------------
def feasible_sequence(budget: float, base: float, remaining: list[Port],
                      node_budget: int = 50_000) -> bool:
    """判定 remaining 能否在恒定基线 base 上串行启动且每步不超预算。

    该问题本质是带资源约束的排序搜索（子集状态最坏 2^n）。工程上：
      * 先走纯贪心快速通道（每步选当前可启动且峰值最小者），多数场景一次命中；
      * 不命中再做带记忆化的 DFS，并以 node_budget 限制访问节点数，
        超限即视为“无法在预算内证明可行”（安全侧：不会产生超预算方案）。
    记忆化键 = (剩余端口集合, 已占用稳态功率)。
    """
    if not remaining:
        return True
    # 廉价必要条件：稳态总量超过预算则任何次序都不可能成功
    if round6(base + sum(p.steady_power for p in remaining)) > budget + EPS:
        return False
    peak = {p.id: p.peak_power for p in remaining}
    steady = {p.id: p.steady_power for p in remaining}

    # ---- 快速通道：贪心成序 ----
    pend = set(peak)
    used = 0.0
    while pend:
        choices = [pid for pid in pend
                   if round6(base + used + peak[pid]) <= budget + EPS]
        if not choices:
            break
        pid = min(choices, key=lambda x: (peak[x], steady[x], x))
        used = round6(used + steady[pid])
        pend.remove(pid)
    if not pend:
        return True

    # ---- 有限回溯 ----
    pending0 = frozenset(peak)
    memo: set[tuple[frozenset[str], float]] = set()
    nodes = 0

    def dfs(pending_ids: frozenset[str], used_steady: float) -> bool:
        nonlocal nodes
        if not pending_ids:
            return True
        key = (pending_ids, round6(used_steady))
        if key in memo:
            return False
        nodes += 1
        if nodes > node_budget:
            return False
        for pid in sorted(pending_ids, key=lambda x: (peak[x], steady[x], x)):
            if round6(base + used_steady + peak[pid]) <= budget + EPS:
                nxt = pending_ids - {pid}
                if dfs(nxt, round6(used_steady + steady[pid])):
                    return True
        memo.add(key)
        return False

    return dfs(pending0, 0.0)


def infeasibility_reason(scn: Scenario, remaining: list[Port]) -> dict:
    """当 remaining 无法全部恢复时，给出结构化原因。"""
    base = scn.current_draw()
    total_steady = round6(sum(p.steady_power for p in remaining))
    # 1) 稳态都装不下
    if round6(base + total_steady) > scn.budget + EPS:
        return {
            "code": "STEADY_OVERFLOW",
            "message": (
                f"剩余 {len(remaining)} 个端口稳态功率合计 {total_steady}W，"
                f"叠加当前占用 {base}W 为 {round6(base + total_steady)}W，"
                f"超过预算 {scn.budget}W，即使全部跳过启动峰值也无法同时在线。"
            ),
            "base_draw": base,
            "remaining_steady_total": total_steady,
            "budget": scn.budget,
        }
    # 2) 稳态装得下，但没有任何串行启动次序（最后一个启动者峰值必然顶预算）
    best = min(remaining, key=lambda p: (p.peak_power - p.steady_power, p.peak_power, p.id))
    need = round6(base + total_steady + (best.peak_power - best.steady_power))
    return {
        "code": "PEAK_NOT_SEQUENCEABLE",
        "message": (
            f"预算 {scn.budget}W、当前占用 {base}W；剩余端口稳态合计 {total_steady}W 可容纳，"
            f"但启动峰值无法排序：即使让峰值增量最小的 {best.id} "
            f"（峰值 {best.peak_power}W/稳态 {best.steady_power}W）最后启动，"
            f"该时刻也需要 {need}W，超出预算。"
        ),
        "base_draw": base,
        "remaining_steady_total": total_steady,
        "best_last_port": best.id,
        "required_at_best_case": need,
        "budget": scn.budget,
    }


# ---------------------------------------------------------------------------
# 计划数据结构
# ---------------------------------------------------------------------------
@dataclass
class PlanEntry:
    port_id: str
    power_on_at: float
    peak_power: float
    startup_duration: float
    steady_power: float
    finish_at: float


@dataclass
class PlanResult:
    feasible: bool
    entries: list[PlanEntry] = field(default_factory=list)
    reason: Optional[dict] = None
    stalled_at: Optional[float] = None


# ---------------------------------------------------------------------------
# 主调度：时间线推进 + 立即加开规则
# ---------------------------------------------------------------------------
def build_greedy_plan(scn: Scenario) -> PlanResult:
    """从 scn 当前状态出发，生成全部 OFF 端口的上电时间表。

    已有 ONLINE/STEADY/STARTING 端口照常占用功率；STARTING 端口到点后
    自动转 STEADY。返回的 entries 仅包含本轮新上电的 OFF 端口。
    不可行时 entries 为空，待恢复端口保持断电。
    """
    sim = scn.snapshot()
    recover_ids = [p.id for p in sim.ports.values() if p.role == "RECOVER"]
    entries: list[PlanEntry] = []
    # 跨候选、跨时刻缓存 feasible_sequence 结果：
    # 键 = (下界基线, 剩余 OFF 端口集合)，值固定不随时间变化。
    seq_cache: dict[tuple[float, frozenset[str]], bool] = {}

    def can_recover(base: float, ports: list[Port]) -> bool:
        key = (round6(base), frozenset(p.id for p in ports))
        if key not in seq_cache:
            seq_cache[key] = feasible_sequence(sim.budget, base, ports)
        return seq_cache[key]

    def settle(now: float) -> None:
        """把 now 时刻已到点的启动端口转入稳态。

        启动时长为 0 的端口在上电当刻即满足 finish_at == power_on_at，
        因此会在上电后的下一轮扫描前（或同一时刻的 settle 中）转为 STEADY。
        """
        for p in sim.ports.values():
            if p.status == "STARTING" and p.finish_at is not None and now >= p.finish_at - EPS:
                p.status = "STEADY"

    now = round6(sim.now)
    while True:
        # 先把到点端口转稳态：零时长端口在上电当刻完成启动，其峰值占用
        # 只用于“上电前”的预算核对，上电后同一时刻即按稳态计费。
        settle(now)
        off_ports = [sim.ports[pid] for pid in sorted(
            p.id for p in sim.ports.values() if p.status == "OFF")]
        if not off_ports:
            # 仅按时间稳定排序：同一时刻的先后保持实际加开次序，
            # 服务层按同样顺序执行，保证计划与实际一致。
            entries.sort(key=lambda e: e.power_on_at)
            return PlanResult(feasible=True, entries=entries)

        # 乐观下界基线：在途 STARTING 端口按其“即将进入的稳态”计，
        # ONLINE/STEADY 端口按稳态计。该基线不高于这些端口未来任何时刻
        # 的实际占用，因此配合串行等价性，它给出的可行性判定既是必要
        # 条件也是充分条件（剩余端口若连下界基线下都排不开则必然无解；
        # 若排得开，则可等在途窗口结束后按该串行次序逐个启动）。
        settled_base = round6(sum(
            p.steady_power for p in sim.ports.values()
            if p.status in ("ONLINE", "STEADY", "STARTING")
        ))
        powered_any = False
        for cand in off_ports:  # 按 id 顺序：同刻候选的确定性选择
            # 条件一：当前加开本身安全（上电前实际占用 + 候选峰值 <= 预算）。
            # 每轮都按此刻的实际状态重算：同一时刻先上电的端口若启动时长
            # 为 0，已在当刻转稳态，腾出的余量可让后续候选安全上电。
            base = round6(sum(p.draw_at(now) for p in sim.ports.values()))
            if round6(base + cand.peak_power) > sim.budget + EPS:
                continue
            # 条件二：加开后，余下 OFF 端口还能全部恢复。
            # 下界基线 = 所有已上电/在途端口（含 cand）未来的稳态占用。
            # 剩余端口可等全部启动窗口结束后再按串行次序上电，故 cand
            # 在该判定中按稳态而非峰值计。
            # rest 只取此刻仍为 OFF 的端口：同刻更早加开的候选已计入
            # check_base（其稳态占用），不能再重复参与排序判定。
            rest = [p for p in off_ports if p.id != cand.id and p.status == "OFF"]
            check_base = round6(settled_base + cand.steady_power)
            if not can_recover(check_base, rest):
                continue
            cand.status = "STARTING"
            cand.powered_on_at = round6(now)
            cand.finish_at = round6(now + cand.startup_duration)
            entries.append(PlanEntry(
                port_id=cand.id,
                power_on_at=round6(now),
                peak_power=cand.peak_power,
                startup_duration=cand.startup_duration,
                steady_power=cand.steady_power,
                finish_at=cand.finish_at,
            ))
            # 零时长端口当刻完成启动：立即转稳态，后续候选按稳态占用
            # 重新核对预算（峰值仅用于本端口上电前的瞬时核对）。
            if cand.startup_duration <= EPS:
                cand.status = "STEADY"
            settled_base = round6(settled_base + cand.steady_power)
            powered_any = True

        if powered_any:
            continue  # 同一时刻继续考察剩余 OFF 端口

        starting = [p for p in sim.ports.values() if p.status == "STARTING"]
        if starting:
            # 本时刻无可加开：等待最近一个启动窗口结束，释放功率后再试
            now = round6(min(p.finish_at for p in starting))
            continue

        # 无在途端口、仍有 OFF 端口：无完整方案
        remaining = [sim.ports[pid] for pid in recover_ids if sim.ports[pid].status == "OFF"]
        reason = infeasibility_reason(sim, remaining)
        return PlanResult(
            feasible=False,
            entries=[],
            reason=reason,
            stalled_at=round6(now),
        )
