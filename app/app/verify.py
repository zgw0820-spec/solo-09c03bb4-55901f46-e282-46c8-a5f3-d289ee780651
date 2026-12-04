"""单端口核验：真实 UDP 业务探针 + 探测前后 SNMP 双读 + 分诊结论。

值班场景：上联口 SNMP 显示 ifOperStatus=UP，但业务没有回包。值班员需要
先判断该查「业务转发（数据面）」还是「SNMP 通道（管理面）」。本模块把两条
平面分开取证、各自下结论：

1. 业务平面：向样例交换机的 UDP 探针端口发送带本轮随机 nonce 的真实 UDP
   探针；**只认本轮 nonce 匹配的回包**（迟到/串轮/无法解析的数据报只计为
   stray，不算业务可达）。SNMP 有没有答复都不影响探针发送。
2. 管理平面：探测前做一次 SNMP GET；若请求开始前 2 秒内已有同一
   (host, snmp_port, if_index) 的成功读数，可直接复用（响应中标注
   source=reused_recent 与 age_seconds）；**UDP 探测结束后必须重新 GET**。
3. 分诊规则（严格对应需求）：
   - 本轮收到匹配 UDP 回包 → verdict=business_reachable（业务可达）；
     SNMP 未应答/数据异常在 snmp_check 中另报，不改变业务结论。
   - UDP 等足 udp_wait 仍无匹配回包，且前后两次 SNMP 都成功读到 UP、
     启动代次相同、最近状态切换时刻相同（两次读数间未重启/未切换状态）
     → verdict=check_business_forwarding，建议先查业务转发。
   - 其余情况（SNMP 无应答/读数不一致/端口非 UP/区间内重启或切换）给出
     对应 verdict 与原因，不贸然建议业务转发。
   - 总时限 timeout 用尽则停止后续等待/读取，返回已有证据，并在
     evidence_gaps / recommendation 中说明哪里不能判断。

线协议常量与 switch/probe_service.py 保持一致（两个容器各自打包一份）。
"""

from __future__ import annotations

import asyncio
import json
import secrets
import socket
import time
from dataclasses import dataclass
from typing import Any, Protocol

PROBE_PROTOCOL = "snl-udp-probe/1"
PROBE_REQUEST_TYPE = "snl-probe-req"
PROBE_REPLY_TYPE = "snl-probe-rep"

# 探测前允许复用的、请求开始前的同端口 SNMP 读数时间窗（秒）
RECENT_REUSE_WINDOW_SECONDS = 2.0


# ---------------------------------------------------------------- UDP 探针

@dataclass
class ProbeOutcome:
    """一轮 UDP 探针的全部证据。"""

    host: str
    probe_port: int
    if_index: int
    nonce: str
    wait_requested_seconds: float
    wait_effective_seconds: float
    sent: bool = False
    send_error: str | None = None
    replied: bool = False                 # 是否收到本轮 nonce 匹配回包
    matched_replies: int = 0
    stray_replies: int = 0               # 非本轮/nonce 不匹配/无法解析的数据报
    wait_used_seconds: float = 0.0
    full_wait: bool = False               # 无匹配回包且实际等满了分配的等待时长
    rtt_ms: float | None = None
    reply: dict[str, Any] | None = None
    receive_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol": PROBE_PROTOCOL,
            "host": self.host,
            "probe_port": self.probe_port,
            "if_index": self.if_index,
            "nonce": self.nonce,
            "sent": self.sent,
            "send_error": self.send_error,
            "replied": self.replied,
            "matched_replies": self.matched_replies,
            "stray_replies": self.stray_replies,
            "wait_requested_seconds": round(self.wait_requested_seconds, 3),
            "wait_effective_seconds": round(self.wait_effective_seconds, 3),
            "wait_used_seconds": round(self.wait_used_seconds, 3),
            "wait_full": self.full_wait,
            "rtt_ms": self.rtt_ms,
            "reply": self.reply,
            "receive_error": self.receive_error,
        }


