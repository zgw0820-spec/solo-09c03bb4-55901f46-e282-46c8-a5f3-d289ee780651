"""/verify/port 端到端集成测试：真实 FastAPI + 真实 SNMP/UDP 报文 + 样例交换机线程。

与 test_api_integration.py 一样不依赖 Docker：进程内启动样例交换机的
SNMP 代理线程与新增的 UDP 探针应答线程，核验 API 通过真实 UDP 报文
（SNMP 161 类端口 + 探针端口）访问它们。
"""

from __future__ import annotations

import socket
import threading

import pytest
from fastapi.testclient import TestClient

from app.main import app
from switch.probe_service import UdpProbeThread
from switch.snmp_agent import SnmpAgentThread
from switch.switch_state import TICK_SECONDS, SwitchState


class _TickThread(threading.Thread):
    def __init__(self, state: SwitchState) -> None:
        super().__init__(name="test-tick-verify", daemon=True)
        self._stop = threading.Event()
        self._state = state

    def run(self) -> None:
        while not self._stop.wait(TICK_SECONDS):
            self._state.tick()

    def stop(self) -> None:
        self._stop.set()


def _free_udp_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture()
def switch_stack():
    snmp_port = _free_udp_port()
    probe_port = _free_udp_port()
    state = SwitchState()
    tick = _TickThread(state)
    tick.start()
    agent = SnmpAgentThread(state, "127.0.0.1", snmp_port, community="public")
    agent.start()
    assert agent.wait_ready(), "SNMP 代理启动失败"
    probe = UdpProbeThread(state, "127.0.0.1", probe_port)
    probe.start()
    assert probe.wait_ready(), "UDP 探针线程启动失败"
    yield {"snmp_port": snmp_port, "probe_port": probe_port, "state": state}
    probe.stop()
    agent.stop()
    tick.stop()


@pytest.fixture()
def client():
    from app.main import recent_readings, store
    store._data.clear()
    store._locks.clear()
    recent_readings._records.clear()
    with TestClient(app) as c:
        yield c
    store._data.clear()
    store._locks.clear()
    recent_readings._records.clear()


def _verify(client, stack, **overrides):
    params = {
        "host": "127.0.0.1",
        "if_index": 1,
        "port": stack["snmp_port"],
        "probe_port": stack["probe_port"],
        "timeout": 5,
        "udp_wait": 0.5,
        "reuse_recent": "false",
    }
    params.update(overrides)
    return client.get("/verify/port", params=params)


def test_verify_normal_real_udp_probe_and_double_snmp(switch_stack, client):
    r = _verify(client, switch_stack)
    assert r.status_code == 200, r.text
    b = r.json()

    assert b["status"] == "ok"
    assert b["verdict"] == "business_reachable"
    assert b["reason_code"] == "business_reachable"
    assert b["business_reachable"] is True
    assert b["snmp_answered"] is True
    assert b["snmp_stable_up"] is True

    bp = b["business_probe"]
    assert bp["sent"] is True
    assert bp["replied"] is True
    assert bp["matched_replies"] == 1
    assert bp["stray_replies"] == 0
    assert bp["reply"]["type"] == "snl-probe-rep"
    assert bp["reply"]["nonce"] == bp["nonce"]  # 本轮 nonce 原样回填
    assert bp["reply"]["if_index"] == 1
    assert bp["reply"]["oper_status"] == 1
    assert bp["rtt_ms"] is not None and bp["rtt_ms"] >= 0

    sc = b["snmp_check"]
    assert sc["channel"] == "healthy"
    assert sc["pre"]["ok"] is True and sc["post"]["ok"] is True
    assert sc["pre"]["source"] == "fresh" and sc["post"]["source"] == "fresh"
    assert sc["pre"]["oper_status"] == 1 and sc["post"]["oper_status"] == 1
    assert sc["pre"]["boot_generation"] == sc["post"]["boot_generation"] == 1
    assert sc["assessment"]["stable_up"] is True
    assert b["evidence_gaps"] == []
    assert b["errors"] == []
    assert b["timing"]["elapsed_seconds"] < 5


def test_verify_second_call_reuses_recent_snmp_reading(switch_stack, client):
    # 第一次：禁用复用，产生 pre/post 两条新鲜读数
    r1 = _verify(client, switch_stack, reuse_recent="false", udp_wait=0.3)
    assert r1.status_code == 200, r1.text
    assert r1.json()["verdict"] == "business_reachable"

    # 第二次：显式允许复用；距第一次请求结束仅毫秒级，应命中 2 秒窗口
    r2 = _verify(client, switch_stack, udp_wait=0.3, reuse_recent="true")
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert b2["verdict"] == "business_reachable"
    assert b2["snmp_check"]["pre"]["source"] == "reused_recent"
    age = b2["snmp_check"]["pre"]["age_seconds"]
    assert age is not None and 0 <= age < 2.0
    # 探测结束后仍然重新 GET
    assert b2["snmp_check"]["post"]["source"] == "fresh"
    assert b2["snmp_check"]["post"]["ok"] is True


