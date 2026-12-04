"""样例交换机控制面 HTTP + SNMP 代理入口。

控制面（用于演示掉线/重启/慢回包）：
  GET  /state                   查看当前模拟状态
  POST /control/link-down       端口掉线（不重启，uptime 继续走，计数冻结）
  POST /control/link-up         端口恢复（记录最近状态切换时刻）
  POST /control/reboot          设备重启（启动代次 +1，uptime/计数清零）
  POST /control/reset-counters  仅重置端口计数（触发 discontinuity 标记）
  POST /control/delay           设置 SNMP 回包延迟（秒），模拟慢回包
  POST /control/delay/reset     取消延迟
"""

from __future__ import annotations

import os
import threading

import uvicorn
from fastapi import Body, FastAPI

from .snmp_agent import SnmpAgentThread
from .switch_state import TICK_SECONDS, SwitchState

SNMP_BIND_HOST = os.getenv("SNMP_BIND_HOST", "0.0.0.0")
SNMP_BIND_PORT = int(os.getenv("SNMP_BIND_PORT", "161"))
SNMP_COMMUNITY = os.getenv("SNMP_COMMUNITY", "public")
CTRL_HOST = os.getenv("CTRL_HOST", "0.0.0.0")
CTRL_PORT = int(os.getenv("CTRL_PORT", "8080"))

state = SwitchState()
app = FastAPI(title="样例交换机控制面", version="1.0.0")


class _TickThread(threading.Thread):
    def __init__(self) -> None:
        super().__init__(name="switch-tick", daemon=True)
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.wait(TICK_SECONDS):
            state.tick()

    def stop(self) -> None:
        self._stop.set()


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/state")
def get_state() -> dict:
    return state.snapshot()


@app.post("/control/link-down")
def link_down() -> dict:
    return state.link_down()


@app.post("/control/link-up")
def link_up() -> dict:
    return state.link_up()


@app.post("/control/reboot")
def reboot() -> dict:
    return state.reboot()


@app.post("/control/reset-counters")
def reset_counters() -> dict:
    return state.reset_counters()


@app.post("/control/delay")
def set_delay(payload: dict = Body(...)) -> dict:
    seconds = float(payload.get("seconds", 0))
    return state.set_delay(seconds)


@app.post("/control/delay/reset")
def reset_delay() -> dict:
    return state.set_delay(0.0)


def main() -> None:
    tick = _TickThread()
    tick.start()
    agent = SnmpAgentThread(state, SNMP_BIND_HOST, SNMP_BIND_PORT, SNMP_COMMUNITY)
    agent.start()
    if not agent.wait_ready():
        raise RuntimeError("SNMP 代理线程启动超时")
    try:
        uvicorn.run(app, host=CTRL_HOST, port=CTRL_PORT, log_level="warning")
    finally:
        agent.stop()
        tick.stop()


if __name__ == "__main__":
    main()