async def udp_probe(
    host: str,
    probe_port: int,
    if_index: int,
    wait_seconds: float,
    *,
    nonce: str | None = None,
) -> ProbeOutcome:
    """发送一个真实 UDP 探针并在 wait_seconds 内等待本轮匹配回包。

    使用非阻塞 UDP socket + 事件循环 sock_recvfrom；收到任何数据报都会
    尝试解析，只有 type/nonce 都匹配的应答才计入业务可达。
    """
    nonce = nonce or secrets.token_hex(16)
    outcome = ProbeOutcome(
        host=host,
        probe_port=probe_port,
        if_index=if_index,
        nonce=nonce,
        wait_requested_seconds=wait_seconds,
        wait_effective_seconds=wait_seconds,
    )
    packet = json.dumps(
        {
            "type": PROBE_REQUEST_TYPE,
            "v": 1,
            "protocol": PROBE_PROTOCOL,
            "nonce": nonce,
            "if_index": if_index,
            "sent_at": time.time(),
        },
        separators=(",", ":"),
    ).encode("utf-8")

    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setblocking(False)
    t_send = time.perf_counter()
    try:
        try:
            await loop.sock_sendto(sock, packet, (host, probe_port))
            outcome.sent = True
        except OSError as exc:
            outcome.send_error = f"{type(exc).__name__}: {exc}"
            outcome.wait_used_seconds = round(time.perf_counter() - t_send, 4)
            return outcome

        deadline = t_send + max(0.0, wait_seconds)
        while True:
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                break
            try:
                data, _addr = await asyncio.wait_for(
                    loop.sock_recvfrom(sock, 65535), timeout=remaining
                )
            except asyncio.TimeoutError:
                break
            except OSError as exc:
                # 例如 ICMP port unreachable 以 socket 错误形式上抛
                outcome.receive_error = f"{type(exc).__name__}: {exc}"
                break

            try:
                message = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                outcome.stray_replies += 1
                continue
            if (
                not isinstance(message, dict)
                or message.get("type") != PROBE_REPLY_TYPE
                or message.get("nonce") != nonce
            ):
                # 只认本轮 nonce：串轮/伪造/协议不符的回包不算证据
                outcome.stray_replies += 1
                continue

            outcome.replied = True
            outcome.matched_replies += 1
            outcome.rtt_ms = round((time.perf_counter() - t_send) * 1000.0, 3)
            outcome.reply = message
            break

        elapsed = time.perf_counter() - t_send
        outcome.wait_used_seconds = round(elapsed, 4)
        if not outcome.replied:
            outcome.full_wait = time.perf_counter() >= deadline - 1e-6
        return outcome
    finally:
        sock.close()


# ---------------------------------------------------------------- 近期读数缓存

class RecentReadingCache:
    """记录最近成功的 SNMP 采样，支持复用请求开始前 2 秒内的同端口读数。

    所有读写都在事件循环线程内同步完成，无需加锁。每个 key 只保留最近
    若干条，避免长期运行后无限增长。
    """

    def __init__(self, max_per_key: int = 8, retention_seconds: float = 30.0) -> None:
        self._records: dict[tuple[str, int, int], list[tuple[float, dict[str, Any]]]] = {}
        self._max_per_key = max_per_key
        self._retention = retention_seconds

    def record(self, key: tuple[str, int, int], sample: dict[str, Any]) -> None:
        now = time.time()
        lst = self._records.setdefault(key, [])
        lst.append((float(sample["wall_clock"]), sample))
        cutoff = now - self._retention
        lst[:] = [(w, s) for w, s in lst if w >= cutoff]
        if len(lst) > self._max_per_key:
            del lst[: -self._max_per_key]

    def find_reusable(
        self,
        key: tuple[str, int, int],
        started_at: float,
        window: float = RECENT_REUSE_WINDOW_SECONDS,
    ) -> dict[str, Any] | None:
        """返回 [started_at-window, started_at] 内最新的同端口成功读数。"""
        lst = self._records.get(key)
        if not lst:
            return None
        lower = started_at - window
        candidates = [
            (w, sample)
            for w, sample in lst
            if lower - 1e-6 <= w <= started_at + 0.001
        ]
        if not candidates:
            return None
        _wall, sample = max(candidates, key=lambda item: item[0])
        return sample


