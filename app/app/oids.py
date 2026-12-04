"""本服务使用的 SNMP OID 定义。

标准 MIB（RFC 1213 / RFC 2233 / RFC 3418）：
  ifHCInOctets          ifXEntry 64 位入站字节计数（Counter64）
  ifOperStatus          端口运行状态（1=up, 2=down）
  ifHighSpeed           协商带宽，单位 1,000,000 bit/s（Gauge32）
  ifCounterDiscontinuityTime  该端口计数最近一次重置/失效时刻（TimeTicks，sysUpTime 口径）
  sysUpTime             设备运行时间（TimeTicks，1/100 秒）

样例设备私有 MIB（演示用，占位企业号 99999，真实设备请替换为厂商标识）：
  snlIfLastStateChange  端口最近一次状态切换时刻（TimeTicks，sysUpTime 口径；0 表示自启动起未切换）
  snlBootGeneration     设备启动代次（Integer32，每次重启 +1）
"""

from __future__ import annotations

# --- 标准 MIB ---
SYS_NAME = (1, 3, 6, 1, 2, 1, 1, 5, 0)
SYS_UP_TIME = (1, 3, 6, 1, 2, 1, 1, 3, 0)

IF_HC_IN_OCTETS = (1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 6)
IF_OPER_STATUS = (1, 3, 6, 1, 2, 1, 2, 2, 1, 8)
IF_HIGH_SPEED = (1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 15)
IF_COUNTER_DISCONTINUITY_TIME = (1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 19)

# --- 样例设备私有 MIB（企业号 99999 为演示占位） ---
_ENTERPRISE = (1, 3, 6, 1, 4, 1, 99999)
SNL_IF_LAST_STATE_CHANGE = _ENTERPRISE + (1, 1)   # 实例后缀 = ifIndex
SNL_BOOT_GENERATION = _ENTERPRISE + (2, 1, 0)


def interface_oids(if_index: int) -> list[tuple[int, ...]]:
    """返回诊断单端口需要 GET 的全部 OID（含实例后缀）。"""
    return [
        IF_HC_IN_OCTETS + (if_index,),
        IF_OPER_STATUS + (if_index,),
        IF_HIGH_SPEED + (if_index,),
        IF_COUNTER_DISCONTINUITY_TIME + (if_index,),
        SNL_IF_LAST_STATE_CHANGE + (if_index,),
        SNL_BOOT_GENERATION,
        SYS_UP_TIME,
    ]


# ifOperStatus 枚举
IF_OPER_UP = 1
IF_OPER_DOWN = 2

# 结果里使用的字段名，顺序与 interface_oids 对应
FIELDS = (
    "hc_in_octets",
    "oper_status",
    "high_speed_mbps",
    "counter_discontinuity_time",
    "last_state_change",
    "boot_generation",
    "sys_uptime",
)

# 每个字段期望的 SNMP 值类型（pysnmp 类名）
EXPECTED_TYPES = {
    "hc_in_octets": ("Counter64", "Counter32"),
    "oper_status": ("Integer", "Integer32"),
    "high_speed_mbps": ("Gauge32", "Integer32", "Integer"),
    "counter_discontinuity_time": ("TimeTicks",),
    "last_state_change": ("TimeTicks",),
    "boot_generation": ("Integer32", "Integer"),
    "sys_uptime": ("TimeTicks",),
}
