"""带图/无图全双工延迟对照工具单测（全离线，禁真实网络）。

覆盖:
- percentile 复用口径（单样本/多样本/已排序/乱序/空集）
- extract_metric: 真实 ws_probe 轮次结构、简化结构、直接数值、失败/缺失过滤
- evaluate_vision_gate: +5% 内 PASS、恰好 +5% 边界 PASS、超过 FAIL、delta_ratio 正确
- summarize_comparison: PASS/FAIL、失败样本过滤、样本不足 SKIP(insufficient_samples)、
  零基线/空列表不崩溃
- run_vision_latency_comparison: 注入假探针断言调用参数（无图/带图各一次、turns 覆盖、
  原 config 未被修改）、PASS/FAIL 判定、WsProbeError/连接异常 → SKIP 不抛异常
- CLI main: --json 输出与退出码（PASS/SKIP → 0，FAIL → 2）
"""
from __future__ import annotations

import json
from typing import Any, Callable, Dict, List

import pytest

from evalkit import vision_latency as vl
from evalkit.config import EvalConfig
from evalkit.ws_probe import WsProbeError


# ---------------------------------------------------------------------------
# 测试数据构造
# ---------------------------------------------------------------------------
def _ws_turn(index: int, partial_ms: float, first_ms: float, **extra: Any) -> Dict[str, Any]:
    """构造 ws_probe.run_turn 形态的轮次结果（timings: asr_first_partial / tts_first_audio）。"""
    timings: Dict[str, Any] = {"asr_first_partial": partial_ms, "tts_first_audio": first_ms}
    timings.update(extra)
    return {
        "turn_index": index,
        "timings": timings,
        "timeout": False,
        "error": None,
        "asr_text": "你好",
        "speech_end_offset_ms": 800.0,
    }


def _turn_with_metric(index: int, value_ms: float) -> Dict[str, Any]:
    """构造主指标 = value_ms 的 ws_probe 轮次（partial=1000，首包=1000+value）。"""
    return _ws_turn(index, 1000.0, 1000.0 + value_ms)


def _config(turns: int = 2, send_vision_frame: bool = False) -> EvalConfig:
    return EvalConfig.model_validate(
        {"latency": {"ws_full_duplex": {"turns": turns, "send_vision_frame": send_vision_frame}}}
    )


class _RecordingProbe:
    """记录调用参数的假探针: handler(config) -> 轮次列表或抛异常。"""

    def __init__(self, handler: Callable[[EvalConfig], Any]):
        self._handler = handler
        self.calls: List[Dict[str, Any]] = []

    def __call__(self, config: EvalConfig) -> Any:
        ws = config.latency.ws_full_duplex
        self.calls.append(
            {"send_vision_frame": ws.send_vision_frame, "turns": ws.turns, "config": config}
        )
        return self._handler(config)


# ---------------------------------------------------------------------------
# percentile / extract_metric
# ---------------------------------------------------------------------------
def test_percentile_reused_matches_evalkit():
    """P95 口径复用 suites.latency.percentile（线性插值法）。"""
    assert vl.percentile([7.0], 95) == pytest.approx(7.0)  # 单样本
    assert vl.percentile([], 95) is None  # 空集
    assert vl.percentile([10.0, 20.0, 30.0, 40.0, 50.0], 95) == pytest.approx(48.0)  # 已排序
    assert vl.percentile([30.0, 10.0, 50.0, 20.0, 40.0], 95) == pytest.approx(48.0)  # 乱序先排序
    assert vl.percentile([100.0, 200.0], 95) == pytest.approx(195.0)  # 两样本插值


def test_extract_metric_ws_probe_structure():
    turn = _ws_turn(0, 500.0, 1100.0)
    assert vl.extract_metric(turn) == pytest.approx(600.0)
    # 负差值钳 0（投机预填下首包早于中间结果，与 summarize_ws_turns 同口径）
    assert vl.extract_metric(_ws_turn(0, 2000.0, 1500.0)) == pytest.approx(0.0)


