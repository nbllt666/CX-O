"""全双工打断判定 JEV 客户端与传输适配器单元测试（纯离线）。

覆盖：
- 类 JEV 客户端：logits softmax / 概率映射 / 字符串 JSON 解析、温度可配；
- 各类异常输出与超时 → 对应 degraded_reason 且 probabilities is None；
- 阈值门控（置信度 / INTERRUPT margin / REPLY 独立阈值 / 并列取规范下标最小）；
- 空 label_tokens 不发请求、callable 缺省、异常不外抛；
- 熔断：连续失败打开 → 冷却期短路 → 半开探测成功关闭 / 失败重开窗口；
- 配置 from_dict 默认值、嵌套 circuit_breaker、顶层 fallback_mode 与类型容错；
- 传输适配器：请求体字段、响应解析、缺 probabilities、非 200、非法 JSON、超时与异常收敛。

运行：python -m pytest tests/test_interrupt_jev.py -q
"""

import asyncio
import json
import math

import httpx
import pytest

from server.services import interrupt_jev_transport as transport
from server.services.interrupt_jev import (
    CANONICAL_LABELS,
    InterruptJevClient,
    InterruptJevConfig,
    InterruptJevResult,
    build_judge_messages,
)
from server.services.interrupt_jev_transport import (
    DEFAULT_JEV_ENDPOINT,
    DEFAULT_JEV_LABEL_TOKENS,
    JevTransportError,
    call_voice_judge_tokens,
)

#: 测试用标签映射（与默认一致）
TOKENS = dict(DEFAULT_JEV_LABEL_TOKENS)


# ================================================================ 测试辅助
class FakeClock:
    """可手动推进的单调时钟（秒）。"""

    def __init__(self, now: float = 0.0) -> None:
        """初始化时钟当前时刻。"""
        self.now = now

    def __call__(self) -> float:
        """返回当前时刻（monotonic 秒）。"""
        return self.now

    def advance(self, seconds: float) -> None:
        """向前推进指定秒数。"""
        self.now += seconds


def _probs(c: float, i: float, r: float, s: float) -> dict:
    """按四态构造概率映射（顺序：CONTINUE / INTERRUPT / REPLY / SILENT）。"""
    return {"CONTINUE": c, "INTERRUPT": i, "REPLY": r, "SILENT": s}


def _make_client(raw, *, config=None, clock=None):
    """用一个返回固定 raw 的异步 callable 构造客户端。"""

    async def call(messages, tokens):
        if isinstance(raw, Exception):
            raise raw
        return raw

    return InterruptJevClient(
        call,
        config=config or InterruptJevConfig(label_tokens=TOKENS),
        clock=clock or FakeClock(),
    )


