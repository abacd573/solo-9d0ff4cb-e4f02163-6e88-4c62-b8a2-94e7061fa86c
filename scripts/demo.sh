#!/usr/bin/env bash
# PoE 复电演练 API 演示脚本（仅依赖 curl + jq）。
# 用法：BASE=http://127.0.0.1:8000 scripts/demo.sh
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
say() { printf '\n\033[1;36m== %s ==\033[0m\n' "$1"; }

say "0. 健康检查"
curl -fsS "$BASE/health" | jq .

say "1. 录入演练场景：预算 400W；在线端口 O1/O2 共 90W；4 个待恢复端口"
curl -fsS -X POST "$BASE/scenario" -H 'Content-Type: application/json' -d '{
  "budget": 400,
  "ports": [
    {"id": "O1", "role": "ONLINE",  "steady_power": 60},
    {"id": "O2", "role": "ONLINE",  "steady_power": 30},
    {"id": "C1", "role": "RECOVER", "peak_power": 90,  "startup_duration": 4, "steady_power": 60},
    {"id": "C2", "role": "RECOVER", "peak_power": 75,  "startup_duration": 2, "steady_power": 55},
    {"id": "C3", "role": "RECOVER", "peak_power": 105, "startup_duration": 3, "steady_power": 40},
    {"id": "C4", "role": "RECOVER", "peak_power": 95,  "startup_duration": 5, "steady_power": 30}
  ]
}' | jq '{clock, budget, current_draw, plan, ports: [.ports[] | {id, role, status, current_draw}]}'

say "2. 推进时钟 3 分钟（C2/C3 陆续转稳态，C4 到点上电）"
curl -fsS -X POST "$BASE/clock/advance" -H 'Content-Type: application/json' \
  -d '{"minutes": 3}' | jq '{clock, current_draw, headroom, ports: [.ports[] | {id, status, current_draw}]}'

say "3. 让正在启动的 C4 报故障：断电退出，后续按实际占用重排"
curl -fsS -X POST "$BASE/ports/C4/fault" | jq '{clock, current_draw, plan, ports: [.ports[] | {id, status, current_draw}]}'

say "4. 继续推进到 t=8，查看最终端口状态"
curl -fsS -X POST "$BASE/clock/advance" -H 'Content-Type: application/json' \
  -d '{"minutes": 5}' | jq '{clock, current_draw, headroom, ports: [.ports[] | {id, role, status, powered_on_at, current_draw}]}'

say "5. 同刻上电修复验证：预算 100W，A 启动时长 0（峰值 80/稳态 20），B 峰值 80/稳态 80"
curl -fsS -X POST "$BASE/scenario" -H 'Content-Type: application/json' -d '{
  "budget": 100,
  "ports": [
    {"id": "A", "role": "RECOVER", "peak_power": 80, "startup_duration": 0, "steady_power": 20},
    {"id": "B", "role": "RECOVER", "peak_power": 80, "startup_duration": 1, "steady_power": 80}
  ]
}' | jq '{
  clock, budget, current_draw, headroom,
  plan: [.plan.power_on_schedule[] | {port_id, power_on_at, finish_at}],
  ports: [.ports[] | {id, status, current_draw}],
  events: [.events[] | select(.event != "CONFIGURED") | {at, event, port_id: .detail.port_id}]
}'

say "6. 无完整方案场景：预算 200W，稳态合计即超限，待恢复端口必须保持断电"
curl -fsS -X POST "$BASE/scenario" -H 'Content-Type: application/json' -d '{
  "budget": 200,
  "ports": [
    {"id": "O1", "role": "ONLINE",  "steady_power": 90},
    {"id": "C1", "role": "RECOVER", "peak_power": 80, "startup_duration": 2, "steady_power": 70},
    {"id": "C2", "role": "RECOVER", "peak_power": 80, "startup_duration": 2, "steady_power": 70}
  ]
}' | jq '{current_draw, plan, ports: [.ports[] | {id, role, status}]}'

say "演示结束"