# ---------------------------------------------------------------- 协议与评估

class SnmpReader(Protocol):
    """核验编排所需的 SNMP 读取接口。

    read(budget_timeout) 中 budget_timeout 是距总时限的剩余秒数，
    实现方应把它与自身单次 SNMP 超时取小，保证总时限不被单次读取突破。
    """

    async def read(self, budget_timeout: float | None = None) -> dict[str, Any]: ...


def assess_snmp_pair(
    pre: dict[str, Any] | None, post: dict[str, Any] | None
) -> dict[str, Any]:
    """评估探测前后两次 SNMP 读数是否满足「都 UP 且无重启/切换」。"""
    issues: list[str] = []
    complete = pre is not None and post is not None

    both_up = bool(
        complete
        and pre is not None and post is not None
        and pre.get("oper_status") == 1
        and post.get("oper_status") == 1
    )
    if complete and pre is not None and post is not None:
        if pre.get("oper_status") != 1:
            issues.append(f"探测前 ifOperStatus={pre.get('oper_status')}（非 up）")
        if post.get("oper_status") != 1:
            issues.append(f"探测后 ifOperStatus={post.get('oper_status')}（非 up）")

    no_reboot = bool(
        complete and pre is not None and post is not None
        and pre.get("boot_generation") == post.get("boot_generation")
    )
    if complete and not no_reboot and pre is not None and post is not None:
        issues.append(
            f"启动代次变化：{pre.get('boot_generation')} -> {post.get('boot_generation')}（两次读数间设备重启）"
        )

    no_state_change = bool(
        complete and pre is not None and post is not None
        and pre.get("last_state_change") == post.get("last_state_change")
    )
    if complete and not no_state_change and pre is not None and post is not None:
        issues.append(
            f"最近状态切换时刻变化：{pre.get('last_state_change')} -> "
            f"{post.get('last_state_change')}（两次读数间发生链路状态切换）"
        )

    uptime_monotonic = bool(
        complete and pre is not None and post is not None
        and int(post.get("sys_uptime", 0)) >= int(pre.get("sys_uptime", 0))
    )
    if complete and not uptime_monotonic and pre is not None and post is not None:
        issues.append(
            f"sysUpTime 倒退：{pre.get('sys_uptime')} -> {post.get('sys_uptime')}"
        )

    stable_up = complete and both_up and no_reboot and no_state_change and uptime_monotonic
    return {
        "complete": complete,
        "both_up": both_up,
        "no_reboot": no_reboot,
        "no_state_change": no_state_change,
        "uptime_monotonic": uptime_monotonic,
        "stable_up": stable_up,
        "issues": issues,
    }


def _snmp_channel_state(
    pre_info: dict[str, Any], post_info: dict[str, Any], assessment: dict[str, Any]
) -> str:
    """管理平面结论码：healthy / no_response / data_error / unstable。"""
    errors = [pre_info.get("error"), post_info.get("error")]
    if any(isinstance(e, str) and ("NoSuch" in e or "类型异常" in e or "不可读" in e
                                  or "OID" in e) for e in errors):
        return "data_error"
    if not pre_info.get("ok") or not post_info.get("ok"):
        return "no_response"
    if not assessment["stable_up"]:
        return "unstable"
    return "healthy"


def _stage_info(sample: dict[str, Any] | None, *, source: str,
                error: str | None, started_wall: float) -> dict[str, Any]:
    if sample is None:
        return {
            "ok": False,
            "source": source,
            "sampled_at": None,
            "age_seconds": None,
            "oper_status": None,
            "boot_generation": None,
            "last_state_change": None,
            "sys_uptime": None,
            "error": error,
        }
    return {
        "ok": True,
        "source": source,
        "sampled_at": sample["wall_clock"],
        "age_seconds": round(max(0.0, started_wall - sample["wall_clock"]), 3),
        "oper_status": sample.get("oper_status"),
        "boot_generation": sample.get("boot_generation"),
        "last_state_change": sample.get("last_state_change"),
        "sys_uptime": sample.get("sys_uptime"),
        "error": error,
    }