# ================================================================ 解析
class TestJevParsing:
    @pytest.mark.asyncio
    async def test_logits_softmax_default_temperature(self):
        # 四态等概率 logits：raw CONTINUE（并列取规范下标最小），阈值门控跳过 CONTINUE
        client = _make_client([0.0, 0.0, 0.0, 0.0])
        result = await client.evaluate([])
        assert isinstance(result, InterruptJevResult)
        assert result.degraded is False
        assert result.degraded_reason == ""
        assert result.raw_decision == "CONTINUE"
        assert result.decision == "CONTINUE"
        assert result.probabilities == pytest.approx(
            {"CONTINUE": 0.25, "INTERRUPT": 0.25, "REPLY": 0.25, "SILENT": 0.25}
        )
        assert result.confidence == pytest.approx(0.25)
        assert result.elapsed_ms >= 0.0

    @pytest.mark.asyncio
    async def test_logits_softmax_configurable_temperature(self):
        scores = [1.0, 0.0, 0.0, 0.0]
        # temperature=1.0
        client1 = _make_client(scores, config=InterruptJevConfig(temperature=1.0, label_tokens=TOKENS))
        r1 = await client1.evaluate([])
        # temperature=2.0（更平缓）
        client2 = _make_client(scores, config=InterruptJevConfig(temperature=2.0, label_tokens=TOKENS))
        r2 = await client2.evaluate([])
        # 手算参考值
        exp1 = [math.exp(s) for s in scores]
        exp2 = [math.exp(s / 2.0) for s in scores]
        assert r1.probabilities["CONTINUE"] == pytest.approx(exp1[0] / sum(exp1))
        assert r2.probabilities["CONTINUE"] == pytest.approx(exp2[0] / sum(exp2))
        assert r2.probabilities["CONTINUE"] < r1.probabilities["CONTINUE"]
        assert r2.raw_decision == "CONTINUE"
        assert sum(r2.probabilities.values()) == pytest.approx(1.0)
        # temperature<=0 时按 1.0 处理
        client3 = _make_client(scores, config=InterruptJevConfig(temperature=0.0, label_tokens=TOKENS))
        r3 = await client3.evaluate([])
        assert r3.probabilities["CONTINUE"] == pytest.approx(r1.probabilities["CONTINUE"])

    @pytest.mark.asyncio
    async def test_probability_mapping_direct(self):
        raw = _probs(0.1, 0.7, 0.1, 0.1)
        client = _make_client(raw)
        result = await client.evaluate([])
        assert result.degraded is False
        assert result.raw_decision == "INTERRUPT"
        assert result.decision == "INTERRUPT"
        assert result.confidence == pytest.approx(0.7)
        assert result.probabilities == pytest.approx(raw)

    @pytest.mark.asyncio
    async def test_probability_mapping_nested(self):
        raw = {"probabilities": _probs(0.1, 0.1, 0.7, 0.1)}
        client = _make_client(raw)
        result = await client.evaluate([])
        assert result.degraded is False
        assert result.raw_decision == "REPLY"
        assert result.decision == "REPLY"
        assert result.probabilities == pytest.approx(_probs(0.1, 0.1, 0.7, 0.1))

    @pytest.mark.asyncio
    async def test_string_json_mapping(self):
        raw = json.dumps(_probs(0.05, 0.05, 0.05, 0.85))
        client = _make_client(raw)
        result = await client.evaluate([])
        assert result.degraded is False
        assert result.raw_decision == "SILENT"
        assert result.decision == "SILENT"
        assert result.confidence == pytest.approx(0.85)

    @pytest.mark.asyncio
    async def test_string_json_logits(self):
        raw = json.dumps([0.0, 0.0, 5.0, 0.0])
        client = _make_client(raw)
        result = await client.evaluate([])
        assert result.degraded is False
        assert result.raw_decision == "REPLY"
        assert result.decision == "REPLY"
        assert result.probabilities["REPLY"] > 0.9

    @pytest.mark.asyncio
    async def test_canonical_labels_order_frozen(self):
        assert CANONICAL_LABELS == ("CONTINUE", "INTERRUPT", "REPLY", "SILENT")


