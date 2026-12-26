"""Task 2：AgentInterruptUser 接入类 JEV 模式 + 高频 latest-wins 调度 + 降级/熔断
+ audio.py::_maybe_agent_interrupt / _resolve_voice_tools 改造单元测试。

全程离线：注入假 callable / 假 transport / 假 session，不访问网络。
运行：python -m pytest tests/test_interrupt_jev_agent.py -q
"""
import asyncio
import time
import types

import pytest

import server.config as config_mod
import server.handlers.audio as audio_mod
import server.services.agent_interrupt_user as agent_interrupt_mod
from server.services.agent_interrupt_user import AgentInterruptUser
from server.services.interrupt_jev import InterruptJevClient, InterruptJevConfig

JEV_LABELS = {"CONTINUE": "A", "INTERRUPT": "B", "REPLY": "C", "SILENT": "D"}
PROBS_INTERRUPT = {"CONTINUE": 0.05, "INTERRUPT": 0.85, "REPLY": 0.05, "SILENT": 0.05}
PROBS_LOW_CONF = {"CONTINUE": 0.45, "INTERRUPT": 0.50, "REPLY": 0.05, "SILENT": 0.00}
PROBS_REPLY = {"CONTINUE": 0.05, "INTERRUPT": 0.05, "REPLY": 0.85, "SILENT": 0.05}


def _jev_config(**overrides):
    """构造 jev 模式配置字典（默认启用、零时长门槛、零节流间隔）。"""
    jev = {
        "enabled": True,
        "label_tokens": dict(JEV_LABELS),
        "timeout_ms": 200.0,
        "min_speech_duration_ms": 0.0,
        "min_interval_ms": 0.0,
        "min_confidence": 0.6,
        "reply_min_confidence": 0.65,
        "interrupt_margin": 0.15,
        "fallback_mode": "independent_llm",
        "circuit_breaker": {"fail_threshold": 3, "cooldown_ms": 10000.0},
    }
    jev.update(overrides)
    return {
        "agent_interrupt": {
            "enabled": True,
            "mode": "jev",
            "min_speech_duration_ms": 0,
            "interrupt_cooldown_ms": 3000,
            "question_intent_required": True,
            "jev": jev,
        }
    }


def _make_jev_agent(fake_callable, **overrides):
    """构造启用 jev 的 AgentInterruptUser，并注入真实客户端 + 假 callable。"""
    a = AgentInterruptUser()
    a.set_config(_jev_config(**overrides))
    a._jev_client = InterruptJevClient(call_choice_tokens=fake_callable, config=a.jev_config)
    return a


class _FakeClock:
    """可手动推进的时间源（隔离全局 time 模块）。"""

    def __init__(self, t=1000.0, mono=10.0):
        self.t = t
        self.mono = mono

    def time(self):
        return self.t

    def monotonic(self):
        return self.mono


class _FakeSession:
    """最小 fake session，供 _maybe_agent_interrupt 使用。"""

    def __init__(self, client_id="c1"):
        self.client_id = client_id
        self._tts_first_chunk_pending = False
        self._interrupt_judging = False
        self._has_triggered_this_utterance = False
        self.silent_turns = []
        self._last_agent_decision = ""
        self._last_agent_decision_text = ""

    async def record_silent_turn(self, text):
        self.silent_turns.append(text)


async def _async_noop(*args, **kwargs):
    return None


