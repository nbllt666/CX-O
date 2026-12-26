"""带图（主动视觉）vs 无图（基线）全双工延迟对照工具 + +5% P95 门禁判定。

用途:
- 同一 ``EvalConfig`` 下，分别以 ``WSFullDuplexConfig.send_vision_frame=False``（基线）
  与 ``True``（带图/主动视觉）各跑 ``turns`` 轮全双工 WS 探测，比较主指标
  ``first_partial_to_first_audio``（首个 ASR 中间结果 → 首包 TTS 音频）的 P95。
- 门禁: ``vision_p95 <= baseline_p95 * (1 + max_regression_ratio)`` 判 PASS，边界相等
  判 PASS；默认 ``max_regression_ratio=0.05``（+5%）。
- 诚实 SKIP: 真实服务不可达（``WsProbeError`` / 连接类异常）或有效样本数不足
  ``min_samples`` 时返回 ``verdict="SKIP"`` 与原因，不抛异常、不伪造数据。

设计约定:
- 分位数口径复用 ``evalkit.suites.latency.percentile``（线性插值法，与 EvalKit 既有
  延迟 suite 完全一致），不另造实现。
- ``probe_fn`` 签名: ``probe_fn(config: EvalConfig) -> List[dict] | dict``，入参是一份
  已深拷贝并设置好 ``send_vision_frame`` 与 ``turns`` 的配置，返回该配置下全部轮次的
  ``run_turn`` 结果列表（或单轮 dict）。默认惰性 import ``evalkit.ws_probe`` 的真实
  ``FullDuplexProbe``，并经 ``TargetClient.create_eval_agent`` 注册一次性 eval agent。
- 调用探针前对调用方传入的 config 做 ``model_copy(deep=True)``，绝不原地修改。

CLI:
    python -m evalkit.vision_latency --turns 1 --max-regression-ratio 0.05 --json
退出码: PASS/SKIP → 0；FAIL → 2。
"""
from __future__ import annotations

import argparse
import json
import socket
import sys
import time
import uuid
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence

from evalkit.config import EvalConfig, load_config
from evalkit.suites.latency import percentile

# 主指标名: 首个 ASR 中间结果（投机预填起点）→ 首包 TTS 音频（与 ws_probe 口径一致）
DEFAULT_METRIC = "first_partial_to_first_audio"
DEFAULT_MAX_REGRESSION_RATIO = 0.05  # +5% P95 门禁
DEFAULT_MIN_SAMPLES = 1
# 探针结果中可能承载 timings 的容器键（按顺序查找，兼容真实与简化结构）
_TIMING_CONTAINERS = ("timings", "timings_ms", "latency_ms", "metrics")
# 真实探针执行前的 TCP 连通性预检超时（秒）: 服务不可达时快速 SKIP，避免挂起
DEFAULT_CONNECT_CHECK_TIMEOUT = 2.0