# ================================================================ 解析降级
class TestJevDegrade:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raw, expected_reason",
        [
            ("{not json", "invalid_json"),
            ({"CONTINUE": 0.5, "INTERRUPT": 0.5}, "schema_mismatch"),  # 键不全
            (
                {"CONTINUE": 0.5, "INTERRUPT": 0.5, "REPLY": 0.5, "SILENT": 0.0, "EXTRA": 0.0},
                "schema_mismatch",
            ),  # 多余键
            ({"probabilities": [0.25, 0.25, 0.25, 0.25]}, "schema_mismatch"),
            ({"CONTINUE": "0.4", "INTERRUPT": 0.3, "REPLY": 0.2, "SILENT": 0.1}, "schema_mismatch"),
            ({"CONTINUE": True, "INTERRUPT": 0.3, "REPLY": 0.4, "SILENT": 0.3}, "schema_mismatch"),
            ({"CONTINUE": 0.4, "INTERRUPT": 0.3, "REPLY": 0.1, "SILENT": 0.1}, "out_of_range"),  # 和 0.9
            (
                {"CONTINUE": float("nan"), "INTERRUPT": 0.5, "REPLY": 0.25, "SILENT": 0.25},
                "out_of_range",
            ),
            (
                {"CONTINUE": -0.1, "INTERRUPT": 0.6, "REPLY": 0.25, "SILENT": 0.25},
                "out_of_range",
            ),
            ({"CONTINUE": 0.2, "INTERRUPT": 0.2, "REPLY": 0.2, "SILENT": 0.2}, "out_of_range"),  # 和 0.8
            ([0.1, 0.2, 0.3], "schema_mismatch"),  # 长度不符
            ([0.1, 0.2, 0.3, 0.4, 0.5], "schema_mismatch"),
            ([float("inf"), 0.0, 0.0, 0.0], "out_of_range"),
            ([0.0, float("nan"), 0.0, 0.0], "out_of_range"),
            ([1.0, "2.0", 0.0, 0.0], "schema_mismatch"),
            (12345, "schema_mismatch"),
            (None, "schema_mismatch"),
            (b'{"CONTINUE": 0.25}', "schema_mismatch"),
        ],
    )
    async def test_invalid_outputs_degrade(self, raw, expected_reason):
        client = _make_client(raw)
        result = await client.evaluate([])
        assert result.degraded is True
        assert result.degraded_reason == expected_reason
        assert result.probabilities is None
        assert result.raw_decision == ""
        assert result.confidence == 0.0
        assert result.decision == "CONTINUE"

    @pytest.mark.asyncio
    async def test_probability_sum_tolerance_exceeded(self):
        # 概率和偏差 1e-4 > 默认容差 1e-5 → out_of_range
        raw = _probs(0.10005, 0.30005, 0.30005, 0.29995)
        client = _make_client(raw)
        result = await client.evaluate([])
        assert result.degraded is True
        assert result.degraded_reason == "out_of_range"
        assert result.probabilities is None

    @pytest.mark.asyncio
    async def test_async_timeout_degrades(self):
        async def slow_call(messages, tokens):
            await asyncio.sleep(5.0)
            return _probs(0.25, 0.25, 0.25, 0.25)

        cfg = InterruptJevConfig(timeout_ms=20.0, label_tokens=TOKENS)
        client = InterruptJevClient(slow_call, config=cfg)
        result = await client.evaluate([])
        assert result.degraded is True
        assert result.degraded_reason == "timeout"
        assert result.probabilities is None
        assert result.circuit_open is False

    @pytest.mark.asyncio
    async def test_sync_timeout_via_clock_degrades(self):
        clock = FakeClock()

        def slow_call(messages, tokens):
            clock.advance(0.5)  # 耗时 500ms > timeout 150ms
            return _probs(0.1, 0.7, 0.1, 0.1)

        cfg = InterruptJevConfig(timeout_ms=150.0, label_tokens=TOKENS)
        client = InterruptJevClient(slow_call, config=cfg, clock=clock)
        result = await client.evaluate([])
        assert result.degraded is True
        assert result.degraded_reason == "timeout"
        assert result.probabilities is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "exc, expected_reason",
        [
            (asyncio.TimeoutError(), "timeout"),
            (TimeoutError(), "timeout"),
            (OSError("net down"), "timeout"),
            (ConnectionError("conn reset"), "timeout"),
            (ValueError("bad"), "schema_mismatch"),
            (RuntimeError("boom"), "schema_mismatch"),
        ],
    )
    async def test_exceptions_degrade_without_raising(self, exc, expected_reason):
        client = _make_client(exc)
        result = await client.evaluate([])
        assert result.degraded is True
        assert result.degraded_reason == expected_reason
        assert result.probabilities is None

    @pytest.mark.asyncio
    async def test_exception_with_reason_attribute_preserved(self):
        class FakeTransportError(Exception):
            reason = "invalid_json"

        client = _make_client(FakeTransportError("bad json"))
        result = await client.evaluate([])
        assert result.degraded is True
        assert result.degraded_reason == "invalid_json"
        assert result.probabilities is None

    @pytest.mark.asyncio
    async def test_empty_label_tokens_does_not_call_callable(self):
        calls = {"n": 0}

        async def call(messages, tokens):
            calls["n"] += 1
            return _probs(0.1, 0.7, 0.1, 0.1)

        # 配置缺省 label_tokens 为空映射
        client = InterruptJevClient(call, config=InterruptJevConfig())
        result = await client.evaluate([])
        assert result.degraded is True
        assert result.degraded_reason == "schema_mismatch"
        assert result.probabilities is None
        assert calls["n"] == 0

        # 显式传入空映射同样短路（不回落配置）
        client2 = InterruptJevClient(call, config=InterruptJevConfig(label_tokens=TOKENS))
        result2 = await client2.evaluate([], label_tokens={})
        assert result2.degraded_reason == "schema_mismatch"
        assert calls["n"] == 0

    @pytest.mark.asyncio
    async def test_label_tokens_param_overrides_config(self):
        seen = {}

        async def call(messages, tokens):
            seen["tokens"] = dict(tokens)
            return _probs(0.1, 0.7, 0.1, 0.1)

        client = InterruptJevClient(call, config=InterruptJevConfig(label_tokens=TOKENS))
        custom = {"CONTINUE": "A", "INTERRUPT": "B", "REPLY": "C", "SILENT": "D"}
        result = await client.evaluate([], label_tokens=custom)
        assert result.degraded is False
        assert seen["tokens"] == custom

    @pytest.mark.asyncio
    async def test_none_callable_degrades(self):
        client = InterruptJevClient(None, config=InterruptJevConfig(label_tokens=TOKENS))
        result = await client.evaluate([])
        assert result.degraded is True
        assert result.degraded_reason == "schema_mismatch"
        assert result.probabilities is None


