"""单端口诊断 FastAPI 服务。

端点：
  GET /diagnose/port          在总时限内补采并给出入站速率/带宽占用
  GET /health                 服务自检
  GET /baselines              查看内存中的当前基线
  POST /baselines/reset       手动清除基线（下一次诊断重新建立）
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field
from pysnmp.hlapi.v3arch.asyncio import SnmpEngine

from .monitor import BaselineStore, DiagnoseResult, diagnose
from .snmp_client import SnmpConfig, get_profile

DEFAULT_COMMUNITY = os.getenv("SNMP_COMMUNITY", "public")
DEFAULT_SNMP_PORT = int(os.getenv("SNMP_PORT", "161"))
DEFAULT_TIMEOUT = float(os.getenv("DIAG_TIMEOUT", "6.0"))
DEFAULT_INTERVAL = float(os.getenv("DIAG_INTERVAL", "1.0"))
SNMP_TIMEOUT = float(os.getenv("SNMP_TIMEOUT", "1.0"))
SNMP_RETRIES = int(os.getenv("SNMP_RETRIES", "0"))

store = BaselineStore()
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
    """把 SnmpConfig 适配成 monitor.Sampler 协议（get()）。"""

    def __init__(self, cfg: SnmpConfig, if_index: int) -> None:
        self._cfg = cfg
        self._if_index = if_index

    async def get(self) -> dict[str, Any]:
        return await get_profile(self._cfg, self._if_index)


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
