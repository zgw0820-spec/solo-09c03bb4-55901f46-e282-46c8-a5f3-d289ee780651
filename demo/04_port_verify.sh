#!/usr/bin/env bash
# 演示 4：单端口核验 API  GET /verify/port
#
# 场景：上联口 SNMP 显示 UP、业务却没回包。核验 API 同时取两类证据：
#   - 真实 UDP 探针（本轮随机 nonce，只认匹配回包）→ 业务平面是否可达；
#   - 探测前 SNMP（可复用请求前 2 秒内同端口读数）+ 探测后重新 GET → 管理平面。
#
# 本脚本依次演示三种情形：
#   A. 正常：UDP 有回包、前后 SNMP 均 UP 稳定 → verdict=business_reachable
#   B. SNMP 通道失灵：交换机 SNMP 慢回包 3s（> 客户端单次超时 1s），
#      SNMP 无应答，但 UDP 探针照发且有回包 → business_reachable + snmp_check.channel=no_response
#   C. 业务面失灵：单独停掉 UDP 业务回包（SNMP/链路完全正常），
#      UDP 等足无回包且前后 SNMP 双读 UP 稳定 → verdict=check_business_forwarding
#
# 用法：bash demo/04_port_verify.sh
# 依赖：docker compose 已启动（docker compose up -d --build），本机有 curl/jq（可选）。
# 本地非 Docker 自测时可覆盖：
#   API=http://127.0.0.1:18000 CTRL=http://127.0.0.1:18080 SWITCH_HOST=127.0.0.1 \
#     bash demo/04_port_verify.sh
set -euo pipefail

API="${API:-http://127.0.0.1:18000}"
CTRL="${CTRL:-http://127.0.0.1:18080}"
SWITCH_HOST="${SWITCH_HOST:-sample-switch}"   # compose 网络内的服务名
IF_INDEX=1

# verify <额外 query 参数>：调用核验 API 并尽量美化输出（有 jq 时）
verify() {
  local url="${API}/verify/port?host=${SWITCH_HOST}&if_index=${IF_INDEX}&$*"
  echo "---- GET ${url}"
  local body
  body="$(curl -s "${url}")"
  if command -v jq >/dev/null 2>&1; then
    echo "${body}" | jq '{status, verdict, reason_code, business_reachable,
      snmp_answered, snmp_stable_up, recommendation,
      business_probe: {replied: .business_probe.replied, rtt_ms: .business_probe.rtt_ms,
        wait_requested_seconds: .business_probe.wait_requested_seconds,
        wait_used_seconds: .business_probe.wait_used_seconds, wait_full: .business_probe.wait_full,
        nonce: .business_probe.nonce, stray_replies: .business_probe.stray_replies,
        reply: .business_probe.reply, error: .business_probe.send_error},
      snmp_check: {channel: .snmp_check.channel,
        pre: {ok: .snmp_check.pre.ok, source: .snmp_check.pre.source, age_seconds: .snmp_check.pre.age_seconds,
          oper_status: .snmp_check.pre.oper_status, boot_generation: .snmp_check.pre.boot_generation,
          last_state_change: .snmp_check.pre.last_state_change, error: .snmp_check.pre.error},
        post: {ok: .snmp_check.post.ok, source: .snmp_check.post.source,
          oper_status: .snmp_check.post.oper_status, boot_generation: .snmp_check.post.boot_generation,
          last_state_change: .snmp_check.post.last_state_change, error: .snmp_check.post.error},
        assessment: .snmp_check.assessment},
      timing: .timing, evidence_gaps: .evidence_gaps, errors: .errors}'
  else
    echo "${body}"; echo
  fi
}

ctrl() {  # $1 = 路径，其余作为 curl 参数
  echo "---- CTRL $*"
  curl -s "$@"; echo
}

echo "== 0. 复位全部故障注入：SNMP 延迟清零、业务回包恢复、链路确保 up =="
ctrl "${CTRL}/control/delay/reset" -X POST
ctrl "${CTRL}/control/business-unmute" -X POST
ctrl "${CTRL}/control/link-up" -X POST
curl -s "${CTRL}/state"; echo

echo
echo "== 场景 A（正常）：UDP 探针本轮收到匹配回包，前后 SNMP 均 UP 且稳定 =="
verify "timeout=6&udp_wait=1.5&reuse_recent=false"

echo
echo "== 场景 A2（复用）：2 秒内同端口已有 SNMP 读数，探测前读数应复用 =="
verify "timeout=6&udp_wait=1.0"

echo
echo "== 场景 B（两路失灵之一：SNMP 通道）：慢回包 3s > 单次 SNMP 超时 1s =="
ctrl "${CTRL}/control/delay" -X POST -H 'Content-Type: application/json' -d '{"seconds": 3}'
verify "timeout=8&udp_wait=1.5&reuse_recent=false"
echo ">> 预期：verdict=business_reachable（UDP 照发且有回包）；"
echo ">>       snmp_check.channel=no_response，pre/post 错误中含 timeout（SNMP 未应答另报）。"

echo
echo "== 恢复 SNMP；场景 C（两路失灵之二：业务转发）：单独停掉 UDP 业务回包 =="
ctrl "${CTRL}/control/delay/reset" -X POST
ctrl "${CTRL}/control/business-mute" -X POST
# 样例交换机的 SNMP 代理在单线程事件循环里模拟 3s 慢回包，上一场景两个超时
# GET 的服务端回调可能还在排空；等待其结束，保证场景 C 的两次 SNMP GET 都及时应答。
echo "（等待交换机 SNMP 慢回包回调排空 6s）"
sleep 6
verify "timeout=6&udp_wait=1.5&reuse_recent=false"
echo ">> 预期：verdict=check_business_forwarding；business_probe.replied=false、wait_full=true；"
echo ">>       snmp_check.assessment.stable_up=true（前后双读 UP、代次/切换时刻不变）。"

echo
echo "== 5. 恢复业务回包，查看交换机探针计数（received 应持续增长、mute 期间 replied 不增） =="
ctrl "${CTRL}/control/business-unmute" -X POST
curl -s "${CTRL}/state"; echo
verify "timeout=6&udp_wait=1.0&reuse_recent=false"

echo
echo "== 演示结束：三种情形的结论分别为 business_reachable / business_reachable(+SNMP 另报) / check_business_forwarding =="