# ================================================================ 阈值门控
class TestJevThresholds:
    @pytest.mark.asyncio
    async def test_interrupt_below_min_confidence(self):
        raw = _probs(0.40, 0.55, 0.03, 0.02)
        client = _make_client(raw)
        result = await client.evaluate([])
        assert result.raw_decision == "INTERRUPT"
        assert result.decision == "CONTINUE"
        assert result.probabilities == pytest.approx(raw)
        assert result.confidence == pytest.approx(0.55)

    @pytest.mark.asyncio
    async def test_interrupt_margin_insufficient(self):
        # 调低 min_confidence 以隔离 margin 闸门
        cfg = InterruptJevConfig(min_confidence=0.4, interrupt_margin=0.15, label_tokens=TOKENS)
        raw = _probs(0.35, 0.45, 0.10, 0.10)  # 0.45-0.35=0.10 < 0.15
        client = _make_client(raw, config=cfg)
        result = await client.evaluate([])
        assert result.raw_decision == "INTERRUPT"
        assert result.decision == "CONTINUE"
        assert result.probabilities == pytest.approx(raw)
        assert result.raw_decision == "INTERRUPT"

    @pytest.mark.asyncio
    async def test_interrupt_passes_gates(self):
        raw = _probs(0.10, 0.70, 0.10, 0.10)
        client = _make_client(raw)
        result = await client.evaluate([])
        assert result.raw_decision == "INTERRUPT"
        assert result.decision == "INTERRUPT"
        assert result.probabilities == pytest.approx(raw)
        assert result.confidence == pytest.approx(0.70)

    @pytest.mark.asyncio
    async def test_reply_below_reply_min_confidence(self):
        raw = _probs(0.10, 0.10, 0.60, 0.20)  # 0.60 >= min 0.6 但 < reply 0.65
        client = _make_client(raw)
        result = await client.evaluate([])
        assert result.raw_decision == "REPLY"
        assert result.decision == "CONTINUE"
        assert result.probabilities == pytest.approx(raw)
        assert result.confidence == pytest.approx(0.60)

    @pytest.mark.asyncio
    async def test_reply_passes_gates(self):
        raw = _probs(0.10, 0.10, 0.70, 0.10)
        client = _make_client(raw)
        result = await client.evaluate([])
        assert result.raw_decision == "REPLY"
        assert result.decision == "REPLY"

    @pytest.mark.asyncio
    async def test_silent_passes_and_below_confidence(self):
        raw_pass = _probs(0.05, 0.05, 0.05, 0.85)
        r_pass = await _make_client(raw_pass).evaluate([])
        assert r_pass.raw_decision == "SILENT"
        assert r_pass.decision == "SILENT"

        raw_low = _probs(0.30, 0.10, 0.10, 0.50)  # SILENT 0.5 < 0.6
        r_low = await _make_client(raw_low).evaluate([])
        assert r_low.raw_decision == "SILENT"
        assert r_low.decision == "CONTINUE"
        assert r_low.probabilities == pytest.approx(raw_low)

    @pytest.mark.asyncio
    async def test_tie_takes_smallest_canonical_index(self):
        # 四态并列 → CONTINUE（下标 0 最小）
        raw_tie = _probs(0.25, 0.25, 0.25, 0.25)
        r1 = await _make_client(raw_tie).evaluate([])
        assert r1.raw_decision == "CONTINUE"
        assert r1.decision == "CONTINUE"

        # INTERRUPT(下标1) 与 REPLY(下标2) 并列 → 取 INTERRUPT
        cfg = InterruptJevConfig(min_confidence=0.4, interrupt_margin=0.1, label_tokens=TOKENS)
        raw_tie2 = _probs(0.0, 0.5, 0.5, 0.0)
        r2 = await _make_client(raw_tie2, config=cfg).evaluate([])
        assert r2.raw_decision == "INTERRUPT"
        assert r2.decision == "INTERRUPT"


