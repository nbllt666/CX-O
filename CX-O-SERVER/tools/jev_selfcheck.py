#!/usr/bin/env python3
"""类 JEV 判定服务（Qwen3-0.6B）运维自检脚本。

用途
----
面向运维的自检工具：对本地运行的 JEV 判定服务（默认 ``http://127.0.0.1:8010``）
执行健康检查 + 多条样例判定 + 可选超长请求（>512 tokens）回退验证，并输出
JSON 报告。脚本本身**不加载模型**、不 import torch。

做什么
------
1. ``GET /health``（``httpx.Client(trust_env=False)``）：检查可达、``loaded=true``；
2. 构造 ``InterruptJevConfig`` + ``InterruptJevClient``（注入
   ``call_voice_judge_tokens`` 传输），对内置样例文本各调用 ``samples`` 次
   ``evaluate(build_judge_messages(text, False), DEFAULT_JEV_LABEL_TOKENS)``；
3. 校验：非降级、概率键集合 == CANONICAL_LABELS、概率和与 1 偏差 <= 1e-5；
4. 汇总：P50/P95（nearest-rank）、降级数、每条样例平均概率；
5. ``--long-check``：发送 >512 tokens 的长 prompt，验证服务端 eager 回退仍
   返回 HTTP 200 且概率合法（脚本不加载 tokenizer，用字符数保守放大）。

退出码：0=全部成功且无降级（含 long-check 通过）；1=健康检查失败/存在降级/
失败（含 long-check 失败）。

运行：``python tools/jev_selfcheck.py --samples 2 --long-check --json``
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import sys
import time
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

# 允许 ``python tools/jev_selfcheck.py`` 直接运行时 import server.*
MODULE_ROOT = Path(os.path.dirname(os.path.abspath(__file__))).parent
if str(MODULE_ROOT) not in sys.path:
    sys.path.insert(0, str(MODULE_ROOT))

import httpx  # noqa: E402

from server.services.interrupt_jev import (  # noqa: E402
    CANONICAL_LABELS,
    InterruptJevClient,
    InterruptJevConfig,
    build_judge_messages,
)
from server.services.interrupt_jev_transport import (  # noqa: E402
    DEFAULT_JEV_ENDPOINT,
    DEFAULT_JEV_LABEL_TOKENS,
    call_voice_judge_tokens,
)

logger = logging.getLogger("jev_selfcheck")

DEFAULT_SAMPLES = 2
DEFAULT_TIMEOUT_MS = 2000.0
#: CPU-only 环境（无 CUDA torch）单次前向为秒级，未显式指定 --timeout-ms 时自动放宽
DEFAULT_TIMEOUT_MS_CPU = 180000.0
#: 首次判定触发模型加载的预热超时（秒）
WARMUP_TIMEOUT_S = 180.0
# Windows 下 httpx 首次构造客户端（SSL 上下文）可能耗时数秒，健康检查超时留足余量
HEALTH_TIMEOUT_S = 15.0
PROBABILITY_SUM_TOLERANCE = 1e-5

#: 内置样例文本（语义覆盖：查询请求 / 犹豫未决 / 闲聊 / 拒绝回应）
SAMPLE_TEXTS: tuple[str, ...] = (
    "帮我查一下明天的天气",
    "嗯…我想问一下",
    "今天天气不错啊",
    "你先吃吧我等会儿再说",
)

_LONG_BASE_SENTENCE = (
    "今天下午三点我们要在会议室讨论下个季度的产品规划以及客户反馈里提到的几个重点问题，"
    "请大家提前准备好相关材料并按时参加讨论，会后需要整理会议纪要并同步给所有团队成员。"
)


# --------------------------------------------------------------------------- #
# 日志
# --------------------------------------------------------------------------- #
def _ensure_utf8_stdio() -> None:
    """尽力把 stdout/stderr 切到 UTF-8（Windows GBK 控制台防中文/省略号编码失败）。"""
    for stream in (sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", "") or "").lower()
        reconfigure = getattr(stream, "reconfigure", None)
        if "utf" in encoding or not callable(reconfigure):
            continue
        try:
            reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001 - 编码切换失败不影响主流程
            pass


def setup_logging(*, to_stderr: bool = True) -> None:
    """配置项目规范日志格式 ``[timestamp] [INFO/ERROR] message``。

    ``to_stderr=True`` 时日志写 stderr，保证 ``--json`` 模式下 stdout 仅有 JSON。
    """
    stream = sys.stderr if to_stderr else sys.stdout
    handler = logging.StreamHandler(stream)
    handler.setFormatter(
        logging.Formatter(
            "[%(asctime)s] [%(levelname)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    logger.handlers.clear()
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


# --------------------------------------------------------------------------- #
# 纯函数（供离线单测）
# --------------------------------------------------------------------------- #
def _is_valid_probabilities(probabilities: Any, tolerance: float = PROBABILITY_SUM_TOLERANCE) -> tuple[bool, str]:
    """校验概率映射：键集合严格等于四态、值有限且在 [0,1]、和与 1 偏差 <= 容差。"""
    if not isinstance(probabilities, Mapping):
        return False, "probabilities 缺失或不是映射"
    keys = set(probabilities.keys())
    if keys != set(CANONICAL_LABELS):
        return False, f"概率键集合非法: {sorted(map(str, keys))}"
    values: list[float] = []
    for label in CANONICAL_LABELS:
        value = probabilities[label]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False, f"概率不是数字: {label}={value!r}"
        number = float(value)
        if not math.isfinite(number) or not 0.0 <= number <= 1.0:
            return False, f"概率越界或非有限: {label}={value!r}"
        values.append(number)
    total = math.fsum(values)
    if abs(total - 1.0) > tolerance:
        return False, f"概率和 {total!r} 与 1 偏差超过容差 {tolerance!r}"
    return True, ""


def classify_result(result: Any) -> str:
    """判定单条结果状态：``"ok"`` 或 ``"degraded"``。

    支持 dict 或具备同名属性的对象。降级（``degraded=True``）、概率缺失、
    键集合不完整、概率和不为 1 或 decision 非法都归为 ``"degraded"``。
    """
    if isinstance(result, Mapping):
        degraded = bool(result.get("degraded", False))
        probabilities = result.get("probabilities")
        decision = result.get("decision", "")
    else:
        degraded = bool(getattr(result, "degraded", False))
        probabilities = getattr(result, "probabilities", None)
        decision = getattr(result, "decision", "")
    if degraded:
        return "degraded"
    ok, _ = _is_valid_probabilities(probabilities)
    if not ok:
        return "degraded"
    if not isinstance(decision, str) or decision not in CANONICAL_LABELS:
        return "degraded"
    return "ok"


def _nearest_rank(sorted_values: Sequence[float], q: float) -> Optional[float]:
    """最近秩法分位数：``sorted[ceil(q*n)-1]``；空序列返回 None。"""
    if not sorted_values:
        return None
    n = len(sorted_values)
    rank = max(1, min(n, int(math.ceil(q * n))))
    return float(sorted_values[rank - 1])


def summarize_results(results: Sequence[Mapping[str, Any]]) -> dict:
    """汇总多条判定结果（输入 dict 含 elapsed_ms/degraded/probabilities/decision/text）。

    返回字段：total / ok / degraded / degraded_rate / p50_ms / p95_ms /
    mean_ms / min_ms / max_ms / per_sample（按 ``text`` 聚合的平均概率与平均耗时）。
    """
    records = list(results or [])
    total = len(records)
    ok_count = 0
    degraded_count = 0
    latencies: list[float] = []
    per_text: dict[str, dict[str, Any]] = {}

    for record in records:
        if not isinstance(record, Mapping):
            degraded_count += 1
            continue
        status = classify_result(record)
        if status == "ok":
            ok_count += 1
        else:
            degraded_count += 1
        elapsed = record.get("elapsed_ms", 0.0)
        if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool) and math.isfinite(elapsed):
            latencies.append(float(elapsed))

        text = record.get("text")
        if isinstance(text, str):
            bucket = per_text.setdefault(
                text,
                {
                    "text": text,
                    "calls": 0,
                    "ok": 0,
                    "degraded": 0,
                    "probability_sums": {label: [] for label in CANONICAL_LABELS},
                    "elapsed_samples": [],
                },
            )
            bucket["calls"] += 1
            if status == "ok":
                bucket["ok"] += 1
            else:
                bucket["degraded"] += 1
            probs = record.get("probabilities")
            if isinstance(probs, Mapping):
                for label in CANONICAL_LABELS:
                    value = probs.get(label)
                    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                        bucket["probability_sums"][label].append(float(value))
            if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool) and math.isfinite(elapsed):
                bucket["elapsed_samples"].append(float(elapsed))

    sorted_latencies = sorted(latencies)
    per_sample: list[dict[str, Any]] = []
    for bucket in per_text.values():
        avg_probs: dict[str, Optional[float]] = {}
        for label in CANONICAL_LABELS:
            values = bucket["probability_sums"][label]
            avg_probs[label] = round(sum(values) / len(values), 6) if values else None
        samples_ms = bucket["elapsed_samples"]
        per_sample.append(
            {
                "text": bucket["text"],
                "calls": bucket["calls"],
                "ok": bucket["ok"],
                "degraded": bucket["degraded"],
                "avg_probabilities": avg_probs,
                "avg_elapsed_ms": round(sum(samples_ms) / len(samples_ms), 3) if samples_ms else None,
            }
        )

    return {
        "total": total,
        "ok": ok_count,
        "degraded": degraded_count,
        "degraded_rate": round(degraded_count / total, 6) if total else 0.0,
        "p50_ms": _nearest_rank(sorted_latencies, 0.50),
        "p95_ms": _nearest_rank(sorted_latencies, 0.95),
        "mean_ms": round(sum(sorted_latencies) / len(sorted_latencies), 3) if sorted_latencies else None,
        "min_ms": sorted_latencies[0] if sorted_latencies else None,
        "max_ms": sorted_latencies[-1] if sorted_latencies else None,
        "per_sample": per_sample,
    }


def build_long_prompt_text(min_chars: int = 1800) -> str:
    """构造长度 >= ``min_chars`` 的可重复超长文本（保守估算 >512 tokens）。

    中文每字约 0.6~1 token，1800 汉字保守对应 >600 tokens，确保超过
    CUDA Graph 最大桶 512，触发服务端 eager 回退路径。
    """
    target = max(1, int(min_chars))
    parts: list[str] = []
    length = 0
    while length < target:
        parts.append(_LONG_BASE_SENTENCE)
        length += len(_LONG_BASE_SENTENCE)
    return "".join(parts)


def check_health_payload(payload: Any) -> tuple[bool, str]:
    """校验 ``/health`` 响应：必须为对象、loaded=true。返回 ``(ok, message)``。"""
    if not isinstance(payload, Mapping):
        return False, "健康检查响应不是 JSON 对象"
    if "loaded" not in payload:
        return False, "健康检查响应缺少 loaded 字段"
    loaded = payload.get("loaded")
    if loaded is not True:
        return False, f"服务模型未加载完成（loaded={loaded!r}），请等待模型加载后重试"
    status = payload.get("status")
    if status is not None and status != "ok":
        return False, f"服务状态异常（status={status!r}）"
    return True, "ok"


# --------------------------------------------------------------------------- #
# 网络与执行
# --------------------------------------------------------------------------- #
def fetch_health(endpoint: str, timeout_s: float = HEALTH_TIMEOUT_S) -> Any:
    """请求 ``GET {endpoint}/health``（绕过系统代理）。异常由调用方处理。"""
    url = f"{endpoint.rstrip('/')}/health"
    with httpx.Client(trust_env=False, timeout=timeout_s) as client:
        response = client.get(url)
        response.raise_for_status()
        return response.json()


def warmup_service(
    endpoint: str,
    model: str = "",
    timeout_s: float = WARMUP_TIMEOUT_S,
    *,
    text: str = "你好",
) -> dict[str, Any]:
    """发送一条判定请求以触发服务端懒加载模型（/health 不触发加载）。

    超时放宽到 ``timeout_s``（默认 180s，覆盖首次加载模型 + CUDA Graph 桶捕获）。
    返回服务端 JSON 响应；失败抛异常由调用方处理。
    """
    url = f"{endpoint.rstrip('/')}/v1/judge"
    payload = {
        "model": model,
        "messages": build_judge_messages(text, False),
        "label_tokens": dict(DEFAULT_JEV_LABEL_TOKENS),
        "temperature": 1.0,
    }
    with httpx.Client(trust_env=False, timeout=max(1.0, float(timeout_s))) as client:
        response = client.post(url, json=payload)
        response.raise_for_status()
        body = response.json()
    return body if isinstance(body, Mapping) else {}


def make_client(endpoint: str, model: str, timeout_ms: float) -> InterruptJevClient:
    """构造注入真实传输层的 ``InterruptJevClient``。"""
    cfg = InterruptJevConfig(
        endpoint=endpoint,
        model=model,
        timeout_ms=timeout_ms,
        label_tokens=dict(DEFAULT_JEV_LABEL_TOKENS),
    )

    def _call(messages: Any, label_tokens: Mapping[str, str]) -> Any:
        return call_voice_judge_tokens(
            messages,
            label_tokens,
            endpoint=endpoint,
            model=model,
            timeout_ms=timeout_ms,
        )

    return InterruptJevClient(_call, config=cfg)


async def collect_results(
    client: InterruptJevClient,
    sample_texts: Sequence[str],
    samples: int,
) -> list[dict[str, Any]]:
    """对每条样例调用 ``samples`` 次 ``evaluate`` 并收集 dict 结果。"""
    records: list[dict[str, Any]] = []
    for text in sample_texts:
        for index in range(samples):
            result = await client.evaluate(
                build_judge_messages(text, False),
                dict(DEFAULT_JEV_LABEL_TOKENS),
            )
            record = {
                "text": text,
                "index": index,
                "decision": result.decision,
                "raw_decision": result.raw_decision,
                "confidence": result.confidence,
                "elapsed_ms": result.elapsed_ms,
                "degraded": result.degraded,
                "degraded_reason": result.degraded_reason,
                "circuit_open": result.circuit_open,
                "probabilities": result.probabilities,
            }
            record["status"] = classify_result(record)
            records.append(record)
    return records


def run_long_check(
    endpoint: str,
    model: str,
    timeout_ms: float,
    *,
    min_chars: int = 1800,
) -> dict[str, Any]:
    """发送超长 prompt（>512 tokens）验证服务端 eager 回退仍返回 200 且概率合法。"""
    text = build_long_prompt_text(min_chars)
    url = f"{endpoint.rstrip('/')}/v1/judge"
    payload = {
        "model": model,
        "messages": build_judge_messages(text, False),
        "label_tokens": dict(DEFAULT_JEV_LABEL_TOKENS),
        "temperature": 1.0,
    }
    started = time.perf_counter()
    try:
        with httpx.Client(trust_env=False, timeout=max(1.0, timeout_ms / 1000.0)) as client:
            response = client.post(url, json=payload)
    except Exception as exc:  # noqa: BLE001 - 自检不允许未处理堆栈
        return {
            "ok": False,
            "error": f"长请求调用异常: {exc}",
            "prompt_chars": len(text),
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 3),
        }
    wall_ms = round((time.perf_counter() - started) * 1000.0, 3)
    if response.status_code != 200:
        return {
            "ok": False,
            "error": f"长请求返回非 200: {response.status_code}",
            "http_status": response.status_code,
            "prompt_chars": len(text),
            "elapsed_ms": wall_ms,
        }
    try:
        body = response.json()
    except ValueError as exc:
        return {
            "ok": False,
            "error": f"长请求响应不是合法 JSON: {exc}",
            "http_status": response.status_code,
            "prompt_chars": len(text),
            "elapsed_ms": wall_ms,
        }
    probabilities = body.get("probabilities") if isinstance(body, Mapping) else None
    valid, reason = _is_valid_probabilities(probabilities)
    return {
        "ok": bool(valid),
        "error": "" if valid else reason,
        "http_status": response.status_code,
        "prompt_chars": len(text),
        "elapsed_ms": wall_ms,
        "server_elapsed_ms": body.get("elapsed_ms") if isinstance(body, Mapping) else None,
        "probabilities": probabilities if isinstance(probabilities, Mapping) else None,
        "path_hint": "超长请求（>512 tokens）走 eager 回退路径",
    }


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CX-O 类 JEV 判定服务运维自检")
    parser.add_argument("--endpoint", default=DEFAULT_JEV_ENDPOINT, help="判定服务地址")
    parser.add_argument("--model", default="", help="模型名（透传给服务端，默认空）")
    parser.add_argument("--samples", type=int, default=DEFAULT_SAMPLES, help="每条样例调用次数（1~10）")
    parser.add_argument(
        "--timeout-ms",
        type=float,
        default=None,
        help=f"单次判定超时（毫秒；默认 GPU 用 {int(DEFAULT_TIMEOUT_MS)}，CPU 自动放宽到 {int(DEFAULT_TIMEOUT_MS_CPU)}）",
    )
    parser.add_argument("--long-check", action="store_true", help="追加 >512 tokens 长请求验证 eager 回退")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出报告")
    return parser


def _emit(report: dict[str, Any], json_output: bool) -> None:
    """输出报告：JSON 模式写纯 JSON 到 stdout，否则打印中文摘要。"""
    if json_output:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    health = report.get("health") or {}
    print("=== JEV 自检报告 ===")
    print(f"服务地址: {report.get('endpoint')}")
    if health:
        print(
            "健康状态: status={} loaded={} device={} cuda_graph={}".format(
                health.get("status"), health.get("loaded"), health.get("device"), health.get("cuda_graph")
            )
        )
    summary = report.get("summary") or {}
    print(
        "汇总: total={} ok={} degraded={} P50={}ms P95={}ms".format(
            summary.get("total"),
            summary.get("ok"),
            summary.get("degraded"),
            summary.get("p50_ms"),
            summary.get("p95_ms"),
        )
    )
    for item in report.get("results") or []:
        print(
            "  - [{}] decision={} raw={} conf={:.4f} elapsed={:.2f}ms status={} reason={}".format(
                item.get("text"),
                item.get("decision"),
                item.get("raw_decision"),
                float(item.get("confidence") or 0.0),
                float(item.get("elapsed_ms") or 0.0),
                item.get("status"),
                item.get("degraded_reason") or "-",
            )
        )
    for sample in summary.get("per_sample") or []:
        print(f"  样例平均概率[{sample.get('text')}]: {sample.get('avg_probabilities')}")
    long_check = report.get("long_check")
    if long_check is not None:
        print(
            "长请求检查: ok={} elapsed={}ms prob_sum={} err={}".format(
                long_check.get("ok"),
                long_check.get("elapsed_ms"),
                (
                    round(math.fsum(long_check["probabilities"].values()), 6)
                    if isinstance(long_check.get("probabilities"), Mapping)
                    else None
                ),
                long_check.get("error") or "-",
            )
        )
    print(f"结论: {'PASS' if report.get('ok') else 'FAIL'} (exit={report.get('exit_code')})")


def main(argv: Optional[Sequence[str]] = None) -> int:
    """自检 CLI 入口，返回退出码（0=全部通过，1=失败/降级）。"""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if not 1 <= args.samples <= 10:
        parser.error("--samples 必须在 1~10 之间")
    if args.timeout_ms is not None and (not (args.timeout_ms > 0) or not math.isfinite(args.timeout_ms)):
        parser.error("--timeout-ms 必须为正数")
    endpoint = str(args.endpoint).strip().rstrip("/") or DEFAULT_JEV_ENDPOINT

    _ensure_utf8_stdio()
    setup_logging(to_stderr=True)
    report: dict[str, Any] = {
        "endpoint": endpoint,
        "model": args.model,
        "samples": args.samples,
        "timeout_ms": args.timeout_ms,
        "health": None,
        "summary": None,
        "results": [],
        "long_check": None,
        "ok": False,
        "exit_code": 1,
    }

    # 1) 健康检查
    try:
        health = fetch_health(endpoint)
    except Exception as exc:  # noqa: BLE001 - 自检不允许未处理堆栈
        logger.error("健康检查失败（%s/health 不可达）: %s", endpoint, exc)
        report["error"] = f"健康检查请求失败: {exc}"
        _emit(report, args.json)
        return 1
    report["health"] = health if isinstance(health, Mapping) else {"raw": health}
    health_ok, health_msg = check_health_payload(health)
    if not health_ok and isinstance(health, Mapping) and "loaded" in health and health.get("loaded") is not True:
        # 服务已就绪但模型懒加载未触发：发一条预热请求触发加载后复查 health
        logger.info("服务模型尚未加载，发送预热请求触发加载（最长等待 %.0fs）", WARMUP_TIMEOUT_S)
        try:
            warmup_body = warmup_service(endpoint, args.model)
            logger.info("预热完成: elapsed_ms=%s", warmup_body.get("elapsed_ms"))
        except Exception as exc:  # noqa: BLE001 - 自检不允许未处理堆栈
            logger.error("预热请求失败: %s", exc)
            report["error"] = f"预热请求失败（触发模型加载）: {exc}"
            _emit(report, args.json)
            return 1
        try:
            health = fetch_health(endpoint)
        except Exception as exc:  # noqa: BLE001
            logger.error("预热后健康检查失败: %s", exc)
            report["error"] = f"预热后健康检查失败: {exc}"
            _emit(report, args.json)
            return 1
        report["health"] = health if isinstance(health, Mapping) else {"raw": health}
        health_ok, health_msg = check_health_payload(health)
    if not health_ok:
        logger.error("健康检查未通过: %s", health_msg)
        report["error"] = health_msg
        _emit(report, args.json)
        return 1
    logger.info(
        "健康检查通过: status=%s loaded=%s device=%s cuda_graph=%s",
        health.get("status"),
        health.get("loaded"),
        health.get("device"),
        health.get("cuda_graph"),
    )

    # 未显式指定 --timeout-ms 时按设备选择默认：GPU 用 2000ms；CPU-only 自动放宽并提示
    timeout_ms = args.timeout_ms
    if timeout_ms is None:
        if str(health.get("device", "")).lower() == "cpu":
            timeout_ms = DEFAULT_TIMEOUT_MS_CPU
            logger.warning(
                "服务运行在 CPU（非 cuda），单次前向为秒级，已自动将单次判定超时放宽到 %.0fms；"
                "如需 GPU 加速请使用含 CUDA torch 的解释器启动服务",
                timeout_ms,
            )
        else:
            timeout_ms = DEFAULT_TIMEOUT_MS
    report["timeout_ms"] = timeout_ms

    # 2) 样例判定
    client = make_client(endpoint, args.model, timeout_ms)

    async def _collect_all() -> list[dict[str, Any]]:
        # 预热传输层共享 HTTP 客户端（首次构造可能耗时数秒）后再开始计时采样，
        # 避免该开销吞掉单次 timeout_ms 造成伪超时降级；注入假 client 的离线单测跳过
        if isinstance(client, InterruptJevClient):
            try:
                from server.services.interrupt_jev_transport import prewarm_jev_transport

                if prewarm_jev_transport():
                    logger.info("传输层共享 HTTP 客户端预热完成")
            except Exception as exc:  # noqa: BLE001 - 预热失败不影响后续采样
                logger.warning("传输层共享 HTTP 客户端预热失败: %s", exc)
        return await collect_results(client, SAMPLE_TEXTS, args.samples)

    records = asyncio.run(_collect_all())
    summary = summarize_results(records)
    report["results"] = records
    report["summary"] = summary
    for record in records:
        if record["status"] != "ok":
            logger.error(
                "判定异常: text=%s decision=%s degraded=%s reason=%s",
                record["text"],
                record["decision"],
                record["degraded"],
                record["degraded_reason"],
            )

    all_ok = summary["total"] > 0 and summary["degraded"] == 0 and summary["ok"] == summary["total"]
    logger.info(
        "样例判定汇总: total=%d ok=%d degraded=%d P50=%s P95=%s",
        summary["total"],
        summary["ok"],
        summary["degraded"],
        summary["p50_ms"],
        summary["p95_ms"],
    )

    # 3) 超长请求检查（可选）
    long_ok = True
    if args.long_check:
        long_result = run_long_check(endpoint, args.model, timeout_ms)
        report["long_check"] = long_result
        long_ok = bool(long_result.get("ok"))
        if long_ok:
            logger.info(
                "长请求检查通过: chars=%s elapsed=%sms server_elapsed=%sms",
                long_result.get("prompt_chars"),
                long_result.get("elapsed_ms"),
                long_result.get("server_elapsed_ms"),
            )
        else:
            logger.error("长请求检查失败: %s", long_result.get("error"))

    exit_code = 0 if (all_ok and long_ok) else 1
    report["ok"] = exit_code == 0
    report["exit_code"] = exit_code
    _emit(report, args.json)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
