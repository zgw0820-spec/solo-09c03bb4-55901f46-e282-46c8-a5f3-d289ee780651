# 单端口 SNMP 诊断 + 业务探针核验 API

交换机上联口掉线又恢复后，值班员需要看**恢复之后**的负载，不能把掉线前的流量算进来。
本服务用 FastAPI + PySNMP 对单个端口做 SNMPv2c GET 诊断，只在两次采样严格可比时，
才以**设备运行时间差**计算入站速率与带宽占用；一旦发现掉线、重启、计数重置就另起基线，
且迟到的回包不会让基线倒退。

针对「**上联口 SNMP 显示 UP，业务却没回包**」的值班场景，另提供 `GET /verify/port`
单端口核验：向样例交换机发送**真实 UDP 探针**（本轮随机 nonce，只认匹配回包）判断
业务转发是否可达，同时在探测前后各做一次 SNMP 读数判断管理通道与端口状态；
只有「UDP 等足无回包 + 前后两次 SNMP 都读到 UP + 两次读数间无重启/状态切换」时，
才建议**先查业务转发**；SNMP 无应答一律另报，不与业务结论混淆。

## 1. 架构

```
docker compose
├── sample-switch   样例交换机（同包提供）
│     ├─ SNMPv2c 代理   UDP/161   （PySNMP 自建 MIB 控制器，响应 GET）
│     ├─ 业务 UDP 探针  UDP/9999  （JSON + 随机 nonce 真实回包；可单独静音）
│     └─ 故障注入控制面  TCP/8080  （掉线/恢复、重启、计数重置、慢回包、业务回包开关）
└── diag-api        诊断 + 核验 API  TCP/8000 （FastAPI + PySNMP 高层异步 API）
      ├─ GET /diagnose/port  速率诊断（补采/比对/基线）
      └─ GET /verify/port    UDP 探针 + 前后 SNMP 双读分诊
```

目录：

| 路径 | 内容 |
| --- | --- |
| `app/` | 诊断服务：`snmp_client.py`（SNMP GET 客户端）、`monitor.py`（比对/基线/速率）、`verify.py`（UDP 探针、近期读数缓存、核验分诊编排）、`main.py`（HTTP API）、`oids.py`（OID 定义） |
| `switch/` | 样例交换机：`snmp_agent.py`（SNMP 代理）、`probe_service.py`（UDP 探针应答线程）、`switch_state.py`（线程安全状态机）、`main.py`（控制面入口） |
| `tests/` | 48 项测试：纯逻辑单测 + 真实 SNMP/UDP 报文的端到端集成测试 + 编排时序测试（含 `test_verify_logic.py`、`test_verify_integration.py`） |
| `demo/` | 四个演示脚本：掉线恢复、重启/计数重置、慢回包、**单端口核验三场景（正常 + SNMP 失灵 + 业务失灵）** |

## 2. 采集的 OID（速率诊断一个 GET 请求取回全部 7 项）

| 字段 | OID | 类型 | 用途 |
| --- | --- | --- | --- |
| 入站 64 位字节计数 | `ifHCInOctets.<ifIndex>` (1.3.6.1.2.1.31.1.1.1.6) | Counter64 | 速率分子，处理回绕 |
| 链路运行状态 | `ifOperStatus.<ifIndex>` (1.3.6.1.2.1.2.2.1.8) | Integer | 必须为 up(1) |
| 协商带宽 | `ifHighSpeed.<ifIndex>` (1.3.6.1.2.1.31.1.1.1.15) | Gauge32 | 两次必须相同且 >0，单位 Mbps |
| 计数重置时刻 | `ifCounterDiscontinuityTime.<ifIndex>` (…31.1.1.1.19) | TimeTicks | 检测计数器不连续 |
| 最近状态切换 | `1.3.6.1.4.1.99999.1.1.<ifIndex>` | TimeTicks | 检测采样区间内断链 |
| 设备启动代次 | `1.3.6.1.4.1.99999.2.1.0` | Integer32 | 检测重启 |
| 设备运行时间 | `sysUpTime.0` (1.3.6.1.2.1.1.3) | TimeTicks | 速率分母（设备时钟，不受 NTP/墙钟影响） |

