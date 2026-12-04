"""端到端集成测试：FastAPI 诊断 API + PySNMP 真实回包 + 样例交换机状态机。

不依赖 Docker，直接在进程内启动样例交换机的 SNMP 代理线程，
诊断 API 通过真实 UDP/SNMP 报文访问它。
"""

import asyncio
import socket
import threading

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.snmp_client import SnmpConfig, get_profile
from switch.snmp_agent import SnmpAgentThread
from switch.switch_state import TICK_SECONDS, SwitchState


class _TickThread(threading.Thread):
    def __init__(self, state: SwitchState) -> None:
        super().__init__(name="test-tick", daemon=True)
        self._stop = threading.Event()
        self._state = state

    def run(self) -> None:
        while not self._stop.wait(TICK_SECONDS):
            self._state.tick()

    def stop(self) -> None:
        self._stop.set()


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture()
def switch_port():
    port = _free_port()
    state = SwitchState()
    tick = _TickThread(state)
    tick.start()
    agent = SnmpAgentThread(state, "127.0.0.1", port, community="public")
    agent.start()
    assert agent.wait_ready(), "SNMP 代理启动失败"
    yield port, state
    agent.stop()
    tick.stop()


@pytest.fixture()
def client():
    # 每个用例清空全局基线存储与近期 SNMP 读数缓存，避免不同动态端口/用例互相干扰
    from app.main import recent_readings, store
    store._data.clear()
    store._locks.clear()
    recent_readings._records.clear()
    with TestClient(app) as c:
        yield c
    store._data.clear()
    store._locks.clear()
    recent_readings._records.clear()


def _diag(client, port, **overrides):
    params = {
        "host": "127.0.0.1",
        "if_index": 1,
        "port": port,
        "timeout": 6,
        "interval": 0.3,
    }
    params.update(overrides)
    return client.get("/diagnose/port", params=params)


def test_snmp_get_profile_against_simulator(switch_port):
    port, _ = switch_port
    cfg = SnmpConfig(host="127.0.0.1", port=port, timeout=2, retries=0)
    sample = asyncio.run(get_profile(cfg, 1))
    assert sample["oper_status"] == 1
    assert sample["high_speed_mbps"] == 1000
    assert sample["boot_generation"] == 1
    assert sample["sys_uptime"] >= 1000
    assert isinstance(sample["hc_in_octets"], int)


def test_normal_rate_after_two_samples(switch_port, client):
    port, state = switch_port
    r1 = _diag(client, port)
    assert r1.status_code == 200
    body1 = r1.json()
    # 首个请求：要么只建立基线，要么预算内已完成两次采样直接出速率
    if body1["status"] == "unavailable":
        assert body1["reason_code"] in ("insufficient_samples", "uptime_unchanged")
        assert body1["successful_samples"] >= 1
        anchor1 = client.get("/baselines").json()["baselines"][f"127.0.0.1:{port}/if1"]["anchor"]
    else:
        anchor1 = client.get("/baselines").json()["baselines"][f"127.0.0.1:{port}/if1"]["anchor"]

    r2 = _diag(client, port)
    body2 = r2.json()
    assert body2["status"] == "ok", body2
    rate = body2["rate"]
    # 模拟器固定 300 Mbps 负载，允许调度抖动
    assert 270 <= rate["in_rate_mbps"] <= 330
    assert 27 <= rate["bandwidth_utilization_pct"] <= 33
    assert body2["interval"]["second_sys_uptime"] > body2["interval"]["first_sys_uptime"]
    anchor2 = client.get("/baselines").json()["baselines"][f"127.0.0.1:{port}/if1"]["anchor"]
    assert anchor2 >= anchor1  # 基线随新采样向前滚动


def test_link_flap_forces_rebaseline(switch_port, client):
    port, state = switch_port
    # 先建立稳定基线
    _diag(client, port)
    r_ok = _diag(client, port)
    assert r_ok.json()["status"] == "ok"

    # 掉线 -> 恢复：掉线前的流量不得参与恢复后的速率
    state.link_down()
    state.link_up()

    # 短预算只采一次：必然以旧基线对比恢复后的首个采样
    r = _diag(client, port, timeout=0.6, interval=0.2, max_attempts=1)
    body = r.json()
    assert body["status"] == "unavailable"
    assert body["reason_code"] == "link_flapped"
    assert "链路状态切换" in body["reason"]
    # 另起的基线已经是恢复后的采样
    assert body["baseline"]["oper_status"] == 1
    assert body["baseline"]["last_state_change"] > 0

    # 再采一次（区间内不再断链）即可恢复出速率
    r2 = _diag(client, port).json()
    assert r2["status"] == "ok"
    assert r2["interval"]["first_sys_uptime"] >= body["baseline"]["last_state_change"]