# ================================================================ 熔断
class TestJevCircuitBreaker:
    @pytest.mark.asyncio
    async def test_opens_after_threshold_and_short_circuits_during_cooldown(self):
        clock = FakeClock()
        calls = {"n": 0}

        def failing(messages, tokens):
            calls["n"] += 1
            raise ValueError("boom")

        cfg = InterruptJevConfig(
            fail_threshold=3, cooldown_ms=10000.0, label_tokens=TOKENS
        )
        client = InterruptJevClient(failing, config=cfg, clock=clock)

        for _ in range(3):
            r = await client.evaluate([])
            assert r.degraded is True
            assert r.probabilities is None
        assert calls["n"] == 3
        assert client.circuit_open is True

        # 冷却期内：不调用 callable，返回 circuit_open=True 的降级结果
        clock.advance(5.0)
        r = await client.evaluate([])
        assert calls["n"] == 3
        assert r.degraded is True
        assert r.degraded_reason == "circuit_open"
        assert r.circuit_open is True
        assert r.probabilities is None
        assert r.raw_decision == ""

    @pytest.mark.asyncio
    async def test_half_open_probe_success_closes_circuit(self):
        clock = FakeClock()
        state = {"fail": True, "n": 0}

        def call(messages, tokens):
            state["n"] += 1
            if state["fail"]:
                raise ValueError("boom")
            return _probs(0.1, 0.7, 0.1, 0.1)

        cfg = InterruptJevConfig(
            fail_threshold=2, cooldown_ms=10000.0, label_tokens=TOKENS
        )
        client = InterruptJevClient(call, config=cfg, clock=clock)
        await client.evaluate([])
        await client.evaluate([])
        assert client.circuit_open is True

        # 冷却到期 → 半开允许一次探测；探测成功关闭断路器并清零失败计数
        clock.advance(10.5)
        state["fail"] = False
        before = state["n"]
        r = await client.evaluate([])
        assert state["n"] == before + 1
        assert r.degraded is False
        assert r.decision == "INTERRUPT"
        assert r.circuit_open is False
        assert client.circuit_open is False
        assert client.consecutive_failures == 0

        # 关闭后恢复正常调用
        r2 = await client.evaluate([])
        assert r2.degraded is False
        assert state["n"] == before + 2

    @pytest.mark.asyncio
    async def test_half_open_probe_failure_reopens_cooldown_window(self):
        clock = FakeClock()
        state = {"n": 0}

        def call(messages, tokens):
            state["n"] += 1
            raise ValueError("boom")

        cfg = InterruptJevConfig(
            fail_threshold=1, cooldown_ms=5000.0, label_tokens=TOKENS
        )
        client = InterruptJevClient(call, config=cfg, clock=clock)
        await client.evaluate([])
        assert client.circuit_open is True
        assert state["n"] == 1

        # 冷却到期 → 半开探测，探测仍失败 → 重新打开冷却窗口
        clock.advance(5.1)
        r_probe = await client.evaluate([])
        assert state["n"] == 2
        assert r_probe.degraded is True
        assert r_probe.circuit_open is True
        assert client.circuit_open is True

        # 立即再调用：处于新冷却窗口内，不调用 callable
        r_short = await client.evaluate([])
        assert state["n"] == 2
        assert r_short.circuit_open is True
        assert r_short.degraded_reason == "circuit_open"

        # 再过完整冷却期后又允许探测
        clock.advance(5.1)
        r_probe2 = await client.evaluate([])
        assert state["n"] == 3

    @pytest.mark.asyncio
    async def test_success_resets_failure_count(self):
        clock = FakeClock()
        state = {"fail": True, "n": 0}

        def call(messages, tokens):
            state["n"] += 1
            if state["fail"]:
                raise ValueError("boom")
            return _probs(0.05, 0.05, 0.05, 0.85)

        cfg = InterruptJevConfig(
            fail_threshold=3, cooldown_ms=10000.0, label_tokens=TOKENS
        )
        client = InterruptJevClient(call, config=cfg, clock=clock)

        await client.evaluate([])
        await client.evaluate([])
        assert client.consecutive_failures == 2
        assert client.circuit_open is False

        # 一次成功清零计数
        state["fail"] = False
        r = await client.evaluate([])
        assert r.degraded is False
        assert client.consecutive_failures == 0

        # 之后连续失败 2 次仍不应打开（阈值 3）
        state["fail"] = True
        await client.evaluate([])
        await client.evaluate([])
        assert client.circuit_open is False
        assert client.consecutive_failures == 2

        # 第 3 次失败才打开
        await client.evaluate([])
        assert client.circuit_open is True

    @pytest.mark.asyncio
    async def test_reset_stats(self):
        clock = FakeClock()

        def failing(messages, tokens):
            raise ValueError("boom")

        cfg = InterruptJevConfig(
            fail_threshold=1, cooldown_ms=10000.0, label_tokens=TOKENS
        )
        client = InterruptJevClient(failing, config=cfg, clock=clock)
        await client.evaluate([])
        assert client.circuit_open is True
        client.reset_stats()
        assert client.circuit_open is False
        assert client.consecutive_failures == 0


