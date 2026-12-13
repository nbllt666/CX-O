"""T3/T6 配置绑定回归：EventStore 水位/缓冲、概率容差单一来源与 NFR-2 bench 报告结构。

覆盖 GN-004 阶段性审查 F-02 / F-03：

| 用例 | 覆盖点 |
|---|---|
| CFG-01 | 配置缺失 → ``out_of_order_watermark_ms`` / ``event_buffer_max`` 回落 schema 默认 2000 / 1000，来源标注 ``schema_default`` |
| CFG-02 | server 配置文件（``CXO_CONFIG``）提供两键 → EventStore 取值随之改变，来源标注 ``config_file`` |
| CFG-03 | 改配置水印 → 缺口关闭时机随之改变（50ms 关闭 vs 2000ms 仍缓冲） |
| CFG-04 | 改配置缓冲上限 → 缓冲满关闭缺口（``buffer_full``）随之提前 |
| CFG-05 | 构造参数优先级高于 config（显式覆盖不被配置反压） |
| CFG-06 | ``PROBABILITY_SUM_TOLERANCE`` 在 jev_client / evaluator 只引用 events 的同一来源，且可经 config 读取 |
| CFG-07 | NFR-2 / AC-16 bench JSON 结构完整（三轮 P95、机器、Python、原始 samples、脚本路径） |

运行：``python -m pytest -q tests/test_affect_config_binding.py``
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from server.autonomy.core.affect import evaluator as V
from server.autonomy.core.affect import events as E
from server.autonomy.core.affect import jev_client as J

AGENT = "cfg-agent"
SESSION = "cfg-session"
TS = "2026-12-12T12:00:00Z"

#: NFR-2 正式基准报告（``bench_policy.py --json-out`` 的落盘位置，可用环境变量覆盖）。
BENCH_REPORT = Path(
    os.environ.get(
        "CXO_POLICY_BENCH_JSON",
        r"c:\CX-S\data\reports\motivation_v2\policy_bench.json",
    )
)


class FakeClock:
    """可控单调时钟：驱动水印到期而无需真实等待。"""

    def __init__(self) -> None:
        """从 0 秒开始计时。"""
        self.now = 0.0

    def __call__(self) -> float:
        """返回当前伪时间（秒）。"""
        return self.now

    def advance_ms(self, ms: float) -> None:
        """推进伪时间。"""
        self.now += ms / 1000.0


def make_event(event_id: str, seq: int, state_version: int) -> dict[str, Any]:
    """构造 schema 形状的最小事件（``observation.text``）。"""
    return {
        "schema_version": 1,
        "event_id": event_id,
        "cxo_agent_id": AGENT,
        "session_id": SESSION,
        "seq": seq,
        "ts": TS,
        "type": "observation.text",
        "privacy_class": "sensitive_content",
        "state_version": state_version,
        "payload": {"text": f"cfg-{seq}", "lang": "zh", "is_final": True},
    }


def write_config(path: Path, motivation_v2: dict[str, Any]) -> Path:
    """写一份最小 server 配置（``autonomy.motivation_v2`` 段）。"""
    path.write_text(
        json.dumps({"autonomy": {"motivation_v2": motivation_v2}}, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


# ================================================================ 配置读取
def test_missing_config_falls_back_to_schema_defaults(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CFG-01：配置缺失 → 2000 / 1000，并在启动日志来源字段标注 ``schema_default``。"""
    monkeypatch.setenv("CXO_CONFIG", str(tmp_path / "absent.json"))

    assert E.resolve_event_store_limits() == (2000, 1000, E.SOURCE_SCHEMA_DEFAULT)
    assert E.resolve_event_store_limits({}) == (2000, 1000, E.SOURCE_SCHEMA_DEFAULT)

    store = E.EventStore(":memory:")
    try:
        assert store.watermark_ms == 2000
        assert store.buffer_max == 1000
        assert store.config_source == E.SOURCE_SCHEMA_DEFAULT
    finally:
        store.close()