# ================================================================ 配置解析
class TestJevConfig:
    def test_set_config_defaults_and_nested_circuit_breaker(self):
        a = AgentInterruptUser()
        a.set_config({"agent_interrupt": {"mode": "jev", "jev": {"enabled": True}}})
        assert isinstance(a.jev_config, InterruptJevConfig)
        assert a.jev_config.timeout_ms == 150.0
        assert a.jev_config.fail_threshold == 3
        assert a.jev_config.cooldown_ms == 10000.0
        assert a.jev_config.fallback_mode == "independent_llm"
        assert a.is_jev_mode_active() is True

        a._jev_client = object()  # 配置变更后必须重建
        a.set_config({
            "agent_interrupt": {
                "mode": "jev",
                "jev": {
                    "enabled": True,
                    "label_tokens": dict(JEV_LABELS),
                    "circuit_breaker": {"fail_threshold": 5, "cooldown_ms": 2500.0},
                },
            }
        })
        assert a.jev_config.fail_threshold == 5
        assert a.jev_config.cooldown_ms == 2500.0
        assert a._jev_client is None

    def test_set_config_jev_empty_label_tokens_warns(self, caplog):
        a = AgentInterruptUser()
        with caplog.at_level("WARNING", logger="server.services.agent_interrupt_user"):
            a.set_config({"agent_interrupt": {"mode": "jev", "jev": {"enabled": True}}})
        assert any("label_tokens" in rec.message for rec in caplog.records)
        # 不抛异常、不阻断加载：mode 仍为 jev，但无 label 时判活仍成立（运行时降级）
        assert a.mode == "jev"

    def test_set_config_jev_with_labels_no_warning(self, caplog):
        a = AgentInterruptUser()
        with caplog.at_level("WARNING", logger="server.services.agent_interrupt_user"):
            a.set_config(_jev_config())
        assert not any("label_tokens" in rec.message for rec in caplog.records)

    def test_mode_jev_but_disabled_falls_back_to_main_llm(self, monkeypatch):
        a = AgentInterruptUser()
        a.set_config(_jev_config(enabled=False))
        assert a.is_jev_mode_active() is False
        called = []

        async def fake_main(text, is_final):
            called.append((text, is_final))
            return {"decision": "CONTINUE", "can_interrupt": False, "should_reply": False}

        monkeypatch.setattr(a, "_check_with_main_llm", fake_main)
        r = asyncio.run(a._check_can_interrupt("在吗？", False))
        assert called == [("在吗？", False)]
        assert r["decision"] == "CONTINUE"
        assert a.get_stats()["jev"]["judged"] == 0
        assert a._jev_client is None

    def test_non_jev_mode_not_active(self):
        a = AgentInterruptUser()
        a.set_config({"agent_interrupt": {"mode": "main_llm", "jev": {"enabled": True}}})
        assert a.is_jev_mode_active() is False

    def test_inherit_agent_config_copies_jev_without_client(self):
        src = AgentInterruptUser()
        src.set_config(_jev_config())
        src._jev_client = object()
        dst = AgentInterruptUser()
        agent_interrupt_mod._inherit_agent_config(src, dst)
        assert dst.jev_config == src.jev_config
        assert dst.is_jev_mode_active() is True
        # per-client 独立熔断：客户端不复制
        assert dst._jev_client is None


