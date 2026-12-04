"""单端口诊断 FastAPI 服务。

端点：
  GET /diagnose/port          在总时限内补采并给出入站速率/带宽占用
  GET /verify/port            单端口核验：真实 UDP 探针 + 探测前后 SNMP 双读分诊
  GET /health                 服务自检
  GET /baselines              查看内存中的当前基线
  POST /baselines/reset       手动清除基线（下一次诊断重新建立）
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field
from pysnmp.hlapi.v3arch.asyncio import SnmpEngine

from .monitor import BaselineStore, DiagnoseResult, diagnose
from .snmp_client import SnmpConfig, get_profile
from .verify import RecentReadingCache, verify_port

DEFAULT_COMMUNITY = os.getenv("SNMP_COMMUNITY", "public")
DEFAULT_SNMP_PORT = int(os.getenv("SNMP_PORT", "161"))
DEFAULT_TIMEOUT = float(os.getenv("DIAG_TIMEOUT", "6.0"))
DEFAULT_INTERVAL = float(os.getenv("DIAG_INTERVAL", "1.0"))
SNMP_TIMEOUT = float(os.getenv("SNMP_TIMEOUT", "1.0"))
SNMP_RETRIES = int(os.getenv("SNMP_RETRIES", "0"))
DEFAULT_VERIFY_TIMEOUT = float(os.getenv("VERIFY_TIMEOUT", "6.0"))
DEFAULT_UDP_WAIT = float(os.getenv("UDP_WAIT", "1.5"))
DEFAULT_PROBE_PORT = int(os.getenv("PROBE_PORT", "9999"))

store = BaselineStore()
# 所有成功 SNMP 读数的近期缓存：/verify/port 可复用请求开始前 2 秒内的同端口读数，
# /diagnose/port 的每次采样也会写入同一缓存。
recent_readings = RecentReadingCache()
_engine: SnmpEngine | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _engine
    _engine = SnmpEngine()
    try:
        yield
    finally:
        close = getattr(_engine, "close_dispatcher", None)
        if close is not None:
            close()


app = FastAPI(title="单端口 SNMP 诊断 API", version="1.0.0", lifespan=lifespan)


class _SnmpSampler:
    """把 SnmpConfig 适配成 monitor.Sampler 协议（get()）。

    每次成功读数同时写入近期读数缓存，供 /verify/port 复用请求前 2 秒内
    的同端口 SNMP 读数。
    """

    def __init__(self, cfg: SnmpConfig, if_index: int) -> None:
        self._cfg = cfg
        self._if_index = if_index

    async def get(self) -> dict[str, Any]:
        sample = await get_profile(self._cfg, self._if_index)
        recent_readings.record((self._cfg.host, self._cfg.port, self._if_index), sample)
        return sample


class _VerifySnmpReader:
    """verify.SnmpReader 适配器：单次 GET 的超时取「配置超时」与「总时限剩余」的小值。"""

    def __init__(self, cfg: SnmpConfig, if_index: int) -> None:
        self._cfg = cfg
        self._if_index = if_index

    async def read(self, budget_timeout: float | None = None) -> dict[str, Any]:
        timeout = self._cfg.timeout
        if budget_timeout is not None and budget_timeout > 0:
            timeout = min(timeout, budget_timeout)
        cfg = replace(self._cfg, timeout=timeout)
        # 成功读数由 verify_port 编排层写入 recent_readings（pre/post 各一次）
        return await get_profile(cfg, self._if_index)


class RateModel(BaseModel):
    byte_delta: int
    elapsed_seconds: float
    uptime_delta_centiseconds: int
    in_rate_bps: float
    in_rate_mbps: float
    bandwidth_mbps: int
    bandwidth_utilization_pct: float | None = None


class DiagnoseResponse(BaseModel):
    status: str
    reason_code: str | None = None
    reason: str | None = None
    rate: RateModel | None = None
    interval: dict[str, Any] | None = None
    baseline: dict[str, Any] | None = None
    latest_sample: dict[str, Any] | None = None
    attempts: int
    successful_samples: int
    errors: list[dict[str, str]] = Field(default_factory=list)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/diagnose/port", response_model=DiagnoseResponse)
async def diagnose_port(
    host: str = Query(..., min_length=1, description="交换机地址"),
    if_index: int = Query(..., ge=1, description="端口 ifIndex"),
    port: int = Query(default=DEFAULT_SNMP_PORT, ge=1, le=65535, description="SNMP 端口"),
    community: str = Query(default=DEFAULT_COMMUNITY, description="SNMPv2c community"),
    timeout: float = Query(default=DEFAULT_TIMEOUT, gt=0, le=120, description="总时限（秒），期间可补采"),
    interval: float = Query(default=DEFAULT_INTERVAL, gt=0, le=60, description="补采间隔（秒）"),
    max_attempts: int = Query(default=16, ge=1, le=16, description="采样次数上限，与总时限先到先停"),
) -> dict[str, Any]:
    cfg = SnmpConfig(
        host=host,
        port=port,
        community=community,
        timeout=SNMP_TIMEOUT,
        retries=SNMP_RETRIES,
        engine=_engine,
    )
    key = (host, port, if_index)
    result: DiagnoseResult = await diagnose(
        _SnmpSampler(cfg, if_index), key, store, timeout, interval, max_attempts=max_attempts
    )
    return result.__dict__


@app.get("/verify/port")
async def verify_port_endpoint(
    host: str = Query(..., min_length=1, description="交换机地址（SNMP 与 UDP 探针同一主机）"),
    if_index: int = Query(..., ge=1, description="端口 ifIndex"),
    port: int = Query(default=DEFAULT_SNMP_PORT, ge=1, le=65535, description="SNMP 端口"),
    probe_port: int = Query(default=DEFAULT_PROBE_PORT, ge=1, le=65535,
                            description="样例交换机 UDP 业务探针端口"),
    community: str = Query(default=DEFAULT_COMMUNITY, description="SNMPv2c community"),
    timeout: float = Query(default=DEFAULT_VERIFY_TIMEOUT, gt=0, le=120,
                          description="核验总时限（秒），含两次 SNMP 与 UDP 等待"),
    udp_wait: float = Query(default=DEFAULT_UDP_WAIT, gt=0, le=30,
                           description="本轮 UDP 探针等待回包时长（秒）"),
    reuse_recent: bool = Query(default=True,
                               description="是否允许复用请求开始前 2 秒内同端口 SNMP 读数"),
) -> dict[str, Any]:
    """单端口核验：真实 UDP 探针 + 探测前后 SNMP 双读，给出业务/管理面分诊。

    - 只认本轮随机 nonce 的 UDP 回包：有回包即 business_reachable；
    - SNMP 未应答在 snmp_check 中另报，不影响业务结论；
    - UDP 等足仍无回包且前后两次 SNMP 均 UP、期间无重启/切换，才建议先查业务转发；
    - 总时限用尽时返回已有证据与 evidence_gaps。
    """
    cfg = SnmpConfig(
        host=host,
        port=port,
        community=community,
        timeout=SNMP_TIMEOUT,
        retries=SNMP_RETRIES,
        engine=_engine,
    )
    return await verify_port(
        host=host,
        if_index=if_index,
        snmp_port=port,
        probe_port=probe_port,
        snmp_reader=_VerifySnmpReader(cfg, if_index),
        recent=recent_readings,
        total_timeout=timeout,
        udp_wait=udp_wait,
        reuse_recent=reuse_recent,
    )


@app.get("/baselines")
async def list_baselines() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for (host, port, if_index), baseline in sorted(store._data.items()):
        out[f"{host}:{port}/if{if_index}"] = {
            "anchor": baseline.anchor,
            "sample": baseline.sample,
        }
    return {"baselines": out}


@app.post("/baselines/reset")
async def reset_baseline(
    host: str = Query(..., min_length=1),
    if_index: int = Query(..., ge=1),
    port: int = Query(default=DEFAULT_SNMP_PORT, ge=1, le=65535),
) -> dict[str, str]:
    key = (host, port, if_index)
    if store.get(key) is None:
        raise HTTPException(status_code=404, detail="该目标没有现存基线")
    store.reset(key)
    return {"status": "reset", "target": f"{host}:{port}/if{if_index}"}