def test_config_file_drives_event_store_limits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CFG-02：配置文件提供两键 → EventStore 取值改变，来源标注 ``config_file``。"""
    cfg = write_config(
        tmp_path / "config.json",
        {"out_of_order_watermark_ms": 150, "event_buffer_max": 4},
    )
    monkeypatch.setenv("CXO_CONFIG", str(cfg))

    assert E.resolve_event_store_limits() == (150, 4, E.SOURCE_CONFIG_FILE)
    store = E.EventStore(":memory:")
    try:
        assert (store.watermark_ms, store.buffer_max) == (150, 4)
        assert store.config_source == E.SOURCE_CONFIG_FILE
    finally:
        store.close()


def test_invalid_config_value_falls_back_to_schema_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CFG-02b：配置值非法（负数/布尔/字符串）按缺失处理，回落 schema 默认。"""
    cfg = write_config(
        tmp_path / "config.json",
        {"out_of_order_watermark_ms": -1, "event_buffer_max": True},
    )
    monkeypatch.setenv("CXO_CONFIG", str(cfg))

    assert E.resolve_event_store_limits() == (2000, 1000, E.SOURCE_SCHEMA_DEFAULT)


# ================================================================ 行为随配置变化
def test_watermark_from_config_changes_gap_closing() -> None:
    """CFG-03：同一 60ms 经过，50ms 水印已关闭缺口，2000ms 水印仍在缓冲。"""
    short_clock = FakeClock()
    short = E.EventStore(
        ":memory:",
        config={"out_of_order_watermark_ms": 50, "event_buffer_max": 1000},
        clock=short_clock,
    )
    try:
        short.append(make_event("evt-1", 1, 1))
        assert short.append(make_event("evt-3", 3, 2)).status == "buffered"
        short_clock.advance_ms(60)
        assert short.append(make_event("evt-4", 4, 3)).error_code == "event_gap_closed"
    finally:
        short.close()

    long_clock = FakeClock()
    long = E.EventStore(
        ":memory:",
        config={"out_of_order_watermark_ms": 2000, "event_buffer_max": 1000},
        clock=long_clock,
    )
    try:
        long.append(make_event("evt-1", 1, 1))
        assert long.append(make_event("evt-3", 3, 2)).status == "buffered"
        long_clock.advance_ms(60)
        assert long.append(make_event("evt-4", 4, 3)).status == "buffered"
    finally:
        long.close()


def test_buffer_max_from_config_closes_gap_earlier() -> None:
    """CFG-04：``event_buffer_max=2`` 时第 3 个乱序事件即 ``buffer_full`` 关闭缺口。"""
    store = E.EventStore(
        ":memory:",
        config={"out_of_order_watermark_ms": 60_000, "event_buffer_max": 2},
    )
    try:
        assert store.buffer_max == 2
        store.append(make_event("evt-1", 1, 1))
        assert store.append(make_event("evt-3", 3, 2)).status == "buffered"
        assert store.append(make_event("evt-4", 4, 3)).status == "buffered"
        assert store.buffered_count() == 2
        closed = store.append(make_event("evt-5", 5, 4))
        assert closed.error_code == "event_gap_closed"
        assert store.gap_audit(AGENT, SESSION)["reason"] == "buffer_full"
        assert store.gap_audit(AGENT, SESSION)["buffer_max"] == 2
    finally:
        store.close()


def test_explicit_arguments_override_config() -> None:
    """CFG-05：显式构造参数优先于配置（配置不得反压显式覆盖）。"""
    store = E.EventStore(
        ":memory:",
        watermark_ms=10,
        buffer_max=3,
        config={"out_of_order_watermark_ms": 500, "event_buffer_max": 9},
    )
    try:
        assert (store.watermark_ms, store.buffer_max) == (10, 3)
        assert store.config_source == E.SOURCE_INJECTED
    finally:
        store.close()