# ================================================================ 配置解析
class TestJevConfig:
    def test_from_dict_defaults(self):
        cfg = InterruptJevConfig.from_dict({})
        assert cfg.timeout_ms == 150.0
        assert cfg.min_confidence == 0.6
        assert cfg.reply_min_confidence == 0.65
        assert cfg.interrupt_margin == 0.15
        assert cfg.min_interval_ms == 120.0
        assert cfg.min_speech_duration_ms == 300.0
        assert cfg.guard_first_chunk is True
        assert cfg.temperature == 1.0
        assert cfg.probability_sum_tolerance == 1e-5
        assert cfg.fail_threshold == 3
        assert cfg.cooldown_ms == 10000.0
        assert cfg.endpoint == "http://127.0.0.1:8010"
        assert cfg.model == ""
        assert cfg.fallback_mode == "independent_llm"
        assert dict(cfg.label_tokens) == {}

    def test_from_dict_parses_flat_fields_and_circuit_breaker(self):
        data = {
            "timeout_ms": 80,
            "min_confidence": 0.7,
            "reply_min_confidence": 0.8,
            "interrupt_margin": 0.2,
            "min_interval_ms": 60,
            "min_speech_duration_ms": 200,
            "guard_first_chunk": False,
            "temperature": 1.5,
            "probability_sum_tolerance": 1e-4,
            "circuit_breaker": {"fail_threshold": 5, "cooldown_ms": 2000},
            "endpoint": "http://127.0.0.1:9000/",
            "model": "qwen3-judge",
            "fallback_mode": "main_llm",
            "label_tokens": {"CONTINUE": "A", "INTERRUPT": "B", "REPLY": "C", "SILENT": "D"},
            "unknown_field": "ignored",
        }
        cfg = InterruptJevConfig.from_dict(data)
        assert cfg.timeout_ms == 80.0
        assert cfg.min_confidence == 0.7
        assert cfg.reply_min_confidence == 0.8
        assert cfg.interrupt_margin == 0.2
        assert cfg.min_interval_ms == 60.0
        assert cfg.min_speech_duration_ms == 200.0
        assert cfg.guard_first_chunk is False
        assert cfg.temperature == 1.5
        assert cfg.probability_sum_tolerance == 1e-4
        assert cfg.fail_threshold == 5
        assert cfg.cooldown_ms == 2000.0
        assert cfg.endpoint == "http://127.0.0.1:9000"
        assert cfg.model == "qwen3-judge"
        assert cfg.fallback_mode == "main_llm"
        assert dict(cfg.label_tokens) == {
            "CONTINUE": "A",
            "INTERRUPT": "B",
            "REPLY": "C",
            "SILENT": "D",
        }

    def test_from_dict_supports_agent_interrupt_section_and_top_level_fallback(self):
        data = {
            "agent_interrupt": {
                "enabled": True,
                "mode": "jev",
                "fallback_mode": "independent_llm",
                "jev": {
                    "timeout_ms": 90,
                    "circuit_breaker": {"fail_threshold": 4, "cooldown_ms": 3000},
                    "label_tokens": {"CONTINUE": "A", "INTERRUPT": "B", "REPLY": "C", "SILENT": "D"},
                },
            }
        }
        cfg = InterruptJevConfig.from_dict(data)
        assert cfg.timeout_ms == 90.0
        assert cfg.fail_threshold == 4
        assert cfg.cooldown_ms == 3000.0
        assert cfg.fallback_mode == "independent_llm"
        # 未提供的键保持默认
        assert cfg.min_confidence == 0.6
        assert cfg.endpoint == "http://127.0.0.1:8010"

    def test_from_dict_jev_key_without_agent_interrupt_wrapper(self):
        data = {
            "jev": {
                "timeout_ms": 110,
                "fallback_mode": "jev_direct",
            }
        }
        cfg = InterruptJevConfig.from_dict(data)
        assert cfg.timeout_ms == 110.0
        assert cfg.fallback_mode == "jev_direct"

    def test_from_dict_invalid_types_fall_back_to_defaults(self):
        data = {
            "timeout_ms": "abc",
            "min_confidence": True,
            "reply_min_confidence": float("nan"),
            "interrupt_margin": None,
            "min_interval_ms": [],
            "min_speech_duration_ms": {},
            "guard_first_chunk": "yes",
            "temperature": False,
            "probability_sum_tolerance": "1e-5",
            "circuit_breaker": "not-a-dict",
            "endpoint": 123,
            "model": 456,
            "fallback_mode": 789,
            "label_tokens": ["A", "B", "C", "D"],
        }
        cfg = InterruptJevConfig.from_dict(data)
        defaults = InterruptJevConfig()
        assert cfg.timeout_ms == defaults.timeout_ms
        assert cfg.min_confidence == defaults.min_confidence
        assert cfg.reply_min_confidence == defaults.reply_min_confidence
        assert cfg.interrupt_margin == defaults.interrupt_margin
        assert cfg.min_interval_ms == defaults.min_interval_ms
        assert cfg.min_speech_duration_ms == defaults.min_speech_duration_ms
        assert cfg.guard_first_chunk is defaults.guard_first_chunk
        assert cfg.temperature == defaults.temperature
        assert cfg.probability_sum_tolerance == defaults.probability_sum_tolerance
        assert cfg.fail_threshold == defaults.fail_threshold
        assert cfg.cooldown_ms == defaults.cooldown_ms
        assert cfg.endpoint == defaults.endpoint
        assert cfg.model == defaults.model
        assert cfg.fallback_mode == defaults.fallback_mode
        assert dict(cfg.label_tokens) == {}

    def test_from_dict_non_mapping_returns_defaults(self):
        assert InterruptJevConfig.from_dict(None) == InterruptJevConfig()
        assert InterruptJevConfig.from_dict("bad") == InterruptJevConfig()