> 企业号 `99999` 为演示占位。真实设备若自带状态切换/启动代次 OID（各厂商不同），
> 替换 `app/oids.py` 与 `switch/oids.py` 中的定义即可；其余均为标准 RFC 1213/2233/3418 OID。

## 3. 什么时候才计算速率

`monitor.compare_samples` 对基线采样 `A` 与最新采样 `B` 依次检查，任一不满足即不可比：

1. 两次 `ifOperStatus` 都为 up；
2. 两次 `ifHighSpeed` 相同且大于 0（未重新协商）；
3. 启动代次相同（未重启）；
4. `sysUpTime` 不倒退；相等表示两次采样落在同一 1/100 秒刻度，保留基线继续补采；
5. `ifCounterDiscontinuityTime` 未变化，且重置点不落在 `(A.sysUpTime, B.sysUpTime]` 区间内；
6. 最近状态切换时刻未变化，且切换点不落在该区间内（区间内断过链即拒绝）。

全部通过才计算：

```
elapsed   = (B.sysUpTime - A.sysUpTime) / 100        # 设备运行时间差（秒）
byteDelta = (B.ifHCInOctets - A.ifHCInOctets) mod 2^64
inRateBps = byteDelta * 8 / elapsed
util%     = inRateBps / (ifHighSpeed * 1e6) * 100
```

响应中同时返回 `interval`（两次采样的墙钟时刻、设备运行时间、启动代次），可核对区间。

## 4. 基线规则

- 每个 `(host, port, ifIndex)` 维护一条内存基线，带单调递增 `anchor`；
- 发现不可比（断链/重启/重置/带宽变化）→ 以最新采样**另起基线**，掉线前的字节不再参与后续速率；
- 同一设备时间刻度 → **不替换**基线，等下一次补采；
- 迟到回包（`wall_clock` 早于现存基线）→ 直接丢弃，`anchor` 不变，基线绝不倒退；
- 可 `POST /baselines/reset` 手动清除。

## 5. 速率诊断 HTTP API

`GET /diagnose/port`

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `host` | 必填 | 交换机地址 |
| `if_index` | 必填 | 端口 ifIndex |
| `port` | 161 | SNMP 端口 |
| `community` | public | SNMPv2c community |
| `timeout` | 6 | 总时限（秒），期间自动补采 |
| `interval` | 1 | 补采间隔（秒） |
| `max_attempts` | 16 | 采样次数硬上限，与总时限先到先停 |

成功响应（节选）：

```json
{
  "status": "ok",
  "rate": {"in_rate_mbps": 300.0, "bandwidth_utilization_pct": 30.0, "...": "..."},
  "interval": {"first_sys_uptime": 14805, "second_sys_uptime": 14905,
               "first_boot_generation": 1, "second_boot_generation": 1},
  "baseline": {"oper_status": 1, "sys_uptime": 14905, "...": "..."},
  "attempts": 2, "successful_samples": 2, "errors": []
}
```

缺少可比样本时 `status=unavailable`，并给出机器可读 `reason_code` 与中文 `reason`：

| reason_code | 含义 |
| --- | --- |
| `not_connected` | 任一次采样端口非 up |
| `bandwidth_changed` / `bandwidth_not_negotiated` | 协商带宽变化或未协商 |
| `rebooted` | 启动代次变化（设备重启） |
| `counter_reset` | 计数器不连续/被重置 |
| `link_flapped` | 采样区间内发生链路状态切换 |
| `uptime_not_advancing` / `uptime_unchanged` | 运行时间倒退 / 同一刻度需补采 |
| `snmp_unreachable` | 总时限内全部采样超时或设备不可达 |
| `snmp_data_error` | 设备有响应但数据不可读（如端口不存在） |
| `insufficient_samples` | 只取得一个有效样本，无法形成样本对 |

另有 `GET /health`、`GET /baselines`、`POST /baselines/reset`，交互式文档在 `/docs`。

