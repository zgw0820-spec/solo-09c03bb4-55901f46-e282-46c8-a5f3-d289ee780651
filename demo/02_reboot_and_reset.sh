#!/usr/bin/env bash
# 演示 2：设备重启。启动代次 +1、sysUpTime 归零，旧基线作废并另起。
set -euo pipefail

API="${API:-http://127.0.0.1:18000}"
CTRL="${CTRL:-http://127.0.0.1:18080}"
SWITCH_HOST="${SWITCH_HOST:-sample-switch}"
IF_INDEX=1

diag() {
  curl -s "${API}/diagnose/port?host=${SWITCH_HOST}&if_index=${IF_INDEX}&timeout=6&interval=1&$*"
  echo
}

echo "== 1. 先建立稳定基线并算出速率 =="
diag
diag

echo
echo "== 2. 注入设备重启（bootGeneration +1，sysUpTime/计数清零） =="
curl -s -X POST "${CTRL}/control/reboot"; echo

echo
echo "== 3. 重启后诊断：应判定 rebooted，基线替换为新代次采样 =="
diag "max_attempts=1"

echo
echo "== 4. 再诊断一次：同代次、运行时间正常推进，恢复出速率 =="
diag

echo
echo "== 附：计数重置（不重启）场景，应判定 counter_reset =="
curl -s -X POST "${CTRL}/control/reset-counters"; echo
diag "max_attempts=1"