# ---------------------------------------------------------------- 编排

async def verify_port(
    *,
    host: str,
    if_index: int,
    snmp_port: int,
    probe_port: int,
    snmp_reader: SnmpReader,
    recent: RecentReadingCache,
    total_timeout: float,
    udp_wait: float,
    reuse_recent: bool = True,
    prober: Any = udp_probe,
) -> dict[str, Any]:
    """执行一次单端口核验，返回可直接 JSON 序列化的证据与分诊结论。"""
    started_wall = time.time()
    start_mono = time.monotonic()
    deadline = start_mono + total_timeout
    key = (host, snmp_port, if_index)

    errors: list[dict[str, str]] = []
    gaps: list[str] = []
    timings: dict[str, float] = {}

    def remaining() -> float:
        return deadline - time.monotonic()

    # ---- 阶段 1：探测前 SNMP（优先复用请求开始前 2 秒内的同端口读数） ----
    t_stage = time.monotonic()
    pre_sample: dict[str, Any] | None = None
    pre_source = "fresh"
    pre_error: str | None = None
    reused = recent.find_reusable(key, started_wall) if reuse_recent else None

    if reused is not None:
        pre_sample = reused
        pre_source = "reused_recent"
    else:
        rem = remaining()
        if rem <= 0:
            pre_source = "skipped"
            pre_error = "总时限已用尽，未执行探测前 SNMP GET"
            errors.append({"stage": "snmp_pre", "error": pre_error})
            gaps.append("总时限在探测前已用尽，缺少探测前 SNMP 读数")
        else:
            try:
                pre_sample = await snmp_reader.read(rem)
            except Exception as exc:  # SNMP 无应答/数据错误都作为证据继续
                pre_error = f"{type(exc).__name__}: {exc}"
                errors.append({"stage": "snmp_pre", "error": pre_error})
            else:
                recent.record(key, pre_sample)
    timings["snmp_pre_seconds"] = round(time.monotonic() - t_stage, 3)
    pre_info = _stage_info(pre_sample, source=pre_source, error=pre_error,
                           started_wall=started_wall)

    # ---- 阶段 2：无论 SNMP 是否应答，都发送本轮真实 UDP 探针 ----
    t_stage = time.monotonic()
    rem = remaining()
    outcome: ProbeOutcome | None = None
    if rem <= 0:
        nonce = secrets.token_hex(16)
        outcome = ProbeOutcome(
            host=host, probe_port=probe_port, if_index=if_index, nonce=nonce,
            wait_requested_seconds=udp_wait, wait_effective_seconds=0.0,
            sent=False, send_error="总时限已用尽，UDP 探针未发送",
        )
        errors.append({"stage": "udp_probe", "error": outcome.send_error or "未发送"})
        gaps.append("总时限在 SNMP 阶段后已用尽，UDP 探针未发送")
    else:
        effective_wait = min(udp_wait, rem)
        try:
            outcome = await prober(host, probe_port, if_index, effective_wait)
        except Exception as exc:  # 探针本身的意外异常也要落成证据
            outcome = ProbeOutcome(
                host=host, probe_port=probe_port, if_index=if_index,
                nonce=secrets.token_hex(16),
                wait_requested_seconds=udp_wait,
                wait_effective_seconds=effective_wait,
                sent=False, send_error=f"{type(exc).__name__}: {exc}",
            )
            errors.append({"stage": "udp_probe", "error": outcome.send_error or "探针异常"})
        else:
            # 探针实际使用的是「请求 udp_wait 与总时限剩余」取小后的预算；
            # 对外证据中两个时长分别保留，便于判断 UDP 是否等足。
            outcome.wait_requested_seconds = udp_wait
            outcome.wait_effective_seconds = effective_wait
    timings["udp_probe_seconds"] = round(time.monotonic() - t_stage, 3)

    # ---- 阶段 3：探测结束后必须重新 GET 一次 SNMP ----
    t_stage = time.monotonic()
    post_sample: dict[str, Any] | None = None
    post_source = "fresh"
    post_error: str | None = None
    rem = remaining()
    if rem <= 0:
        post_source = "skipped"
        post_error = "总时限在 UDP 探测结束时已用尽，未执行探测后 SNMP GET"
        errors.append({"stage": "snmp_post", "error": post_error})
        gaps.append("总时限在 UDP 探测后用尽，缺少探测后 SNMP 读数（按要求应重新 GET）")
    else:
        try:
            post_sample = await snmp_reader.read(rem)
        except Exception as exc:
            post_error = f"{type(exc).__name__}: {exc}"
            errors.append({"stage": "snmp_post", "error": post_error})
        else:
            recent.record(key, post_sample)
    timings["snmp_post_seconds"] = round(time.monotonic() - t_stage, 3)
    post_info = _stage_info(post_sample, source=post_source, error=post_error,
                            started_wall=started_wall)

    # ---- 证据评估与分诊 ----
    assessment = assess_snmp_pair(pre_sample, post_sample)
    snmp_channel = _snmp_channel_state(pre_info, post_info, assessment)

    probe_dict = outcome.to_dict()
    probe_capped = outcome.wait_effective_seconds < udp_wait - 1e-6
    # 「UDP 等足」= 无匹配回包，且实际等满了请求的 udp_wait（未被总时限截断）
    udp_full_no_reply = (
        not outcome.replied
        and outcome.full_wait
        and not probe_capped
        and outcome.sent
    )
    deadline_exceeded = time.monotonic() >= deadline - 1e-6
    budget_partial = bool(gaps) or probe_capped

    verdict: str
    recommendation: str

    if outcome.replied:
        verdict = "business_reachable"
        if assessment["stable_up"]:
            recommendation = (
                f"本轮 UDP 探针收到 nonce 匹配回包（RTT {outcome.rtt_ms} ms），"
                "业务转发可达；探测前后两次 SNMP 均读到 ifOperStatus=UP，"
                "启动代次与最近状态切换时刻一致，SNMP 通道正常。"
            )
        else:
            snmp_problem = "；".join(assessment["issues"]) if assessment["issues"] else (
                "探测前 SNMP 无应答" if not pre_info["ok"] else "探测后 SNMP 无应答"
                if not post_info["ok"] else "SNMP 读数不一致"
            )
            recommendation = (
                f"本轮 UDP 探针收到 nonce 匹配回包（RTT {outcome.rtt_ms} ms），"
                "按本轮证据判定业务转发可达。SNMP 通道另报异常："
                f"{snmp_problem}（channel={snmp_channel}）；"
                "业务结论只认本轮 UDP 回包，请勿因 SNMP 未应答误判业务中断，"
                "请另行排查 SNMP/管理通道。"
            )
    elif not udp_full_no_reply:
        verdict = "inconclusive"
        if not outcome.sent:
            recommendation = (
                "UDP 探针未能发送（"
                f"{outcome.send_error or '未知原因'}），且总时限已到；"
                "没有取得本轮业务回包证据，不能判断业务转发是否可达。"
            )
        elif probe_capped:
            recommendation = (
                f"UDP 探针请求等待 {udp_wait:g}s，但总时限 {total_timeout:g}s "
                f"在探针阶段只剩余 {outcome.wait_effective_seconds:g}s，等待被截断"
                f"（实际 {outcome.wait_used_seconds:g}s）且无本轮匹配回包；"
                "未等足 UDP 等待时长，不能据此建议先查业务转发。"
                "请加大总时限或减小 udp_wait 后重跑。"
            )
        else:
            reason = outcome.receive_error or "等待期内未收到匹配回包"
            recommendation = (
                f"UDP 探针未取得本轮匹配回包（{reason}，实际等待 "
                f"{outcome.wait_used_seconds:g}s / 请求 {udp_wait:g}s）；"
                "证据不完整，无法在业务转发与通道问题之间定论。"
            )
        if not assessment["complete"]:
            recommendation += " 同时前后 SNMP 读数不完整：" + "；".join(assessment["issues"]) + "。"
    elif assessment["stable_up"]:
        verdict = "check_business_forwarding"
        recommendation = (
            f"UDP 探针等足 {udp_wait:g}s 仍无本轮 nonce 匹配回包"
            f"（共收到 {outcome.stray_replies} 个不匹配数据报）；"
            f"探测前（source={pre_info['source']}"
            + (f"，{pre_info['age_seconds']:g}s 前读数" if pre_info["age_seconds"] is not None else "")
            + "）与探测后重新 GET 的两次 SNMP 均成功读到 ifOperStatus=UP，"
            f"启动代次均为 {pre_sample['boot_generation']}、"
            f"最近状态切换时刻均为 {pre_sample['last_state_change']}，"
            "两次读数间未重启、未切换链路状态。管理面与端口 UP 证据可信，"
            "按核验规则建议值班员先查业务转发（转发平面/ACL/路由/上联对端业务），"
            "再查 SNMP 通道。"
        )
    elif pre_sample is not None and post_sample is not None and not assessment["both_up"]:
        verdict = "port_not_up"
        recommendation = (
            f"UDP 等足 {udp_wait:g}s 无回包，但前后 SNMP 读数显示端口并非两次都 UP"
            f"（pre ifOperStatus={pre_sample.get('oper_status')}，"
            f"post ifOperStatus={post_sample.get('oper_status')}；"
            f"{'；'.join(assessment['issues'])}）；"
            "「上联口 UP」的前提不成立，应先查链路/物理层与端口状态（down/非 up），"
            "不满足建议先查业务转发的条件。"
        )
    elif pre_sample is None or post_sample is None:
        verdict = "snmp_channel_suspect"
        missing = []
        if pre_sample is None:
            missing.append(f"探测前 SNMP（{pre_error or '无应答'}）")
        if post_sample is None:
            missing.append(f"探测后 SNMP GET（{post_error or '无应答'}）")
        recommendation = (
            f"UDP 等足 {udp_wait:g}s 仍无本轮回包，但 {'；'.join(missing)}，"
            "未能取得「前后两次 SNMP 都读到 UP 且无重启/切换」的完整证据，"
            "按规则不能建议先查业务转发；请先恢复 SNMP 通道、确认端口 UP 稳定后重跑核验，"
            "再决定排查方向。"
        )
    else:
        verdict = "device_state_changed"
        recommendation = (
            f"UDP 等足 {udp_wait:g}s 无回包，但两次 SNMP 读数之间检测到重启或链路状态切换"
            f"（{'；'.join(assessment['issues'])}）；UP 证据在核验区间内不稳定，"
            "应先排查设备重启/链路切换事件，暂不建议直接查业务转发。"
        )

    result: dict[str, Any] = {
        "status": "partial" if budget_partial else "ok",
        "verdict": verdict,
        "reason_code": verdict,
        "recommendation": recommendation,
        "business_reachable": outcome.replied,
        "snmp_answered": bool(pre_info["ok"] and post_info["ok"]),
        "snmp_stable_up": assessment["stable_up"],
        "business_probe": probe_dict,
        "snmp_check": {
            "channel": snmp_channel,
            "pre": pre_info,
            "post": post_info,
            "assessment": assessment,
        },
        "timing": {
            "total_timeout_seconds": total_timeout,
            "udp_wait_seconds": udp_wait,
            "started_at_wall": round(started_wall, 3),
            "elapsed_seconds": round(time.monotonic() - start_mono, 3),
            "deadline_exceeded": deadline_exceeded,
            **timings,
        },
        "evidence_gaps": gaps,
        "errors": errors,
    }
    return result