## 6. 单端口核验 API（业务转发 vs SNMP 通道）

`GET /verify/port`

把两条平面分开取证、分别下结论。执行顺序固定为：

1. **探测前 SNMP**：优先复用「请求开始前 2 秒内」同一 `(host, port, if_index)` 的成功读数
   （响应 `snmp_check.pre.source="reused_recent"`，带 `age_seconds`）；没有合格读数则发一次真实 GET。
   `/diagnose/port` 的每次成功采样也会写入同一个近期读数缓存，所以先跑速率诊断再核验可直接复用。
2. **UDP 探针**：无论第 1 步 SNMP 是否应答，都向 `host:probe_port` 发送本轮随机 nonce 的
   真实 UDP JSON 探针，并在 `udp_wait` 秒内等待；**只认 nonce 匹配的本轮回包**
   （无法解析/nonce 不符/串轮数据报计为 `stray_replies`，不算可达）。
3. **探测后 SNMP**：探针结束后**必须重新 GET** 一次（`snmp_check.post.source="fresh"`）。
4. 全程受 `timeout` 总时限约束：各阶段等待取「自身超时」与「总时限剩余」的小值；
   时限用尽就返回已取得的证据，`status="partial"` 并在 `evidence_gaps` 与
   `recommendation` 中说明哪里不能判断。

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `host` | 必填 | 交换机地址（SNMP 与 UDP 探针同一主机） |
| `if_index` | 必填 | 端口 ifIndex |
| `port` | 161 | SNMP 端口（Compose 内为容器 161） |
| `probe_port` | 9999 | 样例交换机 UDP 业务探针端口 |
| `community` | public | SNMPv2c community |
| `timeout` | 6 | 核验总时限（秒），覆盖两次 SNMP + UDP 等待 |
| `udp_wait` | 1.5 | 本轮 UDP 探针等待回包时长（秒） |
| `reuse_recent` | true | 是否允许复用请求前 2 秒内的同端口 SNMP 读数 |

`verdict`（同时作为 `reason_code`）分诊规则：

| verdict | 触发条件 | 值班动作建议 |
| --- | --- | --- |
| `business_reachable` | 本轮收到 nonce 匹配的 UDP 回包 | 业务转发可达；SNMP 状态看 `snmp_check.channel`，未应答则另查管理通道，不要误判业务中断 |
| `check_business_forwarding` | UDP **等足** `udp_wait` 无匹配回包；且前/后两次 SNMP 都成功读到 `ifOperStatus=UP`、`boot_generation` 相同、`last_state_change` 相同（区间内无重启/切换） | **先查业务转发**（转发平面/ACL/路由/上联对端） |
| `snmp_channel_suspect` | UDP 等足无回包，但前/后 SNMP 未全部成功应答 | 证据不足以按规则指向业务；先恢复 SNMP 通道、确认 UP 稳定后重跑 |
| `port_not_up` | UDP 等足无回包，且至少一次 SNMP 读到端口非 UP | 「上联口 UP」前提不成立，先查链路/物理层 |
| `device_state_changed` | UDP 等足无回包，但两次 SNMP 间检测到重启或链路切换 | 先查设备重启/链路切换事件 |
| `inconclusive` | UDP 等待被总时限截断、探针未发出或证据不完整 | 加大 `timeout` 或减小 `udp_wait` 后重跑；响应 `evidence_gaps` 说明缺口 |

`snmp_check.channel` 取值：`healthy`（双读 UP 且稳定）、`no_response`（任一 GET 超时/传输失败）、
`data_error`（有响应但 OID/类型/实例不可读）、`unstable`（双读成功但状态/代次/切换时刻不一致）。
顶层另附便捷布尔字段 `business_reachable`、`snmp_answered`、`snmp_stable_up`。

正常响应（节选，完整结构见 `tests/test_verify_integration.py`）：