def test_extract_metric_compat_shapes():
    assert vl.extract_metric(123.4) == pytest.approx(123.4)  # 直接数值
    assert vl.extract_metric({"ok": True, "latency_ms": {"first_partial_to_first_audio": 321.0}}) == pytest.approx(321.0)
    assert vl.extract_metric({"ok": True, "timings_ms": {"first_partial_to_first_audio": 222.0}}) == pytest.approx(222.0)
    assert vl.extract_metric({"latency_ms": 99.0}) == pytest.approx(99.0)  # 简化延迟数值
    assert vl.extract_metric({"first_partial_to_first_audio": 45.0}) == pytest.approx(45.0)
    # 自定义指标名: 仅在命中同名键时返回
    turn = _ws_turn(0, 500.0, 1100.0, stream_to_first_audio=1100.0)
    assert vl.extract_metric(turn, "stream_to_first_audio") == pytest.approx(1100.0)
    assert vl.extract_metric(turn, "not_exist_metric") is None


def test_extract_metric_filters_failed_and_missing():
    valid = {"timings": {"asr_first_partial": 100.0, "tts_first_audio": 300.0}}
    assert vl.extract_metric({"ok": False, **valid}) is None  # ok=False
    assert vl.extract_metric({"error": "WS 连接失败", **valid}) is None  # 带 error
    assert vl.extract_metric({"timings": {}}) is None  # 无指标
    assert vl.extract_metric({}) is None
    assert vl.extract_metric(None) is None
    assert vl.extract_metric("not-a-dict") is None
    assert vl.extract_metric({"timings": {"asr_first_partial": 100.0}}) is None  # 缺首包


# ---------------------------------------------------------------------------
# evaluate_vision_gate
# ---------------------------------------------------------------------------
def test_gate_pass_within_five_percent():
    result = vl.evaluate_vision_gate(1000.0, 1040.0, max_regression_ratio=0.05)
    assert result["verdict"] == "PASS"
    assert result["baseline_p95_ms"] == pytest.approx(1000.0)
    assert result["vision_p95_ms"] == pytest.approx(1040.0)
    assert result["delta_ms"] == pytest.approx(40.0)
    assert result["delta_ratio"] == pytest.approx(0.04)
    assert result["limit_ratio"] == pytest.approx(0.05)
    assert isinstance(result["reason"], str) and result["reason"]


def test_gate_boundary_exact_five_percent_is_pass():
    result = vl.evaluate_vision_gate(200.0, 210.0, max_regression_ratio=0.05)
    assert result["verdict"] == "PASS"  # 恰好 +5% 判 PASS
    assert result["delta_ms"] == pytest.approx(10.0)
    assert result["delta_ratio"] == pytest.approx(0.05)
    # 改进（负回归）同样 PASS
    improved = vl.evaluate_vision_gate(200.0, 150.0, max_regression_ratio=0.05)
    assert improved["verdict"] == "PASS"
    assert improved["delta_ratio"] == pytest.approx(-0.25)


def test_gate_fail_above_five_percent():
    result = vl.evaluate_vision_gate(200.0, 210.01, max_regression_ratio=0.05)
    assert result["verdict"] == "FAIL"
    assert result["delta_ms"] == pytest.approx(10.01)
    assert result["delta_ratio"] == pytest.approx(0.05005)
    assert "超过" in result["reason"]


def test_gate_zero_and_negative_baseline():
    # 零基线: 两侧均为 0 → PASS，delta_ratio 0.0
    zero_pass = vl.evaluate_vision_gate(0.0, 0.0)
    assert zero_pass["verdict"] == "PASS"
    assert zero_pass["delta_ratio"] == 0.0
    # 零基线: 带图 > 0 → 无法定义比例（None）且判 FAIL
    zero_fail = vl.evaluate_vision_gate(0.0, 12.0)
    assert zero_fail["verdict"] == "FAIL"
    assert zero_fail["delta_ratio"] is None


# ---------------------------------------------------------------------------
# summarize_comparison
# ---------------------------------------------------------------------------
def test_summarize_comparison_pass():
    baseline = [_turn_with_metric(0, 400.0), _turn_with_metric(1, 500.0), _turn_with_metric(2, 600.0)]
    vision = [_turn_with_metric(0, 400.0), _turn_with_metric(1, 500.0), _turn_with_metric(2, 610.0)]
    result = vl.summarize_comparison(baseline, vision)
    # 基线 P95=590，带图 P95=599 ≤ 590*1.05=619.5 → PASS
    assert result["verdict"] == "PASS"
    assert result["metric"] == "first_partial_to_first_audio"
    assert result["baseline_p95_ms"] == pytest.approx(590.0)
    assert result["vision_p95_ms"] == pytest.approx(599.0)
    assert result["delta_ms"] == pytest.approx(9.0)
    assert result["delta_ratio"] == pytest.approx(9.0 / 590.0, abs=1e-6)
    assert result["baseline_samples"] == 3
    assert result["vision_samples"] == 3
    assert result["baseline_filtered"] == 0 and result["vision_filtered"] == 0