# ================================================================ 成功判定 / 降级 / 熔断
class TestJevDecision:
    @pytest.mark.asyncio
    async def test_interrupt_triggers_and_updates_cooldown(self):
        def fake_call(messages, label_tokens):
            return dict(PROBS_INTERRUPT)

        a = _make_jev_agent(fake_call)
        a.on_user_speech_start()
        r = await a.on_asr_partial_result("帮我查一下天气", is_final=False)
        assert r["decision"] == "INTERRUPT"
        assert r["should_interrupt"] is True
        assert a._last_interrupt_time > 0
        assert a._interrupted_this_utterance is True
        stats = a.get_stats()
        assert stats["interrupts_triggered"] == 1
        assert stats["total_judgments"] == 1
        assert stats["decisions"]["INTERRUPT"] == 1
        jev = stats["jev"]
        assert jev["judged"] == 1
        assert jev["degraded"] == 0
        assert jev["fallback_used"] == 0
        assert jev["latency_ms_sum"] >= jev["latency_ms_max"] >= 0.0

    @pytest.mark.asyncio
    async def test_threshold_gate_downgrades_to_continue(self):
        def fake_call(messages, label_tokens):
            return dict(PROBS_LOW_CONF)

        a = _make_jev_agent(fake_call)
        r = await a._check_with_jev("在吗？", False)
        assert r["decision"] == "CONTINUE"
        assert r["can_interrupt"] is False
        assert r["should_reply"] is False
        assert r["reply_content"] == ""
        assert r["jev"]["raw_decision"] == "INTERRUPT"
        assert r["jev"]["confidence"] == pytest.approx(0.5)
        assert a.get_stats()["jev"]["judged"] == 1
        assert a.get_stats()["jev"]["degraded"] == 0

    @pytest.mark.asyncio
    async def test_jev_callable_forwards_transport_params(self, monkeypatch):
        captured = {}

        async def fake_transport(messages, label_tokens, *, endpoint, model, timeout_ms):
            captured.update({
                "messages": messages,
                "label_tokens": label_tokens,
                "endpoint": endpoint,
                "model": model,
                "timeout_ms": timeout_ms,
            })
            return dict(PROBS_INTERRUPT)

        monkeypatch.setattr(agent_interrupt_mod, "call_voice_judge_tokens", fake_transport)
        a = AgentInterruptUser()
        a.set_config(_jev_config(endpoint="http://127.0.0.1:9999", model="qwen-judge", timeout_ms=123.0))
        out = await a._jev_callable([{"role": "user", "content": "x"}], dict(JEV_LABELS))
        assert out == PROBS_INTERRUPT
        assert captured["endpoint"] == "http://127.0.0.1:9999"
        assert captured["model"] == "qwen-judge"
        assert captured["timeout_ms"] == 123.0

    @pytest.mark.asyncio
    async def test_fallback_independent_llm_on_timeout(self, monkeypatch):
        def fail_call(messages, label_tokens):
            raise TimeoutError("judge timeout")

        a = _make_jev_agent(fail_call)
        called = []

        async def fake_independent(text, is_final):
            called.append((text, is_final))
            return {
                "decision": "INTERRUPT",
                "can_interrupt": True,
                "should_reply": True,
                "reply_content": "",
            }

        monkeypatch.setattr(a, "_check_with_independent_llm", fake_independent)
        r = await a._check_with_jev("帮我查一下", False)
        assert called == [("帮我查一下", False)]
        assert r["decision"] == "INTERRUPT"
        assert r["jev"]["degraded"] is True
        assert r["jev"]["degraded_reason"] == "timeout"
        jev = a.get_stats()["jev"]
        assert jev["judged"] == 1
        assert jev["degraded"] == 1
        assert jev["fallback_used"] == 1
        assert jev["circuit_open_count"] == 0

    @pytest.mark.asyncio
    async def test_fallback_schema_mismatch_with_none(self):
        def bad_call(messages, label_tokens):
            return {"CONTINUE": 0.5}  # 键集合非法 → schema_mismatch

        a = _make_jev_agent(bad_call, fallback_mode="none")
        r = await a._check_with_jev("x", False)
        assert r["decision"] == "CONTINUE"
        assert r["can_interrupt"] is False
        assert r["should_reply"] is False
        assert r["reply_content"] == ""
        assert r["jev"]["degraded_reason"] == "schema_mismatch"
        jev = a.get_stats()["jev"]
        assert jev["degraded"] == 1
        assert jev["fallback_used"] == 1

    @pytest.mark.asyncio
    async def test_fallback_main_llm(self, monkeypatch):
        def fail_call(messages, label_tokens):
            raise TimeoutError("judge timeout")

        a = _make_jev_agent(fail_call, fallback_mode="main_llm")
        called = []

        async def fake_main(text, is_final):
            called.append((text, is_final))
            return {
                "decision": "REPLY",
                "can_interrupt": False,
                "should_reply": True,
                "reply_content": "",
            }

        monkeypatch.setattr(a, "_check_with_main_llm", fake_main)
        r = await a._check_with_jev("帮我查一下", True)
        assert called == [("帮我查一下", True)]
        assert r["decision"] == "REPLY"
        assert a.get_stats()["jev"]["fallback_used"] == 1

    @pytest.mark.asyncio
    async def test_fallback_none_does_not_call_independent(self, monkeypatch):
        def fail_call(messages, label_tokens):
            raise TimeoutError("judge timeout")

        a = _make_jev_agent(fail_call, fallback_mode="none")

        async def should_not_call(text, is_final):
            raise AssertionError("fallback_mode=none 不应回落独立模型")

        monkeypatch.setattr(a, "_check_with_independent_llm", should_not_call)
        r = await a._check_with_jev("x", False)
        assert r["decision"] == "CONTINUE"
        assert r["jev"]["degraded"] is True
        assert a.get_stats()["jev"]["fallback_used"] == 1

    @pytest.mark.asyncio
    async def test_circuit_breaker_opens_and_skips_callable(self):
        calls = []

        def fail_call(messages, label_tokens):
            calls.append(1)
            raise TimeoutError("judge down")

        a = _make_jev_agent(fail_call, fallback_mode="none")
        results = [await a._check_with_jev("x", False) for _ in range(4)]
        # 连续 3 次失败打开断路器；第 4 次直接 circuit_open 降级不调用 callable
        assert len(calls) == 3
        assert results[3]["decision"] == "CONTINUE"
        assert results[3]["jev"]["circuit_open"] is True
        # 熔断短路降级原因口径：circuit_open（区别于真实调用超时的 timeout）
        assert results[3]["jev"]["degraded_reason"] == "circuit_open"
        # 第 3 次是真实调用失败（timeout）打开断路器的瞬间
        assert results[2]["jev"]["degraded_reason"] == "timeout"
        assert results[2]["jev"]["circuit_open"] is True
        jev = a.get_stats()["jev"]
        assert jev["judged"] == 4
        assert jev["degraded"] == 4
        assert jev["fallback_used"] == 4
        assert jev["circuit_open_count"] == 2  # 第 3 次（打开瞬间）+ 第 4 次（熔断拦截）

    @pytest.mark.asyncio
    async def test_two_second_stream_judges_at_least_three_times(self, monkeypatch):
        """O-8：2s 连续语流（每 200ms 一个递增 partial）判定 ≥3 次 + 末次判定为最新文本。

        纯假时钟（隔离全局 time 与 asyncio.sleep），不产生真实等待；同时断言任意
        两次判定起始间隔 ≥ min_interval_ms（节流下界），latest-wins 不丢最新文本。
        """
        clock = _FakeClock(t=1000.0, mono=10.0)
        monkeypatch.setattr(agent_interrupt_mod, "time", clock)
        orig_sleep = asyncio.sleep

        async def fake_sleep(delay):
            clock.mono += float(delay)
            clock.t += float(delay)
            await orig_sleep(0)

        monkeypatch.setattr(agent_interrupt_mod.asyncio, "sleep", fake_sleep)

        judged_at = []
        probs_continue = {"CONTINUE": 0.85, "INTERRUPT": 0.05, "REPLY": 0.05, "SILENT": 0.05}

        def fake_call(messages, label_tokens):
            judged_at.append(clock.mono)
            return dict(probs_continue)

        min_interval_ms = 120.0
        a = _make_jev_agent(
            fake_call,
            min_speech_duration_ms=0.0,
            min_interval_ms=min_interval_ms,
        )
        a.on_user_speech_start()  # start_time = 1000.0
        assert a._user_state.start_time == 1000.0

        texts = [f"第{i}句问题" for i in range(1, 11)]  # 10 次输入，每 200ms 一次 ≈ 2s
        results = []
        for text in texts:
            clock.t += 0.2
            clock.mono += 0.2
            results.append(await a.on_asr_partial_result(text, False))

        # 判定次数：2s 内 ≥3 次；由于 200ms 间隔 > 120ms 节流，10 次输入均判定
        jev = a.get_stats()["jev"]
        assert jev["judged"] >= 3
        assert len(judged_at) == jev["judged"]
        assert jev["degraded"] == 0
        # latest-wins：末次判定文本为最新文本（不丢最新）
        assert a._last_judged_jev_text == texts[-1]
        assert a._user_state.current_text == texts[-1]
        # 任意两次判定起始间隔 ≥ min_interval_ms
        for prev, cur in zip(judged_at, judged_at[1:]):
            assert (cur - prev) * 1000.0 >= min_interval_ms - 1e-6
        # 全部 CONTINUE（四态判定为 CONTINUE → 不打断/不回复）
        assert all(r["decision"] == "CONTINUE" for r in results)
        assert all(r["should_interrupt"] is False for r in results)

    @pytest.mark.asyncio
    async def test_min_speech_duration_300ms(self, monkeypatch):
        clock = _FakeClock(t=1000.0, mono=10.0)
        monkeypatch.setattr(agent_interrupt_mod, "time", clock)

        a = AgentInterruptUser()
        a.set_config(_jev_config(min_speech_duration_ms=300.0, min_interval_ms=0.0))
        a.on_user_speech_start()  # start_time = 1000.0
        calls = []

        async def fake_check(text, is_final):
            calls.append((text, is_final))
            return {"decision": "CONTINUE", "can_interrupt": False, "should_reply": False}

        monkeypatch.setattr(a, "_check_can_interrupt", fake_check)
        clock.t = 1000.299  # 299ms < 300ms → 不判定
        r1 = await a.on_asr_partial_result("在吗？", False)
        assert r1["should_interrupt"] is False
        assert calls == []

        clock.t = 1000.301  # 301ms >= 300ms → 判定
        r2 = await a.on_asr_partial_result("在吗？", False)
        assert r2["decision"] == "CONTINUE"
        assert calls == [("在吗？", False)]

    @pytest.mark.asyncio
    async def test_cooldown_only_suppresses_trigger(self, monkeypatch):
        a = AgentInterruptUser()
        a.set_config(_jev_config(min_speech_duration_ms=0.0, min_interval_ms=0.0))
        a._interrupt_cooldown_ms = 3000
        a.on_user_speech_start()
        calls = []

        async def fake_check(text, is_final):
            calls.append((text, is_final))
            return {"decision": "INTERRUPT", "can_interrupt": True, "should_reply": True}

        monkeypatch.setattr(a, "_check_can_interrupt", fake_check)

        r1 = await a.on_asr_partial_result("帮我查一下", False)
        assert r1["should_interrupt"] is True
        assert a.get_stats()["interrupts_triggered"] == 1
        last_interrupt = a._last_interrupt_time

        # 冷却期内：仍调用判定（判定计数增加），但 INTERRUPT 被降级为 CONTINUE
        a._interrupted_this_utterance = False
        r2 = await a.on_asr_partial_result("帮我查一下", False)
        assert len(calls) == 2
        assert r2 == {
            "decision": "CONTINUE",
            "should_interrupt": False,
            "should_reply": False,
            "reply_content": "",
        }
        assert a._last_interrupt_time == last_interrupt
        assert a._interrupted_this_utterance is False
        stats = a.get_stats()
        assert stats["interrupts_triggered"] == 1
        assert stats["total_judgments"] == 2
        assert stats["decisions"]["CONTINUE"] >= 1

        # 冷却期外：正常触发
        a._last_interrupt_time = time.time() - 10.0
        r3 = await a.on_asr_partial_result("帮我查一下", False)
        assert r3["should_interrupt"] is True
        assert a.get_stats()["interrupts_triggered"] == 2

    @pytest.mark.asyncio
    async def test_min_interval_throttle_and_latest_wins(self, monkeypatch):
        a = AgentInterruptUser()
        a.set_config(_jev_config(min_speech_duration_ms=0.0, min_interval_ms=50.0))
        a.on_user_speech_start()
        calls = []

        async def fake_check(text, is_final):
            calls.append((text, is_final))
            return {"decision": "CONTINUE", "can_interrupt": False, "should_reply": False}

        monkeypatch.setattr(a, "_check_can_interrupt", fake_check)
        await a.on_asr_partial_result("第一个问题？", False)
        assert calls == [("第一个问题？", False)]

        async def submit_later():
            await asyncio.sleep(0.01)
            a.submit_pending_judge("第二个问题？", False)
            a.submit_pending_judge("最新问题？", True)

        t0 = time.monotonic()
        await asyncio.gather(a.on_asr_partial_result("旧问题？", False), submit_later())
        elapsed = time.monotonic() - t0
        assert elapsed >= 0.04  # 受 min_interval_ms=50ms 节流
        # latest-wins：窗口内多次提交只保留最新，且覆盖当前输入
        assert calls[-1] == ("最新问题？", True)
        assert a._last_judged_jev_text == "最新问题？"
        assert a._user_state.current_text == "最新问题？"
        assert a._pending_judge is None
        assert a._pending_judge_submits == 2

    def test_pending_dedupe_same_text(self):
        a = AgentInterruptUser()
        assert a.take_pending_judge() is None
        a._last_judged_jev_text = "同一句"
        a.submit_pending_judge("同一句", True)
        assert a.take_pending_judge() is None
        assert a._pending_judge is None

    @pytest.mark.asyncio
    async def test_stats_jev_and_reset(self):
        state = {"mode": "ok"}

        def fake_call(messages, label_tokens):
            if state["mode"] == "ok":
                return dict(PROBS_INTERRUPT)
            raise TimeoutError("x")

        a = _make_jev_agent(fake_call, fallback_mode="none")
        await a._check_with_jev("a", False)
        state["mode"] = "fail"
        await a._check_with_jev("b", False)

        stats = a.get_stats()
        assert stats["total_judgments"] == 0  # 未走 on_asr_partial_result
        assert stats["interrupts_triggered"] == 0
        assert stats["replies_triggered"] == 0
        assert stats["decisions"] == {"INTERRUPT": 0, "CONTINUE": 0, "REPLY": 0, "SILENT": 0}
        jev = stats["jev"]
        assert jev["judged"] == 2
        assert jev["degraded"] == 1
        assert jev["fallback_used"] == 1
        assert jev["latency_ms_sum"] >= jev["latency_ms_max"] > 0.0
        # 返回副本：外部修改不影响内部统计
        jev["judged"] = 999
        assert a._stats["jev"]["judged"] == 2

        a.reset_stats()
        zeroed = a.get_stats()
        assert zeroed["jev"] == {
            "judged": 0,
            "degraded": 0,
            "fallback_used": 0,
            "circuit_open_count": 0,
            "latency_ms_sum": 0.0,
            "latency_ms_max": 0.0,
        }

    @pytest.mark.asyncio
    async def test_jev_summary_log_once_per_utterance(self, monkeypatch, caplog):
        a = AgentInterruptUser()
        a.set_config(_jev_config(min_speech_duration_ms=0.0, min_interval_ms=0.0))
        a.set_session_id("s-1")
        calls = []

        async def fake_check(text, is_final):
            calls.append(text)
            return {"decision": "CONTINUE", "can_interrupt": False, "should_reply": False}

        monkeypatch.setattr(a, "_check_can_interrupt", fake_check)
        a.on_user_speech_start()
        with caplog.at_level("INFO", logger="server.services.agent_interrupt_user"):
            await a.on_asr_partial_result("嗯", False)
            await a.on_asr_partial_result("嗯嗯", False)
        jev_logs = [rec.message for rec in caplog.records if "[JEV]" in rec.message]
        assert len(jev_logs) == 1
        assert "decision=CONTINUE" in jev_logs[0]
        assert "confidence=" in jev_logs[0]
        assert "elapsed_ms=" in jev_logs[0]
        assert "judged=" in jev_logs[0]
        assert "degraded" in jev_logs[0]
        assert "fallback_used=" in jev_logs[0]

        # 新 utterance 重置限流 → 重新允许一行
        a.on_user_speech_start()
        with caplog.at_level("INFO", logger="server.services.agent_interrupt_user"):
            await a.on_asr_partial_result("再说一句", False)
        jev_logs = [rec.message for rec in caplog.records if "[JEV]" in rec.message]
        assert len(jev_logs) == 2

    @pytest.mark.asyncio
    async def test_non_jev_mode_has_no_jev_summary_log(self, monkeypatch, caplog):
        a = AgentInterruptUser()
        a.min_speech_duration_ms = 0
        a._interrupt_cooldown_ms = 0
        a.on_user_speech_start()

        async def fake_check(text, is_final):
            return {"decision": "CONTINUE", "can_interrupt": False, "should_reply": False}

        monkeypatch.setattr(a, "_check_can_interrupt", fake_check)
        with caplog.at_level("INFO", logger="server.services.agent_interrupt_user"):
            await a.on_asr_partial_result("嗯", False)
        assert not any("[JEV]" in rec.message for rec in caplog.records)

    def test_on_user_speech_start_resets_jev_state(self):
        a = AgentInterruptUser()
        a._jev_logged_this_utterance = True
        a._pending_judge = ("x", False)
        a.on_user_speech_start()
        assert a._jev_logged_this_utterance is False
        assert a._pending_judge is None


