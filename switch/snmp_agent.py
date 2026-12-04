"""样例交换机的 SNMPv2c 代理（运行在独立线程的 asyncio 事件循环里）。

只实现 GET/GETNEXT 响应：GET 精确匹配我们模拟的 OID，未支持的 OID
回 noSuchInstance；GETNEXT 返回 EndOfMibView（诊断 API 只用 GET）。
"""

from __future__ import annotations

import asyncio
import threading

from pysnmp.carrier.asyncio.dgram import udp
from pysnmp.entity import config, engine
from pysnmp.entity.rfc3413 import cmdrsp, context
from pysnmp.proto.api import v2c
from pysnmp.smi import instrum

from . import oids
from .switch_state import SwitchState


class _SwitchInstrum(instrum.AbstractMibInstrumController):
    def __init__(self, state: SwitchState, community: str) -> None:
        self._state = state
        self._if_index = state.if_index
        self._oid_to_field: dict[tuple[int, ...], str] = {
            oids.IF_HC_IN_OCTETS + (self._if_index,): "hc_in_octets",
            oids.IF_OPER_STATUS + (self._if_index,): "oper_status",
            oids.IF_HIGH_SPEED + (self._if_index,): "high_speed_mbps",
            oids.IF_COUNTER_DISCONTINUITY_TIME + (self._if_index,): "disc",
            oids.SNL_IF_LAST_STATE_CHANGE + (self._if_index,): "last_change",
            oids.SNL_BOOT_GENERATION: "boot_generation",
            oids.SYS_UP_TIME: "sys_uptime",
        }

    def read_variables(self, *var_binds, **ctx):
        values = self._state.read_oids(self._oid_to_field)
        out = []
        for oid, _ in var_binds:
            key = tuple(oid)
            if key == oids.SYS_NAME:
                out.append((oid, v2c.OctetString(oids.SYS_NAME_VALUE)))
                continue
            field = self._oid_to_field.get(key)
            if field is None:
                out.append((oid, v2c.NoSuchInstance()))
                continue
            raw = values[field]
            if field == "hc_in_octets":
                out.append((oid, v2c.Counter64(raw)))
            elif field in ("sys_uptime", "disc", "last_change"):
                out.append((oid, v2c.TimeTicks(raw)))
            elif field == "high_speed_mbps":
                out.append((oid, v2c.Gauge32(raw)))
            else:
                out.append((oid, v2c.Integer32(raw)))
        return out

    def read_next_variables(self, *var_binds, **ctx):
        # 诊断 API 只用 GET；GETNEXT 统一 EndOfMibView
        raise instrum.error.EndOfMibViewError(idx=0)


class SnmpAgentThread(threading.Thread):
    def __init__(self, state: SwitchState, bind_host: str, bind_port: int,
                 community: str = "public") -> None:
        super().__init__(name="snmp-agent", daemon=True)
        self._state = state
        self._bind = (bind_host, bind_port)
        self._community = community
        self._ready = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._snmp_engine: engine.SnmpEngine | None = None

    def wait_ready(self, timeout: float = 5.0) -> bool:
        return self._ready.wait(timeout)

    def run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        loop.call_soon_threadsafe(lambda: self._ready.set())
        loop.run_until_complete(self._serve(loop))

    async def _serve(self, loop: asyncio.AbstractEventLoop) -> None:
        snmp_engine = engine.SnmpEngine()
        self._snmp_engine = snmp_engine
        config.add_transport(
            snmp_engine,
            udp.DOMAIN_NAME,
            udp.UdpTransport().open_server_mode(self._bind),
        )
        config.add_v1_system(snmp_engine, "my-area", self._community)
        config.add_vacm_user(
            snmp_engine, 2, "my-area", "noAuthNoPriv",
            readSubTree=(1, 3, 6),
        )
        ctx = context.SnmpContext(snmp_engine)
        ctx.unregister_context_name(v2c.OctetString(""))
        ctx.register_context_name(v2c.OctetString(""), _SwitchInstrum(self._state, self._community))
        cmdrsp.GetCommandResponder(snmp_engine, ctx)
        cmdrsp.NextCommandResponder(snmp_engine, ctx)

        stop = asyncio.Event()
        loop.stop_event = stop  # type: ignore[attr-defined]
        await stop.wait()
        snmp_engine.close_dispatcher()

    def stop(self) -> None:
        if self._loop is not None and self._loop.is_running():
            stop: asyncio.Event = self._loop.stop_event  # type: ignore[attr-defined]
            self._loop.call_soon_threadsafe(stop.set)
            self.join(timeout=5)
