#!/usr/bin/env bash
# 演示 3：慢回包。样例交换机把 SNMP 回包延迟到客户端超时阈值之上，
# 诊断 API 在总时限内补采；迟到/超时的回包不能让基线倒退。
set -euo pipefail

API="${API:-http://127.0.0.1:18000}"
CTRL="${CTRL:-http://127.0.0.1:18080}"
SWITCH_HOST="${SWITCH_HOST:-sample-switch}"
IF_INDEX=1

diag() {
  curl -s "${API}/diagnose/port?host=${SWITCH_HOST}&if_index=${IF_INDEX}&$*"
  echo
}

echo "== 1. 正常情况下先建立基线 =="
diag "timeout=6&interval=1"

echo
echo "== 2. 让交换机回包延迟 3 秒（诊断侧单次 SNMP 超时 1 秒、不重试） =="
curl -s -X POST "${CTRL}/control/delay" -H 'Content-Type: application/json' -d '{"seconds": 3}'; echo

echo
echo "== 3. 总时限 2.5 秒内全部超时：应说明 snmp_unreachable，且基线保持不变 =="
diag "timeout=2.5&interval=0.2"
echo "-- 当前基线（应仍是延迟前的样本）："
curl -s "${API}/baselines"; echo

echo
echo "== 4. 取消延迟，补采恢复：新采样只会向前推进基线 =="
curl -s -X POST "${CTRL}/control/delay/reset"; echo
diag "timeout=6&interval=1"

echo
echo "== 5. 再次确认基线锚点单调、速率恢复 =="
curl -s "${API}/baselines"; echo
diag "timeout=6&interval=1"