# ================================================================ _maybe_agent_interrupt
class TestMaybeAgentInterruptJev:
    def _patch_module(self, monkeypatch, a):
        monkeypatch.setattr(
            agent_interrupt_mod, "get_agent_interrupt_module", lambda client_id=None: a
        )

    @pytest.mark.asyncio
    async def test_guard_first_chunk_true_skips(self, monkeypatch):
        a = AgentInterruptUser()
        a.set_config(_jev_config(guard_first_chunk=True))
        calls = []

        async def fake_check(text, is_final):
            calls.append((text, is_final))
            return {"decision": "CONTINUE", "can_interrupt": False, "should_reply": False}

        monkeypatch.setattr(a, "_check_can_interrupt", fake_check)
        self._patch_module(monkeypatch, a)
        session = _FakeSession()
        session._tts_first_chunk_pending = True
        await audio_mod._maybe_agent_interrupt(session, {"text": "在吗？", "is_final": False})
        assert calls == []
        assert session._interrupt_judging is False

    @pytest.mark.asyncio
    async def test_guard_first_chunk_false_still_judges(self, monkeypatch):
        a = AgentInterruptUser()
        a.set_config(_jev_config(guard_first_chunk=False))
        calls = []

        async def fake_check(text, is_final):
            calls.append((text, is_final))
            return {"decision": "CONTINUE", "can_interrupt": False, "should_reply": False}

        monkeypatch.setattr(a, "_check_can_interrupt", fake_check)
        self._patch_module(monkeypatch, a)
        routed = []

        async def fake_route(session, res):
            routed.append(res.get("decision"))

        monkeypatch.setattr(audio_mod, "route_agent_interrupt_result", fake_route)
        session = _FakeSession()
        session._tts_first_chunk_pending = True
        await audio_mod._maybe_agent_interrupt(session, {"text": "在吗？", "is_final": False})
        assert calls == [("在吗？", False)]
        assert routed == ["CONTINUE"]
        assert session._interrupt_judging is False

    @pytest.mark.asyncio
    async def test_non_jev_guard_first_chunk_still_skips(self, monkeypatch):
        a = AgentInterruptUser()
        a.set_config({"agent_interrupt": {"mode": "main_llm"}})
        calls = []

        async def fake_check(text, is_final):
            calls.append((text, is_final))
            return {"decision": "CONTINUE", "can_interrupt": False, "should_reply": False}

        monkeypatch.setattr(a, "_check_can_interrupt", fake_check)
        self._patch_module(monkeypatch, a)
        session = _FakeSession()
        session._tts_first_chunk_pending = True
        await audio_mod._maybe_agent_interrupt(session, {"text": "在吗？", "is_final": False})
        assert calls == []

    @pytest.mark.asyncio
    async def test_empty_text_returns_without_judging(self, monkeypatch):
        a = AgentInterruptUser()
        a.set_config(_jev_config())
        self._patch_module(monkeypatch, a)
        session = _FakeSession()
        await audio_mod._maybe_agent_interrupt(session, {"text": "   ", "is_final": False})
        assert session._interrupt_judging is False

    @pytest.mark.asyncio
    async def test_latest_wins_while_inflight(self, monkeypatch):
        a = AgentInterruptUser()
        a.set_config(_jev_config(min_speech_duration_ms=0.0, min_interval_ms=0.0))
        a.on_user_speech_start()
        started = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def fake_check(text, is_final):
            calls.append((text, is_final))
            if len(calls) == 1:
                started.set()
                await release.wait()
            return {"decision": "CONTINUE", "can_interrupt": False, "should_reply": False}

        monkeypatch.setattr(a, "_check_can_interrupt", fake_check)
        self._patch_module(monkeypatch, a)
        routed = []

        async def fake_route(session, res):
            routed.append(res.get("decision"))

        monkeypatch.setattr(audio_mod, "route_agent_interrupt_result", fake_route)

        session = _FakeSession()
        task = asyncio.create_task(
            audio_mod._maybe_agent_interrupt(session, {"text": "第一句", "is_final": False})
        )
        await started.wait()
        assert session._interrupt_judging is True
        # 在途期间新 partial 不丢弃，进入 pending 单槽；latest-wins 保留最新
        await audio_mod._maybe_agent_interrupt(session, {"text": "第二句", "is_final": False})
        await audio_mod._maybe_agent_interrupt(session, {"text": "最新句", "is_final": True})
        assert a._pending_judge == ("最新句", True)
        assert calls == [("第一句", False)]  # 在途期间未并发判定

        release.set()
        await task
        assert calls == [("第一句", False), ("最新句", True)]
        assert routed == ["CONTINUE", "CONTINUE"]
        assert session._interrupt_judging is False
        assert session._last_agent_decision_text == "最新句"

    @pytest.mark.asyncio
    async def test_non_jev_single_beat_ignores_pending(self, monkeypatch):
        a = AgentInterruptUser()
        a.set_config({"agent_interrupt": {"mode": "main_llm", "min_speech_duration_ms": 0}})
        a.min_speech_duration_ms = 0
        a._interrupt_cooldown_ms = 0
        calls = []

        async def fake_check(text, is_final):
            calls.append((text, is_final))
            return {"decision": "CONTINUE", "can_interrupt": False, "should_reply": False}

        monkeypatch.setattr(a, "_check_can_interrupt", fake_check)
        self._patch_module(monkeypatch, a)

        async def fake_route(session, res):
            return None

        monkeypatch.setattr(audio_mod, "route_agent_interrupt_result", fake_route)
        a._pending_judge = ("残留文本", False)
        session = _FakeSession()
        await audio_mod._maybe_agent_interrupt(session, {"text": "原始文本", "is_final": False})
        assert calls == [("原始文本", False)]
        assert a._pending_judge == ("残留文本", False)