def test_summarize_comparison_fail():
    baseline = [_turn_with_metric(i, 100.0) for i in range(3)]
    vision = [_turn_with_metric(i, 200.0) for i in range(3)]
    result = vl.summarize_comparison(baseline, vision)
    assert result["verdict"] == "FAIL"
    assert result["baseline_p95_ms"] == pytest.approx(100.0)
    assert result["vision_p95_ms"] == pytest.approx(200.0)
    assert result["delta_ratio"] == pytest.approx(1.0)
    assert result["limit_ratio"] == pytest.approx(0.05)


def test_summarize_comparison_filters_failed_samples():
    baseline = [
        _turn_with_metric(0, 100.0),
        _turn_with_metric(1, 100.0),
        {"turn_index": 2, "timings": {}, "timeout": True, "error": None},  # 无指标
        {"turn_index": 3, "timings": {}, "timeout": False, "error": "boom"},  # 错误轮次
        {"ok": False, "timings": {"asr_first_partial": 0.0, "tts_first_audio": 9999.0}},  # ok=False
    ]
    vision = [
        _turn_with_metric(0, 105.0),
        _turn_with_metric(1, 105.0),
        {"error": "WS 连接失败", "timings": {"asr_first_partial": 0.0, "tts_first_audio": 9999.0}},
    ]
    result = vl.summarize_comparison(baseline, vision)
    assert result["verdict"] == "PASS"  # 105 ≤ 100*1.05
    assert result["baseline_samples"] == 2
    assert result["vision_samples"] == 2
    assert result["baseline_filtered"] == 3
    assert result["vision_filtered"] == 1
    assert result["baseline_p95_ms"] == pytest.approx(100.0)
    assert result["vision_p95_ms"] == pytest.approx(105.0)


def test_summarize_comparison_insufficient_samples_skip():
    baseline = [_turn_with_metric(0, 100.0), {"error": "boom", "timings": {}}]
    vision = [{"error": "boom", "timings": {}}]
    result = vl.summarize_comparison(baseline, vision, min_samples=1)
    assert result["verdict"] == "SKIP"
    assert result["reason"] == "insufficient_samples"
    assert result["baseline_samples"] == 1
    assert result["vision_samples"] == 0
    assert result["vision_p95_ms"] is None
    assert "detail" in result

    # min_samples=2 时一侧只有 1 个有效样本 → SKIP
    baseline2 = [_turn_with_metric(0, 100.0), _turn_with_metric(1, 110.0)]
    vision2 = [_turn_with_metric(0, 105.0)]
    result2 = vl.summarize_comparison(baseline2, vision2, min_samples=2)
    assert result2["verdict"] == "SKIP"
    assert result2["reason"] == "insufficient_samples"
    assert result2["vision_samples"] == 1
    assert result2["min_samples"] == 2


def test_summarize_comparison_empty_and_zero_baseline():
    # 空列表不崩溃 → SKIP
    empty = vl.summarize_comparison([], [])
    assert empty["verdict"] == "SKIP"
    assert empty["reason"] == "insufficient_samples"
    assert empty["baseline_p95_ms"] is None and empty["vision_p95_ms"] is None

    # 零基线值: 两侧均为 0 → PASS 且 delta_ratio=0.0
    zero_base = [_turn_with_metric(0, 0.0), _turn_with_metric(1, 0.0)]
    zero_vis = [_turn_with_metric(0, 0.0), _turn_with_metric(1, 0.0)]
    zero = vl.summarize_comparison(zero_base, zero_vis)
    assert zero["verdict"] == "PASS"
    assert zero["baseline_p95_ms"] == pytest.approx(0.0)
    assert zero["delta_ratio"] == 0.0

    # 零基线 + 带图正延迟 → FAIL，不崩溃
    zero_vs_pos = vl.summarize_comparison(zero_base, [_turn_with_metric(0, 15.0)])
    assert zero_vs_pos["verdict"] == "FAIL"
    assert zero_vs_pos["delta_ratio"] is None