def test_verify_business_mute_recommends_business_forwarding(switch_stack, client):
    state = switch_stack["state"]
    state.set_business_replies(False)
    try:
        snap = state.snapshot()
        assert snap["business_replies_enabled"] is False

        r = _verify(client, switch_stack, udp_wait=0.4, timeout=5)
        assert r.status_code == 200, r.text
        b = r.json()

        assert b["verdict"] == "check_business_forwarding", b
        assert b["business_reachable"] is False
        bp = b["business_probe"]
        assert bp["sent"] is True
        assert bp["replied"] is False
        assert bp["matched_replies"] == 0
        assert bp["wait_full"] is True
        assert bp["wait_used_seconds"] >= 0.35

        sc = b["snmp_check"]
        assert sc["channel"] == "healthy"
        assert sc["pre"]["oper_status"] == 1 and sc["post"]["oper_status"] == 1
        assert sc["assessment"]["stable_up"] is True
        assert b["evidence_gaps"] == []
        assert "先查业务转发" in b["recommendation"]

        # 交换机侧确实收到了探针但没有回包
        snap = state.snapshot()
        assert snap["probe_requests"] >= 1
        assert snap["probe_replies"] == 0
    finally:
        state.set_business_replies(True)


def test_verify_snmp_silence_still_probes_and_reports_separately(switch_stack, client, monkeypatch):
    # 把 API 侧单次 SNMP 超时压到 0.5s，交换机回包延迟 1.5s -> 两次 GET 均超时
    import app.main as main_mod
    monkeypatch.setattr(main_mod, "SNMP_TIMEOUT", 0.5)
    state = switch_stack["state"]
    state.set_delay(1.5)
    try:
        r = _verify(client, switch_stack, timeout=6, udp_wait=0.3)
        assert r.status_code == 200, r.text
        b = r.json()

        # SNMP 没答复，UDP 探针照样发且收到回包 -> 业务可达
        assert b["verdict"] == "business_reachable", b
        assert b["business_reachable"] is True
        assert b["business_probe"]["replied"] is True
        assert b["business_probe"]["rtt_ms"] is not None

        # SNMP 未应答另报：前后两次都失败
        sc = b["snmp_check"]
        assert sc["channel"] == "no_response"
        assert sc["pre"]["ok"] is False
        assert sc["post"]["ok"] is False
        assert "timeout" in (sc["pre"]["error"] or "").lower()
        assert "timeout" in (sc["post"]["error"] or "").lower()
        stages = {e["stage"] for e in b["errors"]}
        assert {"snmp_pre", "snmp_post"} <= stages
        assert "SNMP" in b["recommendation"]
    finally:
        state.set_delay(0.0)


def test_verify_total_budget_truncates_wait_and_returns_partial(switch_stack, client):
    state = switch_stack["state"]
    state.set_business_replies(False)  # 业务静默，探针会吃满分配到的等待
    try:
        # 总时限 0.8s，却请求 10s UDP 等待：等待必被总时限截断
        r = _verify(client, switch_stack, timeout=0.8, udp_wait=10.0)
        assert r.status_code == 200, r.text
        b = r.json()

        assert b["status"] == "partial"
        assert b["verdict"] == "inconclusive"
        assert b["business_reachable"] is False
        bp = b["business_probe"]
        assert bp["wait_requested_seconds"] == 10.0
        assert bp["wait_effective_seconds"] < 1.0
        assert "截断" in b["recommendation"]
        # 已有证据仍返回：探测前 SNMP 很快成功
        assert b["snmp_check"]["pre"]["ok"] is True
        assert b["timing"]["elapsed_seconds"] <= 2.0
    finally:
        state.set_business_replies(True)


def test_verify_rejects_bad_params(switch_stack, client):
    r = client.get("/verify/port", params={
        "host": "127.0.0.1", "if_index": 1,
        "port": switch_stack["snmp_port"], "probe_port": switch_stack["probe_port"],
        "udp_wait": 0,
    })
    assert r.status_code == 422

    r2 = client.get("/verify/port", params={
        "host": "127.0.0.1", "if_index": 0,
        "port": switch_stack["snmp_port"], "probe_port": switch_stack["probe_port"],
    })
    assert r2.status_code == 422