# ================================================================ _resolve_voice_tools
class TestVoiceToolsCotInjection:
    def _patch_cot(self, monkeypatch, enabled, tool_name="voice_think"):
        cot = types.SimpleNamespace(enabled=enabled, tool_name=tool_name)
        cfg = types.SimpleNamespace(voice_assistant=types.SimpleNamespace(cot=cot))
        settings = types.SimpleNamespace(config=cfg)
        monkeypatch.setattr(config_mod, "get_settings", lambda: settings)

    def _session(self):
        return types.SimpleNamespace()

    def test_cot_disabled_returns_identical_base(self, monkeypatch):
        base = [{"function": {"name": "search_web"}}]
        monkeypatch.setattr("server.chat_helpers.get_tools_for_agent", lambda: base)
        self._patch_cot(monkeypatch, enabled=False)
        from server.handlers.audio import DualStreamSession

        out = DualStreamSession._resolve_voice_tools(self._session())
        assert out is base

    def test_get_tools_failure_returns_none(self, monkeypatch):
        def fail():
            raise RuntimeError("boom")

        monkeypatch.setattr("server.chat_helpers.get_tools_for_agent", fail)
        from server.handlers.audio import DualStreamSession

        assert DualStreamSession._resolve_voice_tools(self._session()) is None

    def test_cot_enabled_tool_missing_returns_base_and_warns(self, monkeypatch, caplog):
        base = [{"function": {"name": "search_web"}}]
        monkeypatch.setattr("server.chat_helpers.get_tools_for_agent", lambda: base)
        self._patch_cot(monkeypatch, enabled=True)
        from server.core.tools.master_tools import tool_registry
        from server.handlers.audio import DualStreamSession

        monkeypatch.setattr(tool_registry, "get_tool", lambda name: None)
        with caplog.at_level("WARNING", logger="server.handlers.audio"):
            out = DualStreamSession._resolve_voice_tools(self._session())
        assert out is base
        assert any("voice_think" in rec.message for rec in caplog.records)

    def test_cot_enabled_appends_tool_schema_without_mutating_base(self, monkeypatch):
        base = [{"function": {"name": "search_web"}}]
        schema = {
            "type": "function",
            "function": {
                "name": "voice_think",
                "description": "语间 CoT",
                "parameters": {"type": "object", "properties": {}},
            },
        }
        requested = []

        class _FakeTool:
            def to_openai_function(self):
                return schema

        def fake_get_tool(name):
            requested.append(name)
            return _FakeTool()

        monkeypatch.setattr("server.chat_helpers.get_tools_for_agent", lambda: base)
        self._patch_cot(monkeypatch, enabled=True, tool_name="voice_think")
        from server.core.tools.master_tools import tool_registry
        from server.handlers.audio import DualStreamSession

        monkeypatch.setattr(tool_registry, "get_tool", fake_get_tool)
        out = DualStreamSession._resolve_voice_tools(self._session())
        assert requested == ["voice_think"]
        assert out is not base
        assert len(base) == 1  # 共享列表未被原地修改
        assert out[0] == base[0]
        assert out[-1] == schema
        assert len(out) == 2

    def test_cot_enabled_default_tool_name_and_registry_error(self, monkeypatch, caplog):
        base = [{"function": {"name": "search_web"}}]
        requested = []

        def boom(name):
            requested.append(name)
            raise RuntimeError("registry error")

        monkeypatch.setattr("server.chat_helpers.get_tools_for_agent", lambda: base)
        self._patch_cot(monkeypatch, enabled=True, tool_name="")
        from server.core.tools.master_tools import tool_registry
        from server.handlers.audio import DualStreamSession

        monkeypatch.setattr(tool_registry, "get_tool", boom)
        with caplog.at_level("WARNING", logger="server.handlers.audio"):
            out = DualStreamSession._resolve_voice_tools(self._session())
        assert requested == ["voice_think"]
        assert out is base
        assert any("voice_think" in rec.message for rec in caplog.records)

    def test_cot_config_read_failure_returns_base(self, monkeypatch, caplog):
        base = [{"function": {"name": "search_web"}}]
        monkeypatch.setattr("server.chat_helpers.get_tools_for_agent", lambda: base)

        def fail_settings():
            raise RuntimeError("config broken")

        monkeypatch.setattr(config_mod, "get_settings", fail_settings)
        from server.handlers.audio import DualStreamSession

        with caplog.at_level("WARNING", logger="server.handlers.audio"):
            out = DualStreamSession._resolve_voice_tools(self._session())
        assert out is base
        assert any("语间 CoT" in rec.message for rec in caplog.records)
