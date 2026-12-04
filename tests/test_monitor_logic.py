"""monitor 纯逻辑单测：比对规则、回绕速率、基线只进不退。"""

import asyncio

import pytest

from app.monitor import (
    COUNTER64_MOD,
    BaselineStore,
    compare_samples,
    compute_rate,
    counter64_delta,
)


def make_sample(**overrides):
    base = {
        "hc_in_octets": 1_000_000,
        "oper_status": 1,
        "high_speed_mbps": 1000,
        "counter_discontinuity_time": 0,
        "last_state_change": 0,
        "boot_generation": 1,
        "sys_uptime": 10000,
        "wall_clock": 1000.0,
    }
    base.update(overrides)
    return base


def test_comparable_pair_passes_all_guards():
    a = make_sample()
    b = make_sample(hc_in_octets=2_000_000, sys_uptime=10100, wall_clock=1000.1)
    ok, code, _ = compare_samples(a, b)
    assert ok and code == ""


def test_down_on_either_side_not_comparable():
    a = make_sample()
    b = make_sample(oper_status=2, sys_uptime=10100)
    ok, code, _ = compare_samples(a, b)
    assert not ok and code == "not_connected"

    ok, code, _ = compare_samples(make_sample(oper_status=2), make_sample(sys_uptime=10100))
    assert not ok and code == "not_connected"


def test_bandwidth_change_and_unnegotiated():
    a = make_sample()
    b = make_sample(high_speed_mbps=100, sys_uptime=10100)
    ok, code, _ = compare_samples(a, b)
    assert not ok and code == "bandwidth_changed"

    b2 = make_sample(high_speed_mbps=0, sys_uptime=10100)
    ok, code, _ = compare_samples(a, b2)
    assert not ok and code == "bandwidth_not_negotiated"


def test_reboot_detected_via_boot_generation():
    a = make_sample()
    b = make_sample(boot_generation=2, sys_uptime=50, wall_clock=1000.1)
    ok, code, _ = compare_samples(a, b)
    assert not ok and code == "rebooted"


def test_uptime_unchanged_and_backward():
    a = make_sample(sys_uptime=10000)
    # 同一设备时间刻度：保留基线、等待补采
    ok, code, _ = compare_samples(a, make_sample(sys_uptime=10000))
    assert not ok and code == "uptime_unchanged"
    # 真正倒退才是异常
    ok, code, _ = compare_samples(a, make_sample(sys_uptime=9999))
    assert not ok and code == "uptime_not_advancing"


def test_counter_reset_detected_in_three_ways():
    a = make_sample(sys_uptime=10000, counter_discontinuity_time=0)
    # 1) discontinuity 时刻本身变化
    b = make_sample(sys_uptime=10100, counter_discontinuity_time=10050)
    ok, code, _ = compare_samples(a, b)
    assert not ok and code == "counter_reset"
    # 2) 重置点落在采样区间内部（两端字段相同但 d2 > u1）
    a2 = make_sample(sys_uptime=10000, counter_discontinuity_time=10050)
    b2 = make_sample(sys_uptime=10100, counter_discontinuity_time=10050)
    ok, code, _ = compare_samples(a2, b2)
    assert not ok and code == "counter_reset"
    # 3) 区间外的历史重置不影响后续采样
    a3 = make_sample(sys_uptime=11000, counter_discontinuity_time=10050)
    b3 = make_sample(sys_uptime=11100, counter_discontinuity_time=10050)
    ok, code, _ = compare_samples(a3, b3)
    assert ok


def test_link_flap_detected_in_three_ways():
    a = make_sample(sys_uptime=10000, last_state_change=0)
    b = make_sample(sys_uptime=10100, last_state_change=10040)
    ok, code, _ = compare_samples(a, b)
    assert not ok and code == "link_flapped"

    a2 = make_sample(sys_uptime=10000, last_state_change=10040)
    b2 = make_sample(sys_uptime=10100, last_state_change=10040)
    ok, code, _ = compare_samples(a2, b2)
    assert not ok and code == "link_flapped"

    a3 = make_sample(sys_uptime=11000, last_state_change=10040)
    b3 = make_sample(sys_uptime=11100, last_state_change=10040)
    ok, _, _ = compare_samples(a3, b3)
    assert ok


def test_counter64_wrap_delta():
    assert counter64_delta(COUNTER64_MOD - 500, 600) == 1100
    assert counter64_delta(100, 250) == 150


def test_compute_rate_uses_uptime_delta_and_utilization():
    # 1 秒间隔（100 cs），入站增加 12_500_000 字节 => 100 Mbps
    a = make_sample(hc_in_octets=0, sys_uptime=10000, high_speed_mbps=1000)
    b = make_sample(hc_in_octets=12_500_000, sys_uptime=10100)
    rate = compute_rate(a, b)
    assert rate["elapsed_seconds"] == pytest.approx(1.0)
    assert rate["in_rate_bps"] == pytest.approx(100_000_000)
    assert rate["bandwidth_utilization_pct"] == pytest.approx(10.0)


def test_compute_rate_handles_wrapped_counter():
    a = make_sample(hc_in_octets=COUNTER64_MOD - 6_250_000, sys_uptime=10000)
    b = make_sample(hc_in_octets=6_250_000, sys_uptime=10100)
    rate = compute_rate(a, b)
    assert rate["byte_delta"] == 12_500_000
    assert rate["in_rate_bps"] == pytest.approx(100_000_000)


def test_baseline_store_rejects_late_samples():
    store = BaselineStore()
    key = ("h", 161, 1)
    old = make_sample(wall_clock=1000.0, sys_uptime=10000)
    newer = make_sample(wall_clock=1001.0, sys_uptime=11000)
    late = make_sample(wall_clock=999.0, sys_uptime=9000)

    b1 = store.update(key, old)
    b2 = store.update(key, newer)
    assert b2.anchor > b1.anchor
    assert store.get(key).sample["sys_uptime"] == 11000

    # 迟到回包不能让基线倒退
    b3 = store.update(key, late)
    assert b3.anchor == b2.anchor
    assert store.get(key).sample["sys_uptime"] == 11000


def test_baseline_store_lock_is_stable_per_key():
    store = BaselineStore()
    key = ("h", 161, 1)
    assert asyncio.run(store.lock(key)) is asyncio.run(store.lock(key))
