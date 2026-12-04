"""诊断编排层测试：用可控假采样器覆盖真实网络难以制造的时序场景。

重点验证：
- 迟到回包（wall_clock 倒退）不会让基线倒退；
- 同一设备时间刻度时保留基线继续补采；
- 补采成功后用设备运行时间差给出速率与采样区间。
"""

import asyncio

import pytest

from app.monitor import BaselineStore, diagnose


def make_sample(uptime, octets, wall, *, status=1, speed=1000, gen=1,
                disc=0, change=0):
    return {
        "hc_in_octets": octets,
        "oper_status": status,
        "high_speed_mbps": speed,
        "counter_discontinuity_time": disc,
        "last_state_change": change,
        "boot_generation": gen,
        "sys_uptime": uptime,
        "wall_clock": wall,
    }


class ScriptedSampler:
    """按脚本依次返回采样或抛出异常。"""

    def __init__(self, script):
        self._script = list(script)
        self.calls = 0

    async def get(self):
        self.calls += 1
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def run(coro):
    return asyncio.run(coro)


def test_late_reply_never_moves_baseline_backward():
    store = BaselineStore()
    key = ("h", 161, 1)
    # 先放入一个较新的基线（uptime=2000）
    newer = make_sample(2000, 2_000_000, wall=1002.0)
    store.update(key, newer)

    # 迟到回包 uptime=1500、wall_clock 更旧，随后才是正常的新采样
    late = make_sample(1500, 1_500_000, wall=1001.0)
    good = make_sample(2100, 2_125_000, wall=1003.0)  # +1s, +125000 字节 => 1 Mbps
    sampler = ScriptedSampler([late, good])

    result = run(diagnose(sampler, key, store, total_timeout=5, interval=0.01))
    assert result.status == "ok"
    # 迟到包被记录为错误并丢弃
    assert any("迟到" in e["error"] for e in result.errors)
    # 基线没有被迟到包覆盖：区间起点 uptime=2000
    assert result.interval["first_sys_uptime"] == 2000
    assert result.interval["second_sys_uptime"] == 2100
    assert result.rate["byte_delta"] == 125_000
    assert store.get(key).sample["sys_uptime"] == 2100


def test_uptime_unchanged_keeps_baseline_and_retries():
    store = BaselineStore()
    key = ("h", 161, 1)
    base = make_sample(1000, 0, wall=1000.0)
    store.update(key, base)

    same_tick = make_sample(1000, 0, wall=1000.05)
    good = make_sample(1100, 12_500_000, wall=1000.1)  # +1s => 100 Mbps
    sampler = ScriptedSampler([same_tick, good])

    result = run(diagnose(sampler, key, store, total_timeout=5, interval=0.01))
    assert result.status == "ok"
    assert result.reason_code is None
    # 同刻度采样没有替换基线：最终区间仍从 uptime=1000 起算
    assert result.interval["first_sys_uptime"] == 1000
    assert result.rate["in_rate_bps"] == pytest.approx(100_000_000)
    assert sampler.calls == 2


def test_transient_timeout_then_recovery_within_budget():
    store = BaselineStore()
    key = ("h", 161, 1)
    store.update(key, make_sample(5000, 0, wall=999.0))

    class Boom(Exception):
        pass

    sampler = ScriptedSampler([
        Boom("No SNMP response received before timeout"),
        make_sample(5100, 3_750_000, wall=1000.0),  # +1s => 30 Mbps
    ])
    result = run(diagnose(sampler, key, store, total_timeout=5, interval=0.01))
    assert result.status == "ok"
    # 本次请求内 1 次失败、1 次成功；另一个样本是请求前已存在的基线
    assert result.successful_samples == 1
    assert result.attempts == 2
    assert "timeout" in result.errors[0]["error"].lower()
    assert result.rate["in_rate_mbps"] == pytest.approx(30.0)
    assert result.interval is not None


def test_budget_exhausted_with_only_one_sample_explains_reason():
    store = BaselineStore()
    sampler = ScriptedSampler([make_sample(8000, 100, wall=1.0)])
    result = run(diagnose(sampler, ("h2", 161, 1), store,
                          total_timeout=0.05, interval=0.02, max_attempts=1))
    assert result.status == "unavailable"
    assert result.reason_code == "insufficient_samples"
    assert result.baseline is not None


def test_all_failures_report_snmp_unreachable():
    store = BaselineStore()

    class Boom(Exception):
        pass

    sampler = ScriptedSampler([Boom("timeout"), Boom("timeout")])
    result = run(diagnose(sampler, ("h3", 161, 1), store,
                          total_timeout=0.05, interval=0.02, max_attempts=2))
    assert result.status == "unavailable"
    assert result.reason_code == "snmp_unreachable"
    assert result.successful_samples == 0
    assert len(result.errors) == 2