# ================================================================ 容差单一来源
def test_probability_sum_tolerance_single_source() -> None:
    """CFG-06：两个模块引用同一常量/同一解析函数，不得各写一份。"""
    assert J.PROBABILITY_SUM_TOLERANCE is E.PROBABILITY_SUM_TOLERANCE
    assert V.PROBABILITY_SUM_TOLERANCE is E.PROBABILITY_SUM_TOLERANCE
    assert E.PROBABILITY_SUM_TOLERANCE == E.SCHEMA_DEFAULT_PROBABILITY_SUM_TOLERANCE == 1e-5

    assert J.resolve_probability_sum_tolerance is E.resolve_probability_sum_tolerance
    assert V.resolve_probability_sum_tolerance is E.resolve_probability_sum_tolerance

    assert J.JevClientConfig().probability_sum_tolerance == E.PROBABILITY_SUM_TOLERANCE
    assert V.EvaluatorConfig().probability_sum_tolerance == E.PROBABILITY_SUM_TOLERANCE


def test_probability_sum_tolerance_reads_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CFG-06b：容差运行时从 config 读取，缺键/非法值回落 schema 默认 1e-5。"""
    assert E.resolve_probability_sum_tolerance({}) == 1e-5
    assert E.resolve_probability_sum_tolerance({"probability_sum_tolerance": 2e-5}) == 2e-5
    assert E.resolve_probability_sum_tolerance({"probability_sum_tolerance": -1}) == 1e-5

    cfg = write_config(tmp_path / "config.json", {"probability_sum_tolerance": 3e-5})
    monkeypatch.setenv("CXO_CONFIG", str(cfg))
    assert E.resolve_probability_sum_tolerance() == 3e-5


# ================================================================ NFR-2 基准报告
def test_policy_bench_report_structure() -> None:
    """CFG-07：bench JSON 结构完整（三轮 P95、机器、Python、原始 samples、脚本路径）。"""
    if not BENCH_REPORT.exists():
        pytest.skip(f"未找到 NFR-2 基准报告：{BENCH_REPORT}（先跑 bench_policy.py）")

    report = json.loads(BENCH_REPORT.read_text(encoding="utf-8"))

    assert report["status"] == "measured", "stub/impl_error 报告不得作为 NFR-2 证据"
    assert report["impl"] == "tests.test_affect_policy:bench_once"
    assert report["protocol_matches_frozen"] is True
    assert report["input_integrity"] == "unchanged"
    assert report["inputs_path"].endswith("bench_inputs.json")
    assert report["bench_script"].endswith("bench_policy.py")

    protocol = report["protocol"]
    assert protocol["warmup"] == 100 and protocol["iterations"] == 1000
    assert protocol["rounds"] == 3 and protocol["method"] == "nearest_rank"

    rounds = report["rounds"]
    assert len(rounds) == 3, "必须完整重复 3 轮"
    for index, item in enumerate(rounds, start=1):
        assert item["round"] == index
        assert item["count"] == item["iterations"] == len(item["samples_ms"]) == 1000
        for key in ("p50_ms", "p90_ms", "p95_ms", "p99_ms", "min_ms", "max_ms", "mean_ms"):
            assert isinstance(item[key], (int, float))
        assert all(isinstance(sample, (int, float)) for sample in item["samples_ms"])

    machine = report["machine"]
    for key in ("system", "release", "version", "machine", "processor", "cpu_count", "total_ram_bytes"):
        assert key in machine
    assert machine["cpu_count"] >= 1

    python_info = report["python"]
    assert python_info["version"] and python_info["implementation"] and python_info["executable"]

    conformance = report["conformance"]
    per_round_p95 = conformance["per_round_p95_ms"]
    assert len(per_round_p95) == 3
    assert per_round_p95 == [item["p95_ms"] for item in rounds]
    assert conformance["p95_max_ms"] == 20
    assert conformance["pass"] is True
    assert all(value <= conformance["p95_max_ms"] for value in per_round_p95)
