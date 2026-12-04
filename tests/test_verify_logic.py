"""/verify/port 编排层与 UDP 探针的单元测试（假 reader / 假 prober / 真实 socket）。

覆盖分诊决策表：
- 本轮 UDP 有匹配回包 -> business_reachable（SNMP 异常另报）；
- UDP 等足无回包 + 前后 SNMP 双 UP 且无重启/切换 -> check_business_forwarding；
- SNMP 失败/端口非 UP/区间重启或切换 -> 不得建议先查业务转发；
- 总时限截断 UDP 等待 -> inconclusive + partial + 缺口说明；
- 请求前 2 秒内同端口读数复用窗口。
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time

from app.verify import (
    RECENT_REUSE_WINDOW_SECONDS,
    RecentReadingCache,
    ProbeOutcome,
    udp_probe,
    verify_port,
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
        "wall_clock": time.time(),
    }
    base.update(overrides)
    return base


class FakeReader:
    """按脚本返回采样或抛异常；记录每次收到的预算超时。"""

    def __init__(self, script):
        self._script = list(script)
        self.budget_timeouts: list[float | None] = []

    async def read(self, budget_timeout=None):
        self.budget_timeouts.append(budget_timeout)
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeProber:
    """记录等待时长并返回预置 outcome；也可按收到的 wait 动态构造截断 outcome。"""

    def __init__(self, outcome: ProbeOutcome | None = None, *, truncated: bool = False):
        self._outcome = outcome
        self._truncated = truncated
        self.waits: list[float] = []
        self.calls = 0

    async def __call__(self, host, probe_port, if_index, wait_seconds, *, nonce=None):
        self.calls += 1
        self.waits.append(wait_seconds)
        if self._outcome is not None:
            return self._outcome
        if self._truncated:
            return ProbeOutcome(
                host=host, probe_port=probe_port, if_index=if_index,
                nonce=nonce or "fake-nonce",
                wait_requested_seconds=2.0,
                wait_effective_seconds=wait_seconds,
                sent=True, replied=False,
                wait_used_seconds=wait_seconds, full_wait=False,
            )
        raise AssertionError("FakeProber 未配置 outcome")


def matched_outcome(wait=1.0, *, rtt=1.5) -> ProbeOutcome:
    return ProbeOutcome(
        host="h", probe_port=9999, if_index=1, nonce="nonce-abc",
        wait_requested_seconds=wait, wait_effective_seconds=wait,
        sent=True, replied=True, matched_replies=1, rtt_ms=rtt,
        reply={"type": "snl-probe-rep", "nonce": "nonce-abc", "oper_status": 1},
        wait_used_seconds=0.002, full_wait=False,
    )


def silent_full_outcome(wait=1.0) -> ProbeOutcome:
    return ProbeOutcome(
        host="h", probe_port=9999, if_index=1, nonce="nonce-xyz",
        wait_requested_seconds=wait, wait_effective_seconds=wait,
        sent=True, replied=False, wait_used_seconds=wait, full_wait=True,
    )


def run_verify(reader, prober, cache=None, **kwargs):
    cache = cache or RecentReadingCache()
    params = dict(
        host="h", if_index=1, snmp_port=161, probe_port=9999,
        snmp_reader=reader, recent=cache,
        total_timeout=5.0, udp_wait=1.0, reuse_recent=False,
        prober=prober,
    )
    params.update(kwargs)
    return asyncio.run(verify_port(**params))


# ------------------------------------------------------------ 分诊决策表

def test_normal_reply_reports_business_reachable_and_healthy_snmp():
    pre = make_sample(sys_uptime=10000)
    post = make_sample(sys_uptime=10100, wall_clock=time.time() + 0.01)
    result = run_verify(FakeReader([pre, post]), FakeProber(matched_outcome()))

    assert result["status"] == "ok"
    assert result["verdict"] == "business_reachable"
    assert result["reason_code"] == "business_reachable"
    assert result["business_reachable"] is True
    assert result["snmp_answered"] is True
    assert result["snmp_stable_up"] is True
    assert result["snmp_check"]["channel"] == "healthy"
    bp = result["business_probe"]
    assert bp["replied"] is True and bp["matched_replies"] == 1
    assert bp["nonce"] == "nonce-abc"
    assert bp["reply"]["nonce"] == "nonce-abc"
    assert result["evidence_gaps"] == []
    assert result["errors"] == []


def test_silent_udp_with_stable_double_up_recommends_business_forwarding():
    pre = make_sample(sys_uptime=10000, last_state_change=0, boot_generation=1)
    post = make_sample(sys_uptime=10100, last_state_change=0, boot_generation=1)
    result = run_verify(FakeReader([pre, post]), FakeProber(silent_full_outcome(1.0)))

    assert result["verdict"] == "check_business_forwarding"
    assert result["business_reachable"] is False
    assert result["snmp_stable_up"] is True
    assert result["snmp_check"]["assessment"]["stable_up"] is True
    assert result["business_probe"]["wait_full"] is True
    assert "先查业务转发" in result["recommendation"]
    assert result["status"] == "ok"
    assert result["evidence_gaps"] == []


def test_snmp_pre_silent_but_udp_replies_reports_snmp_separately():
    class Timeout(Exception):
        pass

    post = make_sample(sys_uptime=10100)
    reader = FakeReader([Timeout("No SNMP response received before timeout"), post])
    result = run_verify(reader, FakeProber(matched_outcome()))

    # 业务结论只认本轮 UDP 回包
    assert result["verdict"] == "business_reachable"
    assert result["business_reachable"] is True
    # SNMP 未应答另报
    assert result["snmp_answered"] is False
    assert result["snmp_check"]["channel"] == "no_response"
    assert result["snmp_check"]["pre"]["ok"] is False
    assert "timeout" in result["snmp_check"]["pre"]["error"].lower()
    assert result["snmp_check"]["post"]["ok"] is True
    stages = {e["stage"] for e in result["errors"]}
    assert "snmp_pre" in stages
    assert "SNMP" in result["recommendation"]


def test_udp_silent_and_both_snmp_fail_does_not_recommend_forwarding():
    class Timeout(Exception):
        pass

    reader = FakeReader([Timeout("timeout"), Timeout("timeout")])
    result = run_verify(reader, FakeProber(silent_full_outcome()))

    assert result["verdict"] == "snmp_channel_suspect"
    assert result["verdict"] != "check_business_forwarding"
    assert result["business_reachable"] is False
    assert result["snmp_check"]["channel"] == "no_response"
    assert "SNMP" in result["recommendation"]
    assert any(e["stage"] == "snmp_post" for e in result["errors"])


def test_reboot_between_reads_blocks_forwarding_recommendation():
    pre = make_sample(boot_generation=1, sys_uptime=10000)
    post = make_sample(boot_generation=2, sys_uptime=50, wall_clock=time.time() + 0.01)
    result = run_verify(FakeReader([pre, post]), FakeProber(silent_full_outcome()))

    assert result["verdict"] == "device_state_changed"
    assert result["snmp_check"]["assessment"]["no_reboot"] is False
    assert "重启" in result["recommendation"]
    assert result["verdict"] != "check_business_forwarding"


def test_state_change_between_reads_blocks_forwarding_recommendation():
    pre = make_sample(last_state_change=0, sys_uptime=10000)
    post = make_sample(last_state_change=10040, sys_uptime=10100)
    result = run_verify(FakeReader([pre, post]), FakeProber(silent_full_outcome()))

    assert result["verdict"] == "device_state_changed"
    assert result["snmp_check"]["assessment"]["no_state_change"] is False
    assert "链路状态切换" in result["recommendation"]


def test_port_down_on_post_classified_port_not_up():
    pre = make_sample(oper_status=1, sys_uptime=10000)
    post = make_sample(oper_status=2, sys_uptime=10100)
    result = run_verify(FakeReader([pre, post]), FakeProber(silent_full_outcome()))

    assert result["verdict"] == "port_not_up"
    assert result["snmp_check"]["assessment"]["both_up"] is False
    assert "非 up" in result["recommendation"] or "down" in result["recommendation"]


def test_budget_truncation_caps_udp_wait_and_returns_inconclusive():
    pre = make_sample()
    post = make_sample(sys_uptime=10100)
    prober = FakeProber(truncated=True)
    result = run_verify(
        FakeReader([pre, post]), prober,
        total_timeout=0.3, udp_wait=2.0,
    )

    # 编排层把剩余总时限传给探针，探针实际等待远小于请求的 udp_wait
    assert prober.waits[0] < 1.0
    assert result["status"] == "partial"
    assert result["verdict"] == "inconclusive"
    assert result["business_probe"]["wait_requested_seconds"] == 2.0
    assert result["business_probe"]["wait_effective_seconds"] < 1.0
    assert "截断" in result["recommendation"]
    # 已有证据仍然保留
    assert result["snmp_check"]["pre"]["ok"] is True
    assert result["snmp_check"]["post"]["ok"] is True


def test_zero_budget_returns_existing_evidence_and_gaps():
    cache = RecentReadingCache()
    seeded = make_sample(wall_clock=time.time() - 0.2)
    cache.record(("h", 161, 1), seeded)
    reader = FakeReader([make_sample(sys_uptime=10100)])
    prober = FakeProber(matched_outcome())  # 不应被调用
    result = run_verify(
        reader, prober, cache=cache, total_timeout=0.0, udp_wait=1.0,
        reuse_recent=True,
    )

    assert result["status"] == "partial"
    assert result["verdict"] == "inconclusive"
    assert prober.calls == 0
    # 预算为 0：复用的 pre 读数直接采用；探针与探测后 GET 都因无预算跳过
    assert len(reader.budget_timeouts) == 0
    gap_text = " ".join(result["evidence_gaps"])
    assert "UDP 探针未发送" in gap_text or "总时限" in gap_text
    assert any(e["stage"] == "snmp_post" for e in result["errors"])
    assert result["snmp_check"]["pre"]["source"] == "reused_recent"
    assert result["snmp_check"]["post"]["source"] == "skipped"


# ------------------------------------------------------------ 近期读数复用

def test_reuse_recent_reading_within_two_seconds_skips_pre_get():
    cache = RecentReadingCache()
    key = ("h", 161, 1)
    seeded = make_sample(sys_uptime=9000, wall_clock=time.time() - 0.4)
    cache.record(key, seeded)

    post = make_sample(sys_uptime=10100)
    reader = FakeReader([post])
    result = run_verify(reader, FakeProber(matched_outcome()), cache=cache,
                        reuse_recent=True, udp_wait=0.5)

    # 只有探测后的一次 GET
    assert len(reader.budget_timeouts) == 1
    assert result["snmp_check"]["pre"]["source"] == "reused_recent"
    assert result["snmp_check"]["pre"]["sys_uptime"] == 9000
    assert result["snmp_check"]["pre"]["age_seconds"] is not None
    assert result["snmp_check"]["pre"]["age_seconds"] < RECENT_REUSE_WINDOW_SECONDS
    assert result["snmp_check"]["post"]["source"] == "fresh"
    assert result["verdict"] == "business_reachable"


def test_reuse_window_expired_falls_back_to_fresh_pre_get():
    cache = RecentReadingCache()
    cache.record(("h", 161, 1), make_sample(wall_clock=time.time() - 3.0))
    reader = FakeReader([make_sample(), make_sample(sys_uptime=10100)])
    result = run_verify(reader, FakeProber(matched_outcome()), cache=cache,
                        reuse_recent=True)

    assert len(reader.budget_timeouts) == 2
    assert result["snmp_check"]["pre"]["source"] == "fresh"


def test_reuse_disabled_always_fresh():
    cache = RecentReadingCache()
    cache.record(("h", 161, 1), make_sample(wall_clock=time.time() - 0.1))
    reader = FakeReader([make_sample(), make_sample(sys_uptime=10100)])
    result = run_verify(reader, FakeProber(matched_outcome()), cache=cache,
                        reuse_recent=False)
    assert result["snmp_check"]["pre"]["source"] == "fresh"
    assert len(reader.budget_timeouts) == 2


# ------------------------------------------------------------ 真实 UDP socket

def _free_udp_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _UdpEchoServer(threading.Thread):
    """把收到的 JSON 原样（或固定错误 nonce）回送的最小 UDP 应答器。"""

    def __init__(self, port: int, *, wrong_nonce: bool = False, silent: bool = False):
        super().__init__(name="test-udp-echo", daemon=True)
        self._port = port
        self._wrong_nonce = wrong_nonce
        self._silent = silent
        self._stop_event = threading.Event()
        self._sock: socket.socket | None = None
        self.received = 0

    def run(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", self._port))
        sock.settimeout(0.1)
        self._sock = sock
        while not self._stop_event.is_set():
            try:
                data, addr = sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            self.received += 1
            if self._silent:
                continue
            try:
                msg = json.loads(data.decode())
            except Exception:
                continue
            if self._wrong_nonce:
                reply = {"type": "snl-probe-rep", "nonce": "someone-else"}
            else:
                reply = {"type": "snl-probe-rep", "nonce": msg.get("nonce"),
                         "oper_status": 1}
            try:
                sock.sendto(json.dumps(reply).encode(), addr)
            except OSError:
                pass
        sock.close()

    def stop(self) -> None:
        self._stop_event.set()
        self.join(timeout=3)


def test_real_udp_probe_matches_echo_nonce():
    port = _free_udp_port()
    server = _UdpEchoServer(port)
    server.start()
    try:
        outcome = asyncio.run(udp_probe("127.0.0.1", port, 1, 0.5))
        assert outcome.sent is True
        assert outcome.replied is True
        assert outcome.matched_replies == 1
        assert outcome.reply["nonce"] == outcome.nonce
        assert outcome.rtt_ms is not None and outcome.rtt_ms >= 0
    finally:
        server.stop()


def test_real_udp_probe_silent_port_waits_full():
    # 绑定但不应答的 socket：模拟业务面静默（同时避免 ICMP 拒绝）
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    try:
        outcome = asyncio.run(udp_probe("127.0.0.1", port, 1, 0.25))
        assert outcome.sent is True
        assert outcome.replied is False
        assert outcome.full_wait is True
        assert outcome.wait_used_seconds >= 0.2
    finally:
        sock.close()


def test_real_udp_probe_ignores_wrong_nonce_reply():
    port = _free_udp_port()
    server = _UdpEchoServer(port, wrong_nonce=True)
    server.start()
    try:
        outcome = asyncio.run(udp_probe("127.0.0.1", port, 1, 0.3))
        assert outcome.replied is False
        assert outcome.stray_replies >= 1
        assert outcome.full_wait is True
    finally:
        server.stop()