# ---------------------------------------------------------------------------
# run_vision_latency_comparison
# ---------------------------------------------------------------------------
def test_run_comparison_records_calls_and_does_not_mutate_config():
    cfg = _config(turns=2, send_vision_frame=False)

    def handler(config: EvalConfig) -> List[Dict[str, Any]]:
        ws = config.latency.ws_full_duplex
        value = 130.0 if ws.send_vision_frame else 100.0
        return [_turn_with_metric(i, value) for i in range(ws.turns)]

    probe = _RecordingProbe(handler)
    result = vl.run_vision_latency_comparison(cfg, probe_fn=probe)

    # 调用参数: 先无图后带图，各一次，turns=2
    assert [c["send_vision_frame"] for c in probe.calls] == [False, True]
    assert [c["turns"] for c in probe.calls] == [2, 2]
    # 传入探针的是深拷贝副本，非原 config
    assert probe.calls[0]["config"] is not cfg
    assert probe.calls[1]["config"] is not cfg
    # 原 config 未被修改
    assert cfg.latency.ws_full_duplex.send_vision_frame is False
    assert cfg.latency.ws_full_duplex.turns == 2

    assert result["verdict"] == "FAIL"  # 130 > 100*1.05
    assert result["metric"] == "first_partial_to_first_audio"
    assert result["baseline_p95_ms"] == pytest.approx(100.0)
    assert result["vision_p95_ms"] == pytest.approx(130.0)
    assert result["baseline_samples"] == 2 and result["vision_samples"] == 2
    assert result["turns"] == 2
    assert len(result["baseline_turns"]) == 2 and len(result["vision_turns"]) == 2


def test_run_comparison_pass_and_turns_override():
    cfg = _config(turns=1, send_vision_frame=True)  # 原配置为带图，仍应被正确覆盖/恢复

    def handler(config: EvalConfig) -> List[Dict[str, Any]]:
        ws = config.latency.ws_full_duplex
        value = 103.0 if ws.send_vision_frame else 100.0
        return [_turn_with_metric(i, value) for i in range(ws.turns)]

    probe = _RecordingProbe(handler)
    result = vl.run_vision_latency_comparison(cfg, turns=3, probe_fn=probe)

    assert [c["send_vision_frame"] for c in probe.calls] == [False, True]
    assert [c["turns"] for c in probe.calls] == [3, 3]
    assert cfg.latency.ws_full_duplex.send_vision_frame is True  # 原 config 不变
    assert cfg.latency.ws_full_duplex.turns == 1
    assert result["verdict"] == "PASS"  # 103 ≤ 100*1.05
    assert result["delta_ratio"] == pytest.approx(0.03)
    assert result["turns"] == 3
    assert result["baseline_samples"] == 3 and result["vision_samples"] == 3


def test_run_comparison_ws_probe_error_returns_skip():
    def handler(config: EvalConfig) -> Any:
        raise WsProbeError("连接失败")

    probe = _RecordingProbe(handler)
    cfg = _config(turns=1)
    result = vl.run_vision_latency_comparison(cfg, probe_fn=probe)  # 不抛异常

    assert result["verdict"] == "SKIP"
    assert result["reason"] == "连接失败"
    assert result["stage"] == "baseline"
    assert result["error_type"] == "WsProbeError"
    assert result["baseline_turns"] == [] and result["vision_turns"] == []
    assert len(probe.calls) == 1  # 基线阶段失败即止，不继续带图阶段


def test_run_comparison_connection_error_on_vision_stage_returns_skip():
    def handler(config: EvalConfig) -> Any:
        if config.latency.ws_full_duplex.send_vision_frame:
            raise ConnectionError("connection refused" * 30)
        return [_turn_with_metric(0, 100.0)]

    probe = _RecordingProbe(handler)
    result = vl.run_vision_latency_comparison(_config(turns=1), probe_fn=probe)

    assert result["verdict"] == "SKIP"
    assert result["stage"] == "vision"
    assert result["error_type"] == "ConnectionError"
    assert len(result["reason"]) <= 200  # 截断保护
    assert len(probe.calls) == 2
    # 带图阶段失败时仍保留基线轮次供诊断，带图轮次为空
    assert len(result["baseline_turns"]) == 1
    assert result["vision_turns"] == []


