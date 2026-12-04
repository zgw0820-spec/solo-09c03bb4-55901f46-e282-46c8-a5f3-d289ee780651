"""样例交换机的端口状态机（线程安全）。

由 SNMP 代理线程和控制面 HTTP 线程共同访问，所有可变状态都在锁内读写。
模拟器用「虚拟时间」而不是墙钟推进 uptime，这样重启/掉线场景完全确定：
  - 后台线程以固定节拍调用 tick()，up 期间 uptime 与字节计数一起增长；
  - 掉线期间 uptime 继续走（设备没重启），但字节计数冻结；
  - reboot 清零 uptime 并把启动代次 +1；
  - reset_counters 触发 ifCounterDiscontinuityTime 不连续标记。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

TICK_SECONDS = 0.05
# 演示用稳定负载：链路 up 时固定 300 Mbps
DEMO_RATE_BPS = 300_000_000
BYTES_PER_TICK = DEMO_RATE_BPS / 8 * TICK_SECONDS


@dataclass
class SwitchConfig:
    if_index: int = 1
    high_speed_mbps: int = 1000  # 协商带宽（ifHighSpeed）
    initial_generation: int = 1


class SwitchState:
    def __init__(self, cfg: SwitchConfig | None = None) -> None:
        cfg = cfg or SwitchConfig()
        self._lock = threading.Lock()
        self.if_index = cfg.if_index
        self.high_speed_mbps = cfg.high_speed_mbps
        self.boot_generation = cfg.initial_generation

        # 虚拟设备时间，单位百分之一秒（TimeTicks 口径）
        self._uptime_cs = 1000  # 模拟设备已启动 10 秒
        self._oper_status = 1
        self._hc_in_octets = 1_000_000
        self._discontinuity_time = 0
        self._last_state_change = 0
        # 模拟慢回包：read_oids 进入前 sleep 的秒数
        self.response_delay = 0.0
        # 业务 UDP 探针应答开关：可单独停掉业务回包（SNMP 通道不受影响），
        # 用于复现「上联口 SNMP 显示 UP，但业务探针无回包」。
        self._business_replies_enabled = True
        self._probe_requests = 0
        self._probe_replies = 0

    # ------------------------------------------------------------ 后台节拍

    def tick(self) -> None:
        with self._lock:
            self._uptime_cs += int(TICK_SECONDS * 100)
            if self._oper_status == 1:
                self._hc_in_octets += BYTES_PER_TICK

    # ------------------------------------------------------------ 控制面

    def link_down(self) -> dict:
        with self._lock:
            if self._oper_status == 1:
                self._oper_status = 2
                self._last_state_change = self._uptime_cs
            return self.snapshot_locked()

    def link_up(self) -> dict:
        with self._lock:
            if self._oper_status == 2:
                now = self._uptime_cs
                # 若 down/up 发生在同一 TimeTicks 刻度内，up 时刻顺延一个刻度，
                # 保证最近状态切换时刻严格大于 down 时刻，不覆盖掉线证据
                if now <= self._last_state_change:
                    now = self._last_state_change + 1
                self._oper_status = 1
                self._last_state_change = now
            return self.snapshot_locked()

    def reboot(self) -> dict:
        with self._lock:
            self.boot_generation += 1
            self._uptime_cs = 0
            self._oper_status = 1
            self._hc_in_octets = 0
            # 全新启动：一切不连续标记归零
            self._discontinuity_time = 0
            self._last_state_change = 0
            return self.snapshot_locked()

    def reset_counters(self) -> dict:
        with self._lock:
            self._hc_in_octets = 0
            # RFC 2233：计数重置时刻以当前 sysUpTime 记录
            self._discontinuity_time = self._uptime_cs
            return self.snapshot_locked()

    def set_delay(self, seconds: float) -> dict:
        with self._lock:
            self.response_delay = max(0.0, float(seconds))
            return {"response_delay": self.response_delay}

    # ------------------------------------------------------------ 业务 UDP 探针

    def set_business_replies(self, enabled: bool) -> dict:
        """单独打开/关闭业务 UDP 探针回包（不影响 SNMP 与链路状态）。"""
        with self._lock:
            self._business_replies_enabled = bool(enabled)
            return {"business_replies_enabled": self._business_replies_enabled}

    def probe_gate(self, if_index: int) -> tuple[bool, int, int]:
        """UDP 探针线程调用：返回 (是否允许回包, 当前 operStatus, 虚拟 uptime_cs)。

        只有目标端口就是本模拟器端口、链路 up 且业务回包开关打开时才应答；
        其余情况（含业务回包被单独停掉）一律静默丢弃，模拟业务面无回包。
        """
        with self._lock:
            oper_status = self._oper_status
            allowed = (
                self._business_replies_enabled
                and oper_status == 1
                and if_index == self.if_index
            )
            return allowed, oper_status, self._uptime_cs

    def note_probe_received(self) -> None:
        with self._lock:
            self._probe_requests += 1

    def note_probe_replied(self) -> None:
        with self._lock:
            self._probe_replies += 1

    # ------------------------------------------------------------ SNMP 读取

    def read_oids(self, oid_map: dict[tuple[int, ...], str]) -> dict[str, int]:
        """SNMP 代理线程调用。oid_map 为 OID -> 字段名。

        延迟在锁外模拟，避免控制面被一起卡住；慢回包会让客户端超时。
        """
        delay = self.response_delay
        if delay:
            time.sleep(delay)
        with self._lock:
            result: dict[str, int] = {}
            for oid, field in oid_map.items():
                result[field] = self._value_for(oid)
            return result

    def _value_for(self, oid: tuple[int, ...]) -> int:
        from .oids import (  # 局部导入避免循环依赖
            IF_COUNTER_DISCONTINUITY_TIME,
            IF_HC_IN_OCTETS,
            IF_HIGH_SPEED,
            IF_OPER_STATUS,
            SNL_BOOT_GENERATION,
            SNL_IF_LAST_STATE_CHANGE,
            SYS_NAME,
            SYS_UP_TIME,
        )

        if oid == SYS_NAME:
            return -1  # 字符串由 MIB 控制器特殊处理
        if oid == SYS_UP_TIME:
            return self._uptime_cs
        if oid == SNL_BOOT_GENERATION:
            return self.boot_generation
        if oid == IF_HC_IN_OCTETS + (self.if_index,):
            return int(self._hc_in_octets)
        if oid == IF_OPER_STATUS + (self.if_index,):
            return self._oper_status
        if oid == IF_HIGH_SPEED + (self.if_index,):
            return self.high_speed_mbps
        if oid == IF_COUNTER_DISCONTINUITY_TIME + (self.if_index,):
            return self._discontinuity_time
        if oid == SNL_IF_LAST_STATE_CHANGE + (self.if_index,):
            return self._last_state_change
        raise KeyError(oid)

    def snapshot(self) -> dict:
        with self._lock:
            return self.snapshot_locked()

    def snapshot_locked(self) -> dict:
        return {
            "if_index": self.if_index,
            "oper_status": self._oper_status,
            "high_speed_mbps": self.high_speed_mbps,
            "hc_in_octets": int(self._hc_in_octets),
            "sys_uptime_cs": self._uptime_cs,
            "counter_discontinuity_time": self._discontinuity_time,
            "last_state_change": self._last_state_change,
            "boot_generation": self.boot_generation,
            "response_delay": self.response_delay,
            "business_replies_enabled": self._business_replies_enabled,
            "probe_requests": self._probe_requests,
            "probe_replies": self._probe_replies,
        }