```json
{
  "status": "ok",
  "verdict": "business_reachable",
  "reason_code": "business_reachable",
  "recommendation": "本轮 UDP 探针收到 nonce 匹配回包（RTT 0.25 ms），业务转发可达；……",
  "business_reachable": true,
  "snmp_answered": true,
  "snmp_stable_up": true,
  "business_probe": {
    "nonce": "f1f3…", "sent": true, "replied": true, "matched_replies": 1,
    "rtt_ms": 0.252, "wait_requested_seconds": 1.5, "wait_used_seconds": 0.002,
    "wait_full": false, "reply": {"type": "snl-probe-rep", "nonce": "f1f3…",
                                  "if_index": 1, "oper_status": 1}
  },
  "snmp_check": {
    "channel": "healthy",
    "pre":  {"ok": true, "source": "fresh", "oper_status": 1, "boot_generation": 1,
             "last_state_change": 0, "age_seconds": 0.0},
    "post": {"ok": true, "source": "fresh", "oper_status": 1, "boot_generation": 1,
             "last_state_change": 0},
    "assessment": {"complete": true, "both_up": true, "no_reboot": true,
                   "no_state_change": true, "stable_up": true, "issues": []}
  },
  "timing": {"total_timeout_seconds": 6, "udp_wait_seconds": 1.5,
             "elapsed_seconds": 0.058, "snmp_pre_seconds": 0.051,
             "udp_probe_seconds": 0.001, "snmp_post_seconds": 0.007},
  "evidence_gaps": [],
  "errors": []
}
```

UDP 线协议（单个 UDP 数据报、UTF-8 JSON；`switch/probe_service.py` 与 `app/app/verify.py`
各自保留一份同构常量，与两边 `oids.py` 的分容器做法一致）：

```
请求  {"type":"snl-probe-req","v":1,"protocol":"snl-udp-probe/1",
       "nonce":"<32 hex>","if_index":1,"sent_at":<wall>}
应答  {"type":"snl-probe-rep","v":1,"protocol":"snl-udp-probe/1",
       "nonce":"<原样回填>","if_index":1,"oper_status":1,
       "business_replies_enabled":true,"device_uptime_cs":<int>,"replied_at":<wall>}
```

样例交换机仅在「目标 ifIndex 匹配 + `ifOperStatus=up` + 业务回包开关打开」时应答；
控制面 `POST /control/business-mute` 可**单独停掉业务回包**（SNMP 代理与链路状态完全不受影响），
`POST /control/business-unmute` 恢复。`GET /state` 额外返回 `business_replies_enabled`、
`probe_requests`、`probe_replies` 计数，可核对探针确实到达/应答。

## 7. 启动与演示

```bash
docker compose up -d --build
# 诊断/核验 API   http://127.0.0.1:18000  （容器内 8000）
# 交换机控制面     http://127.0.0.1:18080  （容器内 8080）
# 交换机 SNMP      127.0.0.1:1161/udp      （容器内 161）
# 交换机 UDP 探针  127.0.0.1:19999/udp     （容器内 9999）

bash demo/01_link_flap_recovery.sh   # 掉线 -> 恢复：link_flapped 另起基线，再采即恢复速率
bash demo/02_reboot_and_reset.sh     # 重启 rebooted / 计数重置 counter_reset
bash demo/03_slow_reply.sh           # 慢回包超时 -> 时限内补采，基线不倒退
bash demo/04_port_verify.sh          # 单端口核验：正常 / SNMP 失灵 / 业务失灵 三场景
```

`demo/04_port_verify.sh` 内部三段演示请求（也可手动执行；Compose 网络内 `host=sample-switch`）：