# ================================================================ 提示词
class TestBuildJudgeMessages:
    def test_build_judge_messages_contains_states_and_status(self):
        msgs = build_judge_messages("帮我查一下天气", is_final=False)
        assert len(msgs) == 2
        assert msgs[0]["role"] == "system"
        assert msgs[1]["role"] == "user"
        system = msgs[0]["content"]
        for state in CANONICAL_LABELS:
            assert state in system
        assert "A" in system and "B" in system and "C" in system and "D" in system
        user = msgs[1]["content"]
        assert "帮我查一下天气" in user
        assert "仍在说话" in user

    def test_build_judge_messages_final_status(self):
        msgs = build_judge_messages("今天几号", is_final=True)
        assert "已说完" in msgs[1]["content"]
        assert "今天几号" in msgs[1]["content"]


# ================================================================ 传输适配器
def _install_fake_transport_client(monkeypatch, *, body=None, status_code=200, exc=None, json_exc=None):
    """用假共享 httpx 客户端替换 transport.get_shared_http_client。"""

    class FakeResponse:
        def __init__(self):
            """初始化假响应状态码。"""
            self.status_code = status_code

        def json(self):
            """返回假响应体或抛预设解析异常。"""
            if json_exc is not None:
                raise json_exc
            return body

    class FakeClient:
        def __init__(self):
            """记录每次 POST 的 URL 与参数。"""
            self.posts = []

        async def post(self, url, **kw):
            """记录请求并返回假响应，或抛预设异常。"""
            self.posts.append((url, kw))
            if exc is not None:
                raise exc
            return FakeResponse()

    fake = FakeClient()
    monkeypatch.setattr(transport, "get_shared_http_client", lambda: fake)
    return fake