def test_reboot_forces_rebaseline(switch_port, client):
    port, state = switch_port
    _diag(client, port)

    state.reboot()
    body = _diag(client, port, timeout=0.6, interval=0.2, max_attempts=1).json()
    assert body["status"] == "unavailable"
    assert body["reason_code"] == "rebooted"
    assert body["baseline"]["boot_generation"] == 2
    assert body["baseline"]["sys_uptime"] < 1000

    body2 = _diag(client, port).json()
    assert body2["status"] == "ok"
    assert body2["interval"]["second_boot_generation"] == 2


def test_counter_reset_forces_rebaseline(switch_port, client):
    port, state = switch_port
    _diag(client, port)
    state.reset_counters()
    body = _diag(client, port, timeout=0.6, interval=0.2, max_attempts=1).json()
    assert body["status"] == "unavailable"
    assert body["reason_code"] == "counter_reset"
    assert body["baseline"]["counter_discontinuity_time"] > 0


def test_slow_reply_times_out_then_recovers(switch_port, client):
    port, state = switch_port
    # 回包延迟 3 秒，诊断侧 SNMP 单次超时 1 秒、不重试
    state.set_delay(3.0)
    body = _diag(client, port, timeout=2.5, interval=0.2).json()
    assert body["status"] == "unavailable"
    assert body["reason_code"] == "snmp_unreachable"
    assert body["successful_samples"] == 0
    assert len(body["errors"]) >= 1
    assert "timeout" in body["errors"][0]["error"].lower()

    state.set_delay(0.0)
    body2 = _diag(client, port, timeout=3, interval=0.2).json()
    # 此前没有基线，时限内若只采到 1 个样本则提示样本不足；继续一次即可出速率
    if body2["status"] != "ok":
        assert body2["reason_code"] == "insufficient_samples"
        body2 = _diag(client, port, timeout=3, interval=0.2).json()
    assert body2["status"] == "ok"


def test_unreachable_host_returns_reason(switch_port, client):
    port, _ = switch_port
    body = _diag(client, port + 10000 if port + 10000 < 65000 else port - 1,
                 timeout=1.5, interval=0.2).json()
    assert body["status"] == "unavailable"
    assert body["reason_code"] == "snmp_unreachable"
    assert body["successful_samples"] == 0


def test_missing_instance_classified_as_data_error(switch_port, client):
    port, _ = switch_port
    body = client.get("/diagnose/port", params={
        "host": "127.0.0.1", "if_index": 99, "port": port,
        "timeout": 1.5, "interval": 0.2, "max_attempts": 1,
    }).json()
    assert body["status"] == "unavailable"
    assert body["reason_code"] == "snmp_data_error"
    assert "NoSuchInstance" in body["errors"][0]["error"]


def test_baseline_never_moves_backward(switch_port, client):
    port, state = switch_port
    _diag(client, port)
    r = _diag(client, port).json()
    assert r["status"] == "ok"
    uptime_before = r["baseline"]["sys_uptime"]

    # 制造一次断链恢复，单采样请求应检测到 flap 并替换基线，锚点递增
    state.link_down()
    state.link_up()
    body = _diag(client, port, timeout=0.6, interval=0.2, max_attempts=1).json()
    assert body["reason_code"] == "link_flapped"
    anchor_after = client.get("/baselines").json()["baselines"][f"127.0.0.1:{port}/if1"]["anchor"]

    # 后续正常采样，基线锚点继续递增，uptime 单调
    r2 = _diag(client, port).json()
    assert r2["status"] == "ok"
    assert r2["baseline"]["sys_uptime"] >= uptime_before
    anchor_final = client.get("/baselines").json()["baselines"][f"127.0.0.1:{port}/if1"]["anchor"]
    assert anchor_final > anchor_after


def test_manual_baseline_reset(switch_port, client):
    port, _ = switch_port
    _diag(client, port)
    key = f"127.0.0.1:{port}/if1"
    assert key in client.get("/baselines").json()["baselines"]
    resp = client.post("/baselines/reset", params={"host": "127.0.0.1", "if_index": 1, "port": port})
    assert resp.status_code == 200
    assert client.get("/baselines").json()["baselines"] == {}
