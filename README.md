# 单端口 SNMP 诊断 API（掉线恢复后的入站速率）

交换机上联口掉线又恢复后，值班员需要看**恢复之后**的负载，不能把掉线前的流量算进来。
本服务用 FastAPI + PySNMP 对单个端口做 SNMPv2c GET 诊断，只在两次采样严格可比时，
才以**设备运行时间差**计算入站速率与带宽占用；一旦发现掉线、重启、计数重置就另起基线，
且迟到的回包不会让基线倒退。

## 1. 架构

```
docker compose
├── sample-switch   样例交换机（同包提供）
│     ├─ SNMPv2c 代理  UDP/161   （PySNMP 自建 MIB 控制器，响应 GET）
│     └─ 故障注入控制面 TCP/8080 （掉线/恢复、重启、计数重置、慢回包）
└── diag-api        诊断 API    TCP/8000 （FastAPI + PySNMP 高层异步 API）
```

目录：

| 路径 | 内容 |
| --- | --- |
| `app/` | 诊断服务：`snmp_client.py`（SNMP GET 客户端）、`monitor.py`（比对/基线/速率）、`main.py`（HTTP API）、`oids.py`（OID 定义） |
| `switch/` | 样例交换机：`snmp_agent.py`（SNMP 代理）、`switch_state.py`（线程安全状态机）、`main.py`（控制面入口） |
| `tests/` | 27 项测试：纯逻辑单测 + 真实 SNMP 报文的端到端集成测试 + 编排时序测试 |
| `demo/` | 三个演示脚本：掉线恢复、重启/计数重置、慢回包 |

## 2. 采集的 OID（一个 GET 请求取回全部 7 项）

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

## 5. HTTP API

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

## 6. 启动与演示

```bash
docker compose up -d --build
# 诊断 API     http://127.0.0.1:18000  （容器内 8000）
# 交换机控制面 http://127.0.0.1:18080  （容器内 8080）
# 交换机 SNMP  127.0.0.1:1161/udp      （容器内 161）

bash demo/01_link_flap_recovery.sh   # 掉线 -> 恢复：link_flapped 另起基线，再采即恢复速率
bash demo/02_reboot_and_reset.sh     # 重启 rebooted / 计数重置 counter_reset
bash demo/03_slow_reply.sh           # 慢回包超时 -> 时限内补采，基线不倒退
```

样例交换机控制面：`POST /control/link-down|link-up|reboot|reset-counters`、
`POST /control/delay {"seconds": 3}`、`POST /control/delay/reset`、`GET /state`。

## 7. 本地自测（无需 Docker）

```bash
pip install -r app/requirements.txt -r switch/requirements.txt
python -m pytest tests/ -q
```

## 8. 设计取舍与限制

- 速率分母只信设备 `sysUpTime`，不用本机墙钟，避免 NTP 调整和调度抖动污染区间；
  墙钟仅用于判定回包先后（迟到包）与在响应中展示采样时刻。
- 基线存内存、按目标 key 隔离并加异步锁；多实例部署需换共享存储（当前未做）。
- 样例交换机的「慢回包」用服务端延迟模拟，超过客户端单次 SNMP 超时（默认 1 秒、不重试）；
  诊断 API 在请求总时限内继续补采。
- 只实现 SNMPv2c GET（按需求）；样例代理的 GETNEXT 统一回 EndOfMibView。
- `ifXTable` 以 64 位计数为准；若设备只支持 32 位 Counter32，客户端也接受但回绕周期更短。
