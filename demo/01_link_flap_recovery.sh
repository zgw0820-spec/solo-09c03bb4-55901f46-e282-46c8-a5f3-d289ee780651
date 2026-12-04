#!/usr/bin/env bash
# 演示 1：上联口掉线后恢复，恢复后的速率不得包含掉线前的流量。
#
# 用法：bash demo/01_link_flap_recovery.sh
# 依赖：docker compose 已启动（docker compose up -d --build），本机有 curl。
set -euo pipefail

API="${API:-http://127.0.0.1:18000}"
CTRL="${CTRL:-http://127.0.0.1:18080}"
SWITCH_HOST="${SWITCH_HOST:-sample-switch}"   # compose 网络内的服务名
IF_INDEX=1

diag() {  # $@ = 额外 query 参数
  curl -s "${API}/diagnose/port?host=${SWITCH_HOST}&if_index=${IF_INDEX}&timeout=6&interval=1&$*"
  echo
}

echo "== 0. 样例交换机当前状态 =="
curl -s "${CTRL}/state"; echo

echo
echo "== 1. 第一次诊断：建立基线（样本不足时会说明原因） =="
diag

echo
echo "== 2. 第二次诊断：链路稳定，应给出 300Mbps 入站速率与采样区间 =="
diag

echo
echo "== 3. 注入故障：端口掉线 =="
curl -s -X POST "${CTRL}/control/link-down"; echo
echo "== 4. 故障恢复：端口重新 up（记录最近状态切换时刻） =="
curl -s -X POST "${CTRL}/control/link-up"; echo

echo
echo "== 5. 恢复后立即诊断：应判定 link_flapped 并另起基线，掉线前流量不参与计算 =="
diag "max_attempts=1"

echo
echo "== 6. 再次诊断：新区间内未再断链，恢复出速率（采样区间全部落在恢复之后） =="
diag