class TestJevTransport:
    @pytest.mark.asyncio
    async def test_request_body_and_response_parsing(self, monkeypatch):
        probs = _probs(0.1, 0.7, 0.1, 0.1)
        fake = _install_fake_transport_client(monkeypatch, body={"probabilities": probs})
        messages = build_judge_messages("帮我打开音乐", is_final=False)
        tokens = {"CONTINUE": "A", "INTERRUPT": "B", "REPLY": "C", "SILENT": "D"}
        result = await call_voice_judge_tokens(
            messages,
            tokens,
            endpoint="http://127.0.0.1:8010/",
            model="qwen3-judge",
            timeout_ms=150.0,
        )
        assert result == pytest.approx(probs)
        assert len(fake.posts) == 1
        url, kw = fake.posts[0]
        assert url == "http://127.0.0.1:8010/v1/judge"
        assert kw["json"]["model"] == "qwen3-judge"
        assert kw["json"]["messages"] == messages
        assert kw["json"]["label_tokens"] == tokens
        assert kw["json"]["temperature"] == 1.0
        assert kw["timeout"] == pytest.approx(0.15)

    @pytest.mark.asyncio
    async def test_default_constants(self):
        assert DEFAULT_JEV_ENDPOINT == "http://127.0.0.1:8010"
        assert DEFAULT_JEV_LABEL_TOKENS == {
            "CONTINUE": "A",
            "INTERRUPT": "B",
            "REPLY": "C",
            "SILENT": "D",
        }

    @pytest.mark.asyncio
    async def test_empty_label_tokens_raises_without_request(self, monkeypatch):
        def forbidden_client():
            """空 label_tokens 时不应获取共享客户端。"""
            raise AssertionError("不应发起 HTTP 请求")

        monkeypatch.setattr(transport, "get_shared_http_client", forbidden_client)
        with pytest.raises(JevTransportError) as excinfo:
            await call_voice_judge_tokens([], {})
        assert excinfo.value.reason == "schema_mismatch"

    @pytest.mark.asyncio
    async def test_missing_probabilities_raises_schema_mismatch(self, monkeypatch):
        _install_fake_transport_client(monkeypatch, body={"foo": "bar"})
        with pytest.raises(JevTransportError) as excinfo:
            await call_voice_judge_tokens([], TOKENS)
        assert excinfo.value.reason == "schema_mismatch"

    @pytest.mark.asyncio
    async def test_probabilities_not_mapping_raises_schema_mismatch(self, monkeypatch):
        _install_fake_transport_client(monkeypatch, body={"probabilities": [0.25, 0.25, 0.25, 0.25]})
        with pytest.raises(JevTransportError) as excinfo:
            await call_voice_judge_tokens([], TOKENS)
        assert excinfo.value.reason == "schema_mismatch"

    @pytest.mark.asyncio
    async def test_body_not_object_raises_schema_mismatch(self, monkeypatch):
        _install_fake_transport_client(monkeypatch, body=[1, 2, 3])
        with pytest.raises(JevTransportError) as excinfo:
            await call_voice_judge_tokens([], TOKENS)
        assert excinfo.value.reason == "schema_mismatch"

    @pytest.mark.asyncio
    async def test_non_200_raises_schema_mismatch(self, monkeypatch):
        _install_fake_transport_client(monkeypatch, body={"probabilities": _probs(0.25, 0.25, 0.25, 0.25)}, status_code=500)
        with pytest.raises(JevTransportError) as excinfo:
            await call_voice_judge_tokens([], TOKENS)
        assert excinfo.value.reason == "schema_mismatch"

    @pytest.mark.asyncio
    async def test_invalid_json_raises_invalid_json(self, monkeypatch):
        _install_fake_transport_client(
            monkeypatch, json_exc=json.JSONDecodeError("bad", "", 0)
        )
        with pytest.raises(JevTransportError) as excinfo:
            await call_voice_judge_tokens([], TOKENS)
        assert excinfo.value.reason == "invalid_json"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "exc",
        [
            asyncio.TimeoutError(),
            httpx.ReadTimeout("read timeout"),
            httpx.ConnectTimeout("connect timeout"),
            httpx.ConnectError("connect error"),
            httpx.HTTPError("http error"),
            OSError("socket error"),
        ],
    )
    async def test_timeout_and_connection_errors_raise_timeout(self, monkeypatch, exc):
        _install_fake_transport_client(monkeypatch, exc=exc)
        with pytest.raises(JevTransportError) as excinfo:
            await call_voice_judge_tokens([], TOKENS)
        assert excinfo.value.reason == "timeout"

    @pytest.mark.asyncio
    async def test_other_exception_raises_schema_mismatch(self, monkeypatch):
        _install_fake_transport_client(monkeypatch, exc=RuntimeError("boom"))
        with pytest.raises(JevTransportError) as excinfo:
            await call_voice_judge_tokens([], TOKENS)
        assert excinfo.value.reason == "schema_mismatch"

    @pytest.mark.asyncio
    async def test_client_end_to_end_with_transport(self, monkeypatch):
        probs = _probs(0.1, 0.7, 0.1, 0.1)
        _install_fake_transport_client(monkeypatch, body={"probabilities": probs})

        async def call(messages, tokens):
            return await call_voice_judge_tokens(
                messages, tokens, endpoint="http://127.0.0.1:8010", model="qwen3-judge"
            )

        client = InterruptJevClient(call, config=InterruptJevConfig(label_tokens=TOKENS))
        result = await client.evaluate(
            build_judge_messages("帮我查天气", is_final=False),
            label_tokens=TOKENS,
        )
        assert result.degraded is False
        assert result.raw_decision == "INTERRUPT"
        assert result.decision == "INTERRUPT"
        assert result.probabilities == pytest.approx(probs)
