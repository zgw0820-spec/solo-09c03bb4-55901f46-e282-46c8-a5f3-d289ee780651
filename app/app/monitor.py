"""单端口诊断核心：采样比对、基线管理与速率计算。

设计要点（对应需求）：
- 只有两次采样都 up、协商带宽相同，且期间没有断链、重启、计数重置、
  运行时间不倒退，才认为两次采样可比，用「设备运行时间差」计算速率。
- 任何一次不可比都另起基线；基线只随更新的采样向前滚动，
  迟到（wall_clock 更旧）的回包不能让基线倒退。
- 总时限内可反复补采；时限用尽仍没有可比样本时，说明最后一个原因。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from .snmp_client import SnmpDataError, SnmpTransportError

COUNTER64_MOD = 1 << 64
MAX_SAMPLE_ATTEMPTS = 16  # 总时限之外的硬上限，防止异常情况下无限循环


class Sampler(Protocol):
    async def get(self) -> dict[str, Any]: ...


# ---------------------------------------------------------------- 纯函数

def compare_samples(first: dict[str, Any], second: dict[str, Any]) -> tuple[bool, str, str]:
    """判断两次采样是否可用于速率计算。

    返回 (是否可比, 原因代码, 人类可读说明)。可比时原因为空串。
    比较前提：两次采样的 wall_clock second 不早于 first。
    """
    if first.get("oper_status") != 1:
        return False, "not_connected", f"基线采样端口状态为 {first.get('oper_status')}（非 up）"
    if second.get("oper_status") != 1:
        return False, "not_connected", f"最新采样端口状态为 {second.get('oper_status')}（非 up）"

    if first["high_speed_mbps"] <= 0 or second["high_speed_mbps"] <= 0:
        return False, "bandwidth_not_negotiated", "端口未协商出有效带宽（ifHighSpeed=0）"
    if first["high_speed_mbps"] != second["high_speed_mbps"]:
        return False, "bandwidth_changed", (
            f"协商带宽变化：{first['high_speed_mbps']} -> {second['high_speed_mbps']} Mbps"
        )

    if first["boot_generation"] != second["boot_generation"]:
        return False, "rebooted", (
            f"设备启动代次变化：{first['boot_generation']} -> {second['boot_generation']}"
        )

    u1, u2 = first["sys_uptime"], second["sys_uptime"]
    if u2 < u1:
        return False, "uptime_not_advancing", f"设备运行时间倒退：{u1} -> {u2}（百分之一秒）"

    # 计数重置：discontinuity 时刻变化，或重置点落在本次采样区间内
    d1, d2 = first["counter_discontinuity_time"], second["counter_discontinuity_time"]
    if d1 != d2 or (d2 != 0 and d2 > u1):
        return False, "counter_reset", (
            f"计数器发生重置/不连续（discontinuityTime {d1} -> {d2}，"
            f"区间运行时间 {u1} -> {u2}）"
        )

    # 断链：状态切换时刻变化，或切换点落在本次采样区间内
    l1, l2 = first["last_state_change"], second["last_state_change"]
    if l1 != l2 or (l2 != 0 and l2 > u1):
        return False, "link_flapped", (
            f"采样期间发生链路状态切换（lastStateChange {l1} -> {l2}，"
            f"区间运行时间 {u1} -> {u2}）"
        )

    if u2 == u1:
        # 两次采样落在同一设备时间刻度（TimeTicks 分辨率 1/100 秒），
        # 各标记均未变化，只是无法计算时间差：保留基线，等待下一次补采
        return False, "uptime_unchanged", f"两次采样的设备运行时间相同（{u1}），需补采以取得时间差"

    return True, "", ""


def counter64_delta(first: int, second: int) -> int:
    """处理 Counter64 回绕的字节计数差值。"""
    return (int(second) - int(first)) % COUNTER64_MOD


def compute_rate(first: dict[str, Any], second: dict[str, Any]) -> dict[str, Any]:
    """基于设备运行时间差计算入站速率与带宽占用。调用前必须通过 compare_samples。"""
    uptime_delta_cs = second["sys_uptime"] - first["sys_uptime"]
    if uptime_delta_cs <= 0:
        raise ValueError("设备运行时间差非正，无法计算速率")
    elapsed_seconds = uptime_delta_cs / 100.0
    byte_delta = counter64_delta(first["hc_in_octets"], second["hc_in_octets"])
    rate_bps = byte_delta * 8 / elapsed_seconds
    speed_bps = second["high_speed_mbps"] * 1_000_000
    utilization_pct = rate_bps / speed_bps * 100 if speed_bps else None
    return {
        "byte_delta": byte_delta,
        "elapsed_seconds": elapsed_seconds,
        "uptime_delta_centiseconds": uptime_delta_cs,
        "in_rate_bps": rate_bps,
        "in_rate_mbps": rate_bps / 1_000_000,
        "bandwidth_mbps": second["high_speed_mbps"],
        "bandwidth_utilization_pct": utilization_pct,
    }


# ---------------------------------------------------------------- 基线存储

@dataclass
class Baseline:
    sample: dict[str, Any]
    anchor: int  # 单调递增的锚点序号，便于核对「基线不倒退」


class BaselineStore:
    """按 (主机, 端口, ifIndex) 保存当前基线。

    update 只接受 wall_clock 不早于现存基线的采样；迟到回包被拒绝，
    保证基线只向前滚动。
    """

    def __init__(self) -> None:
        self._data: dict[tuple[str, int, int], Baseline] = {}
        self._locks: dict[tuple[str, int, int], asyncio.Lock] = {}
        self._anchor_seq = 0

    def _lock_for(self, key: tuple[str, int, int]) -> asyncio.Lock:
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]

    def get(self, key: tuple[str, int, int]) -> Baseline | None:
        return self._data.get(key)

    def update(self, key: tuple[str, int, int], sample: dict[str, Any]) -> Baseline:
        existing = self._data.get(key)
        if existing is not None and sample["wall_clock"] < existing.sample["wall_clock"]:
            # 迟到回包：拒绝，基线保持不动
            return existing
        self._anchor_seq += 1
        baseline = Baseline(sample=sample, anchor=self._anchor_seq)
        self._data[key] = baseline
        return baseline

    def reset(self, key: tuple[str, int, int]) -> None:
        self._data.pop(key, None)

    async def lock(self, key: tuple[str, int, int]) -> asyncio.Lock:
        return self._lock_for(key)


# ---------------------------------------------------------------- 诊断编排

@dataclass
class DiagnoseResult:
    status: str  # "ok" | "unavailable"
    reason_code: str | None = None
    reason: str | None = None
    rate: dict[str, Any] | None = None
    interval: dict[str, Any] | None = None
    baseline: dict[str, Any] | None = None
    latest_sample: dict[str, Any] | None = None
    attempts: int = 0
    successful_samples: int = 0
    errors: list[dict[str, str]] = field(default_factory=list)


def _public_sample(sample: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in sample.items() if k != "wall_clock"} | {
        "wall_clock": sample["wall_clock"]
    }


async def diagnose(
    sampler: Sampler,
    key: tuple[str, int, int],
    store: BaselineStore,
    total_timeout: float,
    interval: float,
    max_attempts: int = MAX_SAMPLE_ATTEMPTS,
) -> DiagnoseResult:
    """在 total_timeout 内反复采样，直到拿到可比样本对或时限用尽。

    max_attempts 限制采样次数（默认硬上限 16），任一条件先到即停止。
    """
    deadline = time.monotonic() + total_timeout
    result = DiagnoseResult(status="unavailable")
    last_transport_error: str | None = None
    last_data_error: str | None = None
    lock = await store.lock(key)

    async with lock:
        baseline = store.get(key)
        first: dict[str, Any] | None = baseline.sample if baseline else None

        while result.attempts < min(MAX_SAMPLE_ATTEMPTS, max_attempts):
            result.attempts += 1
            try:
                sample = await sampler.get()
            except SnmpDataError as exc:
                last_data_error = str(exc)
                result.errors.append({"attempt": str(result.attempts), "error": str(exc)})
                sample = None
            except Exception as exc:  # SnmpTransportError 及其他采样异常都允许补采
                last_transport_error = str(exc)
                result.errors.append({"attempt": str(result.attempts), "error": str(exc)})
                sample = None

            if sample is not None:
                result.successful_samples += 1
                result.latest_sample = _public_sample(sample)

                if first is None:
                    # 首个成功采样：直接作为基线
                    baseline = store.update(key, sample)
                    first = sample
                elif sample["wall_clock"] < first["wall_clock"]:
                    # 迟到回包：丢弃，不允许基线倒退
                    result.errors.append(
                        {"attempt": str(result.attempts), "error": "迟到回包已丢弃（wall_clock 早于基线）"}
                    )
                else:
                    comparable, code, detail = compare_samples(first, sample)
                    if comparable:
                        rate = compute_rate(first, sample)
                        new_baseline = store.update(key, sample)
                        result.status = "ok"
                        result.reason_code = None
                        result.reason = None
                        result.rate = rate
                        result.interval = {
                            "first_wall_clock": first["wall_clock"],
                            "second_wall_clock": sample["wall_clock"],
                            "first_sys_uptime": first["sys_uptime"],
                            "second_sys_uptime": sample["sys_uptime"],
                            "first_boot_generation": first["boot_generation"],
                            "second_boot_generation": sample["boot_generation"],
                        }
                        result.baseline = _public_sample(new_baseline.sample)
                        return result

                    # 同一设备时间刻度：基线保持不动，等下一次补采
                    if code == "uptime_unchanged":
                        result.reason_code = code
                        result.reason = detail
                    else:
                        # 其他不可比情况：另起基线，记录原因后继续补采
                        new_baseline = store.update(key, sample)
                        result.reason_code = code
                        result.reason = detail
                        baseline = new_baseline
                        first = sample

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(interval, remaining))

        # 时限用尽：整理缺少可比样本的原因
        if result.reason_code is None:
            if result.successful_samples == 0:
                if last_data_error is not None and last_transport_error is None:
                    # 设备有响应但数据不可读（如端口不存在、类型不符），补采也不会变好
                    result.reason_code = "snmp_data_error"
                    result.reason = f"采样数据不可用：{last_data_error}"
                else:
                    result.reason_code = "snmp_unreachable"
                    detail = f"（最后错误：{last_transport_error}）" if last_transport_error else ""
                    result.reason = f"总时限内没有任何成功采样（SNMP 超时或设备不可达）{detail}"
            else:
                result.reason_code = result.reason_code or "insufficient_samples"
                result.reason = result.reason or "总时限内只取得一个有效样本，无法形成可比样本对"
        current = store.get(key)
        result.baseline = _public_sample(current.sample) if current else None
        return result