```bash
API=http://127.0.0.1:18000
# A. 正常：UDP 有回包 + 前后 SNMP 双 UP 稳定
curl -s "${API}/verify/port?host=sample-switch&if_index=1&timeout=6&udp_wait=1.5&reuse_recent=false"

# B. 两路失灵之一 —— SNMP 通道（先注入 3s 慢回包，超过 API 单次 SNMP 超时 1s）：
curl -s -X POST http://127.0.0.1:18080/control/delay \
  -H 'Content-Type: application/json' -d '{"seconds": 3}'
curl -s "${API}/verify/port?host=sample-switch&if_index=1&timeout=8&udp_wait=1.5&reuse_recent=false"
#    => verdict=business_reachable（UDP 照发且回包），snmp_check.channel=no_response（SNMP 另报）

# C. 两路失灵之二 —— 业务转发（单独停掉 UDP 业务回包，SNMP 照常）：
curl -s -X POST http://127.0.0.1:18080/control/delay/reset
curl -s -X POST http://127.0.0.1:18080/control/business-mute
curl -s "${API}/verify/port?host=sample-switch&if_index=1&timeout=6&udp_wait=1.5&reuse_recent=false"
#    => verdict=check_business_forwarding（UDP 等足无回包，前后 SNMP 双读 UP 且无重启/切换）
curl -s -X POST http://127.0.0.1:18080/control/business-unmute
```

样例交换机控制面：`POST /control/link-down|link-up|reboot|reset-counters`、
`POST /control/delay {"seconds": 3}`、`POST /control/delay/reset`、
`POST /control/business-mute|business-unmute`、`GET /state`。

> 提示：样例 SNMP 代理在单线程事件循环里用阻塞 sleep 模拟慢回包，场景 B 产生的
> 服务端延迟回调需要数秒排空；`demo/04` 在 B、C 之间内置了 6s 排空等待，
> 手动复现时请在切换到场景 C 前等待慢回调结束（或先 `delay/reset` 后稍候）。

## 8. 本地自测（无需 Docker）

```bash
pip install -r app/requirements.txt -r switch/requirements.txt pytest httpx
python -m pytest tests/ -q          # 48 passed：27 项原有 + 21 项核验新增
```

也可以直接按容器入口在本机起两个进程做真实报文联调（`app` 包根是 `app/` 目录，
`switch` 包根是仓库根，与 Dockerfile 的 `WORKDIR /srv` 布局等价）：

```bash
# 终端 1：样例交换机（SNMP 1161/udp、探针 19999/udp、控制面 18080）
SNMP_BIND_PORT=1161 PROBE_BIND_PORT=19999 CTRL_PORT=18080 \
  PYTHONPATH=/workspace python -m switch.main
# 终端 2：API（SNMP 默认指向 1161、探针默认 19999）
SNMP_PORT=1161 PROBE_PORT=19999 PYTHONPATH=/workspace/app \
  python -m uvicorn app.main:app --host 127.0.0.1 --port 18000
# 然后：API=http://127.0.0.1:18000 CTRL=http://127.0.0.1:18080 SWITCH_HOST=127.0.0.1 \
#       bash demo/04_port_verify.sh
```

## 9. 设计取舍与限制

- 速率分母只信设备 `sysUpTime`，不用本机墙钟，避免 NTP 调整和调度抖动污染区间；
  墙钟仅用于判定回包先后（迟到包）、近期读数复用窗口与在响应中展示采样时刻。
- 基线与近期 SNMP 读数缓存都存内存、按目标 key 隔离；多实例部署需换共享存储（当前未做）。
  近期缓存只保留每 key 最近 8 条、30s 内记录；复用窗口固定为需求规定的 2s。
- 样例交换机的「慢回包」用服务端阻塞延迟模拟，超过客户端单次 SNMP 超时（默认 1 秒、不重试）；
  诊断 API 在请求总时限内继续补采；核验 API 的单次 SNMP 等待会取「配置超时」与「总时限剩余」的小值。
- UDP 探针为演示用的最简 JSON/nonce 协议；真实设备可把 `app/app/verify.py` 的
  `udp_probe` 替换为业务协议探针（ICMP/业务端口握手等），分诊编排与证据结构不变。
- 只实现 SNMPv2c GET（按需求）；样例代理的 GETNEXT 统一回 EndOfMibView。
- `ifXTable` 以 64 位计数为准；若设备只支持 32 位 Counter32，客户端也接受但回绕周期更短。
- 本仓库的 Docker Compose 配置以 `docker compose up -d --build` 为准；
  在没有 Docker 守护进程的环境中，可用第 8 节的本机等价进程完成全部真实报文验证。