def test_run_comparison_all_failed_turns_returns_skip():
    """探针返回全错误轮次（如服务端连接失败被 ws_probe 吞成 error 字段）→ SKIP。"""

    def handler(config: EvalConfig) -> List[Dict[str, Any]]:
        return [{"turn_index": 0, "timings": {}, "timeout": False, "error": "WS 连接失败: refused"}]

    result = vl.run_vision_latency_comparison(_config(turns=1), probe_fn=_RecordingProbe(handler))
    assert result["verdict"] == "SKIP"
    assert result["reason"] == "insufficient_samples"
    assert result["baseline_samples"] == 0 and result["vision_samples"] == 0


def test_run_comparison_default_config_used_when_none(monkeypatch):
    """config=None 时经 load_config 加载；用假探针避免真实网络。"""
    cfg = _config(turns=1)
    monkeypatch.setattr(vl, "load_config", lambda path=None: cfg)

    def handler(config: EvalConfig) -> List[Dict[str, Any]]:
        value = 100.0 if not config.latency.ws_full_duplex.send_vision_frame else 101.0
        return [_turn_with_metric(0, value)]

    result = vl.run_vision_latency_comparison(probe_fn=_RecordingProbe(handler))
    assert result["verdict"] == "PASS"
    assert result["turns"] == 1
    assert cfg.latency.ws_full_duplex.send_vision_frame is False


def test_default_probe_precheck_unreachable_returns_skip(monkeypatch):
    """默认探针: 目标端口不可达（TCP 预检失败）→ 快速 SKIP，不尝试建连、不抛异常。"""
    import socket

    def fake_connect(*args: Any, **kwargs: Any) -> Any:
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(socket, "create_connection", fake_connect)
    cfg = EvalConfig.model_validate(
        {"target": {"base_url": "http://127.0.0.1:9"}, "latency": {"ws_full_duplex": {"turns": 1}}}
    )
    result = vl.run_vision_latency_comparison(cfg)  # 使用默认 _default_probe_fn
    assert result["verdict"] == "SKIP"
    assert result["stage"] == "baseline"
    assert result["error_type"] == "WsProbeError"
    assert "目标服务不可达 127.0.0.1:9" in result["reason"]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _fake_result(verdict: str) -> Dict[str, Any]:
    return {
        "verdict": verdict,
        "metric": "first_partial_to_first_audio",
        "baseline_p95_ms": 100.0,
        "vision_p95_ms": 106.0 if verdict == "FAIL" else 102.0,
        "delta_ms": 6.0,
        "delta_ratio": 0.06,
        "limit_ratio": 0.05,
        "reason": "fake",
        "baseline_samples": 1,
        "vision_samples": 1,
        "turns": 1,
    }


def test_cli_json_and_exit_codes(monkeypatch, capsys):
    captured: Dict[str, Any] = {}

    def fake_run(config: Any, **kwargs: Any) -> Dict[str, Any]:
        captured["kwargs"] = kwargs
        return _fake_result("FAIL")

    monkeypatch.setattr(vl, "load_config", lambda path=None: _config(turns=1))
    monkeypatch.setattr(vl, "run_vision_latency_comparison", fake_run)

    rc = vl.main(["--turns", "2", "--max-regression-ratio", "0.05", "--json"])
    out = capsys.readouterr().out
    assert rc == 2  # FAIL → 退出码 2
    payload = json.loads(out)
    assert payload["verdict"] == "FAIL"
    assert captured["kwargs"]["turns"] == 2
    assert captured["kwargs"]["max_regression_ratio"] == pytest.approx(0.05)


def test_cli_pass_and_skip_exit_zero(monkeypatch, capsys):
    monkeypatch.setattr(vl, "load_config", lambda path=None: _config(turns=1))
    monkeypatch.setattr(
        vl, "run_vision_latency_comparison", lambda config, **kwargs: _fake_result("PASS")
    )
    assert vl.main(["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["verdict"] == "PASS"

    skip_result = {"verdict": "SKIP", "reason": "连接失败", "metric": vl.DEFAULT_METRIC}
    monkeypatch.setattr(vl, "run_vision_latency_comparison", lambda config, **kwargs: skip_result)
    assert vl.main([]) == 0  # SKIP 退出码 0
    console = capsys.readouterr().out
    assert "verdict=SKIP" in console and "连接失败" in console
