"""SNMPv2c GET 客户端（基于 PySNMP 高层异步 API）。

一次 get_profile 调用发一个 GET 请求，取回端口诊断所需的全部 OID。
任何传输层、协议层或数据层异常都转成 SnmpError，由上层决定如何补采。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from pysnmp.hlapi.v3arch.asyncio import (
    CommunityData,
    ContextData,
    ObjectIdentity,
    ObjectType,
    SnmpEngine,
    UdpTransportTarget,
    get_cmd,
)
from pysnmp.proto.api import v2c

from . import oids


class SnmpError(Exception):
    """SNMP 采样失败（超时、协议错误、缺实例、类型不符等）。"""


class SnmpTransportError(SnmpError):
    """传输/协议层失败：无响应、超时、PDU 错误状态等。"""


class SnmpDataError(SnmpError):
    """数据层失败：noSuchInstance/noSuchObject、OID 不匹配、类型不符。"""


@dataclass(frozen=True)
class SnmpConfig:
    host: str
    port: int = 161
    community: str = "public"
    timeout: float = 1.0
    retries: int = 0
    # 复用同一个 SnmpEngine 以减少开销；测试中可注入
    engine: Any | None = None


def _is_exception_marker(value: Any) -> bool:
    return isinstance(value, (v2c.NoSuchObject, v2c.NoSuchInstance, v2c.EndOfMibView))


async def get_profile(cfg: SnmpConfig, if_index: int) -> dict[str, Any]:
    """对单端口执行一次 SNMPv2c GET，返回归一化后的采样字典。

    返回字段见 oids.FIELDS，另含 wall_clock（本机采集时刻）。
    """
    target_oids = oids.interface_oids(if_index)
    engine = cfg.engine or SnmpEngine()
    owns_engine = cfg.engine is None
    try:
        transport = await UdpTransportTarget.create(
            (cfg.host, cfg.port), timeout=cfg.timeout, retries=cfg.retries
        )
        error_indication, error_status, error_index, var_binds = await get_cmd(
            engine,
            CommunityData(cfg.community, mpModel=1),  # mpModel=1 => SNMPv2c
            transport,
            ContextData(),
            *[ObjectType(ObjectIdentity(oid)) for oid in target_oids],
        )
    finally:
        if owns_engine:
            close = getattr(engine, "close_dispatcher", None)
            if close is not None:
                close()

    if error_indication:
        raise SnmpTransportError(str(error_indication))
    if error_status:
        idx = int(error_index) - 1
        bad_oid = target_oids[idx] if 0 <= idx < len(target_oids) else "?"
        raise SnmpTransportError(f"{error_status.prettyPrint()} at {bad_oid}")

    sample: dict[str, Any] = {}
    for field, (requested_oid, var_bind) in zip(oids.FIELDS, zip(target_oids, var_binds)):
        response_oid, value = var_bind[0], var_bind[1]
        if tuple(response_oid) != requested_oid:
            raise SnmpDataError(
                f"响应 OID {tuple(response_oid)} 与请求 OID {requested_oid} 不一致"
            )
        if _is_exception_marker(value):
            raise SnmpDataError(f"{field} 不可读（{type(value).__name__}），OID={requested_oid}")
        type_name = type(value).__name__
        expected = oids.EXPECTED_TYPES[field]
        if type_name not in expected:
            raise SnmpDataError(
                f"{field} 类型异常：期望 {expected}，实际 {type_name}，OID={requested_oid}"
            )
        sample[field] = int(value)

    sample["wall_clock"] = time.time()
    return sample
