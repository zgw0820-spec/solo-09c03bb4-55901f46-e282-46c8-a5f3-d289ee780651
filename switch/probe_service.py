"""样例交换机的真实 UDP 业务探针应答线程。

核验 API（app/app/verify.py）向本端口发送 JSON UDP 探针，本线程在端口
连通（ifOperStatus=up）且业务回包开关打开时，原样回送带同一 nonce 的
UDP 数据报。线协议常量在 app/app/verify.py 与本文件各保留一份同构定义
（app 与 switch 分容器打包，与两边 oids.py 的处理方式一致）。

线协议（均为单个 UDP 数据报、UTF-8 JSON）：
  请求  {"type": "snl-probe-req", "v": 1, "nonce": "<hex>",
         "if_index": 1, "sent_at": <wall clock>}
  应答  {"type": "snl-probe-rep", "v": 1, "nonce": "<与请求相同>",
         "if_index": 1, "oper_status": 1,
         "business_replies_enabled": true,
         "device_uptime_cs": <虚拟运行时间>, "replied_at": <wall clock>}

业务回包可由控制面 POST /control/business-mute 单独停掉：此时 SNMP
代理与链路状态都正常，探针静默无回包，正是「上联口 UP、业务没回包」
的复现场景。
"""

from __future__ import annotations

import json
import socket
import threading
import time
from typing import Any

PROBE_PROTOCOL = "snl-udp-probe/1"
PROBE_REQUEST_TYPE = "snl-probe-req"
PROBE_REPLY_TYPE = "snl-probe-rep"


class UdpProbeThread(threading.Thread):
    """阻塞 UDP socket + 0.2s 超时轮询停止事件的应答线程（daemon）。"""

    def __init__(self, state: Any, bind_host: str, bind_port: int) -> None:
        super().__init__(name="udp-probe", daemon=True)
        self._state = state
        self._bind = (bind_host, bind_port)
        self._ready = threading.Event()
        self._stop_event = threading.Event()
        self._sock: socket.socket | None = None

    def wait_ready(self, timeout: float = 5.0) -> bool:
        return self._ready.wait(timeout)

    def run(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(self._bind)
            sock.settimeout(0.2)
            self._sock = sock
            self._ready.set()
            while not self._stop_event.is_set():
                try:
                    data, addr = sock.recvfrom(65535)
                except socket.timeout:
                    continue
                except OSError:
                    if self._stop_event.is_set():
                        break
                    continue
                self._handle_datagram(data, addr, sock)
        finally:
            self._sock = None
            sock.close()

    def _handle_datagram(self, data: bytes, addr: tuple[str, int],
                          sock: socket.socket) -> None:
        try:
            message = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(message, dict) or message.get("type") != PROBE_REQUEST_TYPE:
            return
        nonce = message.get("nonce")
        if not isinstance(nonce, str) or not nonce:
            return
        try:
            if_index = int(message.get("if_index", self._state.if_index))
        except (TypeError, ValueError):
            if_index = self._state.if_index

        self._state.note_probe_received()
        allowed, oper_status, uptime_cs = self._state.probe_gate(if_index)
        if not allowed:
            # 端口 down、ifIndex 不匹配或业务回包被单独停掉：静默不回包
            return

        reply = {
            "type": PROBE_REPLY_TYPE,
            "v": 1,
            "protocol": PROBE_PROTOCOL,
            "nonce": nonce,  # 原样回填：核验端只认本轮同 nonce 回包
            "if_index": if_index,
            "oper_status": oper_status,
            "business_replies_enabled": True,
            "device_uptime_cs": uptime_cs,
            "replied_at": time.time(),
        }
        try:
            sock.sendto(json.dumps(reply, separators=(",", ":")).encode("utf-8"), addr)
            self._state.note_probe_replied()
        except OSError:
            pass

    def stop(self) -> None:
        self._stop_event.set()
        self.join(timeout=5)