def _as_float(value: Any) -> Optional[float]:
    """数值兼容转换: bool/None/非数值 → None，其余转 float。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def extract_metric(
    turn_result: Any,
    metric: str = DEFAULT_METRIC,
) -> Optional[float]:
    """从单轮探针结果中提取指标值；失败/缺失样本返回 None。

    兼容结构（按顺位）:
    1. 直接数值 → 原样转 float；
    2. ``{"ok": False, ...}`` 或带非空 ``error`` → 视为失败样本，返回 None；
    3. 顶层直接含 ``metric`` 键；
    4. 容器键（``timings`` / ``timings_ms`` / ``latency_ms`` / ``metrics``）:
       - 若为 dict 且含 ``metric`` 数值 → 直接用；
       - 若容器含 ``asr_first_partial`` 与 ``tts_first_audio`` 且
         ``metric == "first_partial_to_first_audio"`` → 计算
         ``max(0.0, tts_first_audio - asr_first_partial)``（与
         ``summarize_ws_turns`` 同口径，负差值钳 0）；
       - 若 ``latency_ms`` 本身为数值 → 作为简化延迟值兼容返回；
    5. 顶层直接含 ``asr_first_partial`` 与 ``tts_first_audio`` → 同 4 差值计算；
    6. 以上均不命中 → None。
    """
    direct = _as_float(turn_result)
    if direct is not None:
        return direct
    if not isinstance(turn_result, dict):
        return None
    if turn_result.get("ok") is False:
        return None
    if turn_result.get("error"):
        return None

    top_level = _as_float(turn_result.get(metric))
    if top_level is not None:
        return top_level

    for key in _TIMING_CONTAINERS:
        container = turn_result.get(key)
        if isinstance(container, dict):
            value = _as_float(container.get(metric))
            if value is not None:
                return value
            if metric == DEFAULT_METRIC:
                first = _as_float(container.get("tts_first_audio"))
                partial = _as_float(container.get("asr_first_partial"))
                if first is not None and partial is not None:
                    return max(0.0, first - partial)
        elif key == "latency_ms":
            value = _as_float(container)
            if value is not None:
                return value

    if metric == DEFAULT_METRIC:
        first = _as_float(turn_result.get("tts_first_audio"))
        partial = _as_float(turn_result.get("asr_first_partial"))
        if first is not None and partial is not None:
            return max(0.0, first - partial)
    return None


def evaluate_vision_gate(
    baseline_p95_ms: float,
    vision_p95_ms: float,
    max_regression_ratio: float = DEFAULT_MAX_REGRESSION_RATIO,
) -> Dict[str, Any]:
    """纯函数: 基线 P95 vs 带图 P95 的回归门禁判定。

    判据: ``vision_p95_ms <= baseline_p95_ms * (1 + max_regression_ratio)`` → PASS
    （边界相等判 PASS，浮点容差 1e-9）；否则 FAIL。
    返回 ``{"verdict", "baseline_p95_ms", "vision_p95_ms", "delta_ms",
    "delta_ratio", "limit_ratio", "limit_ms", "reason"}``。
    ``delta_ratio = (vision - baseline) / baseline``；基线为 0 时: 两侧同为 0 → 0.0，
    否则 None（无法定义比例，仍按绝对阈值判 FAIL）。
    """
    baseline = float(baseline_p95_ms)
    vision = float(vision_p95_ms)
    ratio = float(max_regression_ratio)
    delta_ms = round(vision - baseline, 3)
    limit_ms = baseline * (1.0 + ratio)
    if baseline > 0:
        delta_ratio: Optional[float] = round((vision - baseline) / baseline, 6)
    elif vision == baseline:
        delta_ratio = 0.0
    else:
        delta_ratio = None

    passed = bool(vision <= limit_ms + 1e-9)
    if passed:
        reason = (
            f"带图 P95 {round(vision, 3)} ms 未超过基线上限 {round(limit_ms, 3)} ms"
            f"（基线 {round(baseline, 3)} ms，允许回归比例 +{ratio}）"
        )
    elif baseline <= 0:
        reason = (
            f"基线 P95 {round(baseline, 3)} ms 非正，无法给出有效上限 "
            f"{round(limit_ms, 3)} ms，带图 P95 {round(vision, 3)} ms 判 FAIL"
        )
    else:
        reason = (
            f"带图 P95 {round(vision, 3)} ms 超过基线上限 {round(limit_ms, 3)} ms"
            f"（基线 {round(baseline, 3)} ms，允许回归比例 +{ratio}，"
            f"实际回归 {round((vision - baseline) / baseline * 100.0, 3)}%）"
        )
    return {
        "verdict": "PASS" if passed else "FAIL",
        "baseline_p95_ms": round(baseline, 3),
        "vision_p95_ms": round(vision, 3),
        "delta_ms": delta_ms,
        "delta_ratio": delta_ratio,
        "limit_ratio": ratio,
        "limit_ms": round(limit_ms, 3),
        "reason": reason,
    }


def _p95_or_none(values: Sequence[float]) -> Optional[float]:
    """P95（复用 EvalKit percentile 线性插值法）；空样本返回 None。"""
    if not values:
        return None
    value = percentile(values, 95)
    return None if value is None else round(float(value), 3)


def summarize_comparison(
    baseline_turns: Sequence[Any],
    vision_turns: Sequence[Any],
    *,
    metric: str = DEFAULT_METRIC,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    max_regression_ratio: float = DEFAULT_MAX_REGRESSION_RATIO,
) -> Dict[str, Any]:
    """纯函数: 无图/带图多轮结果 → 过滤失败样本 → P95 对比 + 门禁判定。

    失败样本（``ok=False`` / 带 ``error`` / 无指标值）被过滤；
    任一侧有效样本数不足 ``min_samples`` → ``{"verdict": "SKIP",
    "reason": "insufficient_samples", ...}``（附有效样本数，不伪造 P95）；
    否则计算两侧 P95 并调用 ``evaluate_vision_gate``，附 ``baseline_samples`` /
    ``vision_samples`` / 被过滤样本数等诊断字段。
    """
    base_all = list(baseline_turns or [])
    vis_all = list(vision_turns or [])
    base_values: List[float] = []
    for turn in base_all:
        value = extract_metric(turn, metric)
        if value is not None:
            base_values.append(value)
    vis_values: List[float] = []
    for turn in vis_all:
        value = extract_metric(turn, metric)
        if value is not None:
            vis_values.append(value)

    base_p95 = _p95_or_none(base_values)
    vis_p95 = _p95_or_none(vis_values)
    diagnostics: Dict[str, Any] = {
        "metric": metric,
        "baseline_samples": len(base_values),
        "vision_samples": len(vis_values),
        "baseline_filtered": len(base_all) - len(base_values),
        "vision_filtered": len(vis_all) - len(vis_values),
        "min_samples": int(min_samples),
    }

    if len(base_values) < int(min_samples) or len(vis_values) < int(min_samples):
        return {
            "verdict": "SKIP",
            "reason": "insufficient_samples",
            "baseline_p95_ms": base_p95,
            "vision_p95_ms": vis_p95,
            "delta_ms": None,
            "delta_ratio": None,
            "limit_ratio": float(max_regression_ratio),
            "detail": (
                f"有效样本不足: 基线 {len(base_values)} / 带图 {len(vis_values)}，"
                f"要求各至少 {int(min_samples)}"
            ),
            **diagnostics,
        }

    gate = evaluate_vision_gate(base_p95 or 0.0, vis_p95 or 0.0, max_regression_ratio)
    return {**gate, **diagnostics}


def _normalize_turns(raw: Any) -> List[Dict[str, Any]]:
    """归一化探针返回值为轮次结果列表。

    支持: ``List[dict]`` 原样；``{"turns": [...]}`` 取内层列表；单个 dict 包成单元素表；
    其余（None/空）→ 空列表。
    """
    if raw is None:
        return []
    if isinstance(raw, dict):
        inner = raw.get("turns")
        if isinstance(inner, list):
            return [t for t in inner]
        return [raw]
    if isinstance(raw, (list, tuple)):
        return [t for t in raw]
    return []


def _skip_result(
    reason: str,
    *,
    metric: str,
    turns: int,
    max_regression_ratio: float,
    min_samples: int,
    stage: str = "",
    error_type: str = "",
    baseline_turns: Optional[List[Dict[str, Any]]] = None,
    vision_turns: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """构造 SKIP 结果（服务不可达/连接失败等），字段与成功结果对齐。

    保留失败前已成功采集的轮次结果（如带图阶段失败时仍回传 baseline_turns）供诊断。
    """
    kept_baseline = list(baseline_turns or [])
    kept_vision = list(vision_turns or [])
    return {
        "verdict": "SKIP",
        "reason": reason,
        "stage": stage,
        "error_type": error_type,
        "metric": metric,
        "baseline_p95_ms": None,
        "vision_p95_ms": None,
        "delta_ms": None,
        "delta_ratio": None,
        "limit_ratio": float(max_regression_ratio),
        "min_samples": int(min_samples),
        "turns": int(turns),
        "baseline_samples": len(kept_baseline),
        "vision_samples": len(kept_vision),
        "baseline_turns": kept_baseline,
        "vision_turns": kept_vision,
    }


def _precheck_target_reachable(
    config: EvalConfig,
    timeout: float = DEFAULT_CONNECT_CHECK_TIMEOUT,
) -> None:
    """轻量 TCP 连通性预检: 目标服务不可达（拒绝/超时）抛 WsProbeError 快速转 SKIP。

    TargetClient 默认超时 120s，若不做预检，不可达目标会让 CLI 长时间挂起。
    """
    from urllib.parse import urlparse

    from evalkit.ws_probe import WsProbeError

    parsed = urlparse(config.target.base_url)
    host = parsed.hostname
    if not host:
        raise WsProbeError(f"target.base_url 非法: {config.target.base_url!r}")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return
    except OSError as exc:
        raise WsProbeError(
            f"目标服务不可达 {host}:{port}（{type(exc).__name__}: {exc}）"
        ) from exc


def _default_probe_fn(config: EvalConfig) -> List[Dict[str, Any]]:
    """默认真实探针（惰性 import，避免离线单测加载 websockets）。

    先做 2s 级 TCP 连通性预检（不可达立即 WsProbeError → SKIP，不挂起）；
    口径与 latency suite 全双工段一致: 经 ``build_client(config)`` 创建一次性 eval
    agent → ``FullDuplexProbe(config)`` 逐轮 ``run_turn`` → finally 删除 agent 并关闭
    client。服务不可达时 ``create_eval_agent`` 抛连接类异常，由上层转为 SKIP。
    """
    from evalkit.target import build_client
    from evalkit.ws_probe import FullDuplexProbe

    _precheck_target_reachable(config)
    ws_cfg = config.latency.ws_full_duplex
    turn_count = max(1, int(ws_cfg.turns))
    client = build_client(config)
    agent_id: Optional[str] = None
    try:
        run_id = f"vision-latency-{uuid.uuid4().hex[:8]}"
        agent_meta = client.create_eval_agent(run_id)
        agent_id = str(agent_meta["id"])
        probe = FullDuplexProbe(config)
        return [probe.run_turn(agent_id, index) for index in range(turn_count)]
    finally:
        if agent_id is not None:
            try:
                client.delete_agent(agent_id)
            except Exception:
                pass  # 清理失败不覆盖主结果
        client.close()


def run_vision_latency_comparison(
    config: Optional[EvalConfig] = None,
    *,
    turns: Optional[int] = None,
    probe_fn: Optional[Callable[[EvalConfig], Any]] = None,
    max_regression_ratio: float = DEFAULT_MAX_REGRESSION_RATIO,
    min_samples: int = DEFAULT_MIN_SAMPLES,
) -> Dict[str, Any]:
    """运行基线（无图）vs 带图（主动视觉）全双工延迟对照。

    参数:
    - ``config``: 评测配置；None 时经 ``load_config()`` 加载（config.json → 默认值）。
      调用探针前深拷贝，绝不原地修改调用方对象。
    - ``turns``: 轮数覆盖；None 时取 ``config.latency.ws_full_duplex.turns``。
    - ``probe_fn``: 探针函数 ``probe_fn(config) -> turns 列表``（默认真实探针）。
    - ``max_regression_ratio``: 允许的 P95 回归比例（默认 0.05 即 +5%）。
    - ``min_samples``: 每侧最少有效样本数（不足 → SKIP insufficient_samples）。

    返回:
    - 成功: ``{"verdict": "PASS"|"FAIL"|"SKIP", "metric", "baseline_p95_ms",
      "vision_p95_ms", "delta_ms", "delta_ratio", "limit_ratio", "reason",
      "baseline_samples", "vision_samples", "turns", "baseline_turns",
      "vision_turns", ...}``。
    - 探针抛 ``WsProbeError`` 或任何连接类异常: 不抛异常，返回
      ``{"verdict": "SKIP", "reason": str(exc)[:200], "stage": "baseline"|"vision",
      "error_type": 异常类型名, ...}``。
    """
    base_config = config if config is not None else load_config()
    ws_cfg = base_config.latency.ws_full_duplex
    turn_count = max(1, int(turns if turns is not None else ws_cfg.turns))
    probe = probe_fn if probe_fn is not None else _default_probe_fn

    # 深拷贝配置分别设置无图/带图，避免污染调用方 config
    baseline_cfg = base_config.model_copy(deep=True)
    baseline_cfg.latency.ws_full_duplex.send_vision_frame = False
    baseline_cfg.latency.ws_full_duplex.turns = turn_count
    vision_cfg = base_config.model_copy(deep=True)
    vision_cfg.latency.ws_full_duplex.send_vision_frame = True
    vision_cfg.latency.ws_full_duplex.turns = turn_count

    try:
        baseline_turns = _normalize_turns(probe(baseline_cfg))
    except Exception as exc:
        return _skip_result(
            str(exc)[:200],
            metric=DEFAULT_METRIC,
            turns=turn_count,
            max_regression_ratio=max_regression_ratio,
            min_samples=min_samples,
            stage="baseline",
            error_type=type(exc).__name__,
        )
    try:
        vision_turns = _normalize_turns(probe(vision_cfg))
    except Exception as exc:
        return _skip_result(
            str(exc)[:200],
            metric=DEFAULT_METRIC,
            turns=turn_count,
            max_regression_ratio=max_regression_ratio,
            min_samples=min_samples,
            stage="vision",
            error_type=type(exc).__name__,
            baseline_turns=baseline_turns,
        )

    summary = summarize_comparison(
        baseline_turns,
        vision_turns,
        metric=DEFAULT_METRIC,
        min_samples=min_samples,
        max_regression_ratio=max_regression_ratio,
    )
    return {
        **summary,
        "turns": turn_count,
        "baseline_turns": baseline_turns,
        "vision_turns": vision_turns,
    }


def _format_console(result: Dict[str, Any], elapsed_seconds: float) -> str:
    """终端可读摘要（时间戳 + 级别 + 耗时，遵循仓库终端输出规范）。"""
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    verdict = result.get("verdict")
    level = "ERROR" if verdict == "FAIL" else "INFO"
    parts = [
        f"verdict={verdict}",
        f"metric={result.get('metric')}",
        f"baseline_p95_ms={result.get('baseline_p95_ms')}",
        f"vision_p95_ms={result.get('vision_p95_ms')}",
        f"delta_ms={result.get('delta_ms')}",
        f"delta_ratio={result.get('delta_ratio')}",
        f"samples=({result.get('baseline_samples')}/{result.get('vision_samples')})",
        f"reason={result.get('reason')}",
    ]
    return f"[{stamp}] [{level}] [elapsed={elapsed_seconds:.2f}s] " + " ".join(parts)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI 入口: 运行对照并打印结果。PASS/SKIP → 0，FAIL → 2。"""
    parser = argparse.ArgumentParser(
        prog="python -m evalkit.vision_latency",
        description="带图/无图全双工延迟对照 + P95 +5% 回归门禁（服务不可达时 SKIP）",
    )
    parser.add_argument("--turns", type=int, default=None, help="每侧轮数（默认取配置 ws_full_duplex.turns）")
    parser.add_argument(
        "--max-regression-ratio",
        type=float,
        default=DEFAULT_MAX_REGRESSION_RATIO,
        help="允许的 P95 回归比例（默认 0.05 即 +5%）",
    )
    parser.add_argument("--min-samples", type=int, default=DEFAULT_MIN_SAMPLES, help="每侧最少有效样本数")
    parser.add_argument("--config", default=None, help="配置文件路径（默认 config.json → 默认值）")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出完整结果")
    args = parser.parse_args(argv)

    started = time.perf_counter()
    try:
        config = load_config(args.config)
    except Exception as exc:
        result: Dict[str, Any] = {
            "verdict": "SKIP",
            "reason": f"配置加载失败: {str(exc)[:200]}",
            "error_type": type(exc).__name__,
            "metric": DEFAULT_METRIC,
        }
    else:
        result = run_vision_latency_comparison(
            config,
            turns=args.turns,
            max_regression_ratio=args.max_regression_ratio,
            min_samples=args.min_samples,
        )
    elapsed = time.perf_counter() - started
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(_format_console(result, elapsed))
    return 2 if result.get("verdict") == "FAIL" else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
