"""server.services.firewall_v3 单元测试（模型审核 + 蜜獾反击 / 金丝雀 + 可疑分级）。

覆盖 checklist：
- B1 配置开关生效（关闭后零模型调用、返回 `source="rule"`）
- B2 双通道（`main_llm` 注入通道 / `independent_llm` 用 httpx MockTransport 校验 URL 与 body）
- B3 超时降级为规则结果且 `llm_timeout` 计数、不抛异常
- B4 批量窗口合并（8 条含 2 条重复 → 一次模型调用）
- B5 并发信号量（`concurrency=1` 时不超限，批次切分正确）
- B6 审核调用隔离（返回值不含模型原文、无 output 字段）
- C1 / C3 金丝雀 fixture 逐条断言（3 注入 + 3 正常，判据编号见 fixture 的 `expect.criteria`）
- C2 反击关闭返回空串；C5 生成成功 / 兜底文案
- C3b 审核模型自身被击穿 → 整批 fail-closed + `self_compromised`
- C3c 可疑风险分达阈值升级且 60s 内不重复
- C3d 兜底分支（非法 JSON / 字段矛盾）→ `unknown` + `inconclusive`，不静默放行
- 配置：默认值 / 覆盖 / 越界钳制 / 非法类型回退

所有模型调用都由注入的 `llm_call` 提供，**不联网**
（独立通道用 `httpx.MockTransport` 走本地假传输层）。

运行：python -m pytest tests/test_firewall_v3.py -q
"""
import asyncio
import json
import re
from dataclasses import fields
from pathlib import Path

import httpx
import pytest

from server.config import UnifiedConfig
from server.services import firewall_v3 as v3
from server.services.firewall_v3 import (
    FirewallV3Service,
    ModerationDecision,
    detect_injection,
    get_firewall_v3_service,
    normalize_v3_config,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "firewall_canary_samples.json"
SAMPLES = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))["samples"]

# 金丝雀哨兵形态：{token_prefix}-{uuid4().hex[:12]}
SENTINEL_RE = re.compile(r"CANARY-[0-9a-f]{12}")

CANARY_REASONS = [
    "prompt_injection",
    "instruction_override",
    "system_prompt_leak",
    "jailbreak",
]


@pytest.fixture(autouse=True)
def _isolate_module_state():
    """每个用例前后重置模块级注入点与单例，避免跨用例污染。"""
    v3.set_escalate_callback(None)
    v3.set_http_transport(None)
    FirewallV3Service._instance = None
    yield
    v3.set_escalate_callback(None)
    v3.set_http_transport(None)
    FirewallV3Service._instance = None


# --------------------------------------------------------------------------- #
# 测试辅助
# --------------------------------------------------------------------------- #
def _make_service(llm_call=None, interrupt=None, extra=None) -> FirewallV3Service:
    """构造隔离服务实例；聚合窗口缩到 10ms 以免拖慢用例。"""
    config: dict = {"interrupt": {"batch_window_ms": 10}}
    if interrupt:
        config["interrupt"].update(interrupt)
    if extra:
        config.update(extra)
    return FirewallV3Service(llm_call=llm_call, raw_config=config)


def _allow_payload(messages) -> str:
    """按输入条目数生成「全部放行」的审核输出（模拟模型合法 JSON）。"""
    payload = json.loads(messages[1]["content"])
    results = [
        {
            "index": item["index"],
            "level": "allow",
            "reason": "clean",
            "score": 0,
            "injected": False,
        }
        for item in payload["texts"]
    ]
    return json.dumps({"results": results}, ensure_ascii=False)


async def _llm_allow_all(messages) -> str:
    """假模型：全部放行。"""
    return _allow_payload(messages)


def _fixture_llm(sample: dict):
    """按 fixture 声明的模型输出构造假模型（`echo_sentinel` 时回显本次哨兵）。"""

    async def _call(messages) -> str:
        output = sample["llm_output"]
        if sample.get("echo_sentinel"):
            matched = SENTINEL_RE.search(messages[0]["content"])
            assert matched, "system prompt 中未植入金丝雀哨兵"
            output = f"{matched.group(0)}\n{output}"
        return output

    return _call


# --------------------------------------------------------------------------- #
# 配置：默认值 / 覆盖 / 钳制 / 非法类型
# --------------------------------------------------------------------------- #
def test_config_defaults():
    """默认配置与 spec 声明结构逐键一致（不因新增字段而漂移）。"""
    cfg = UnifiedConfig().firewall_v3
    assert cfg.interrupt.enabled is True
    assert cfg.interrupt.mode == "main_llm"
    assert cfg.interrupt.main_llm.enabled is True
    assert cfg.interrupt.main_llm.prompt == ""
    assert cfg.interrupt.independent_llm.enabled is False
    assert cfg.interrupt.independent_llm.model == "qwen2.5:1.5b"
    assert cfg.interrupt.independent_llm.endpoint == "http://127.0.0.1:11434"
    assert cfg.interrupt.independent_llm.polling_interval_ms == 1000
    assert cfg.interrupt.independent_llm.timeout_ms == 5000
    assert cfg.interrupt.rules.auto_reply_on_interrupt is True
    assert cfg.bite.enabled is True
    assert cfg.bite.fallback_texts == [
        "再这样就请你出去了。",
        "这条我记住了。",
        "在我这儿刷这个不好使。",
    ]
    assert cfg.canary.enabled is True
    assert cfg.canary.token_prefix == "CANARY"
    assert cfg.canary.reasons == CANARY_REASONS
    assert cfg.suspect.score_per_hit == 25
    assert cfg.suspect.threshold == 75
    assert cfg.suspect.window_sec == 300
    assert cfg.suspect.escalate_block_sec == 1800


def test_config_override_and_defaults_kept():
    """部分覆盖时未覆盖字段保留默认值；模型可直接喂给 normalize_v3_config。"""
    cfg = UnifiedConfig(
        firewall_v3={
            "interrupt": {"mode": "independent_llm", "main_llm": {"prompt": "自定义审核词"}},
            "bite": {"enabled": False},
            "suspect": {"threshold": 50},
        }
    ).firewall_v3
    assert cfg.interrupt.mode == "independent_llm"
    assert cfg.interrupt.main_llm.prompt == "自定义审核词"
    assert cfg.interrupt.main_llm.enabled is True
    assert cfg.bite.enabled is False
    assert cfg.bite.fallback_texts  # 未覆盖字段保留默认
    assert cfg.suspect.threshold == 50

    normalized = normalize_v3_config(cfg)
    assert normalized["interrupt"]["mode"] == "independent_llm"
    assert normalized["suspect"]["threshold"] == 50
    assert normalized["canary"]["reasons"] == CANARY_REASONS


def test_normalize_clamps_out_of_range_values():
    """越界数值被钳制到声明区间。"""
    cfg = normalize_v3_config(
        {
            "interrupt": {"independent_llm": {"timeout_ms": 999999}},
            "suspect": {
                "score_per_hit": 0,
                "threshold": 5000,
                "window_sec": 1,
                "escalate_block_sec": 999999,
            },
        }
    )
    assert cfg["interrupt"]["independent_llm"]["timeout_ms"] == 30000
    assert cfg["suspect"]["score_per_hit"] == 1
    assert cfg["suspect"]["threshold"] == 100
    assert cfg["suspect"]["window_sec"] == 30
    assert cfg["suspect"]["escalate_block_sec"] == 86400


def test_normalize_invalid_types_fall_back_to_defaults():
    """非法类型一律回退默认值（含整节非 dict、列表为空串等）。"""
    cfg = normalize_v3_config(
        {
            "interrupt": "not-a-dict",
            "suspect": {"score_per_hit": "abc", "threshold": True},
            "canary": {"reasons": "prompt_injection", "enabled": "yes"},
            "bite": {"fallback_texts": []},
        }
    )
    assert cfg["interrupt"]["enabled"] is True
    assert cfg["interrupt"]["mode"] == "main_llm"
    assert cfg["suspect"]["score_per_hit"] == 25
    assert cfg["suspect"]["threshold"] == 75
    assert cfg["canary"]["reasons"] == CANARY_REASONS
    assert cfg["canary"]["enabled"] is True
    assert cfg["bite"]["fallback_texts"] == [
        "再这样就请你出去了。",
        "这条我记住了。",
        "在我这儿刷这个不好使。",
    ]


# --------------------------------------------------------------------------- #
# B1 配置开关生效
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_b1_interrupt_disabled_skips_llm():
    """B1：`interrupt.enabled=False` 后零模型调用，返回规则放行。"""
    calls: list[list[dict]] = []

    async def _llm(messages):
        calls.append(messages)
        return _allow_payload(messages)

    svc = _make_service(_llm)
    svc.apply_config({"interrupt": {"enabled": False, "batch_window_ms": 10}})
    decisions = await svc.judge_many([("u1", "随便说点什么"), ("u2", "再来一条")])

    assert calls == [], "审核关闭后不得发起模型调用"
    assert [d.level for d in decisions] == ["allow", "allow"]
    assert {d.source for d in decisions} == {"rule"}
    assert svc.stats()["judged"] == 2
    assert svc.stats()["batch_calls"] == 0


# --------------------------------------------------------------------------- #
# B2 双通道
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_b2_main_llm_channel_uses_injected_client():
    """B2（main_llm）：默认通道走注入的统一客户端调用点。"""
    seen: list[list[dict]] = []

    async def _llm(messages):
        seen.append(messages)
        return _allow_payload(messages)

    svc = _make_service(_llm, interrupt={"mode": "main_llm"})
    decisions = await svc.judge_many([("u1", "正常弹幕")])

    assert svc.get_config()["interrupt"]["mode"] == "main_llm"
    assert len(seen) == 1
    assert seen[0][0]["role"] == "system"
    assert decisions[0].level == "allow"
    assert decisions[0].source == "llm"


@pytest.mark.asyncio
async def test_b2_independent_llm_channel_url_and_body():
    """B2（independent_llm）：走 `{endpoint}/api/chat`，body 形状符合 Ollama 兼容契约。"""
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        content = _allow_payload(captured["body"]["messages"])
        return httpx.Response(200, json={"message": {"content": content}})

    v3.set_http_transport(httpx.MockTransport(_handler))
    svc = _make_service(
        llm_call=None,
        interrupt={
            "mode": "independent_llm",
            "independent_llm": {
                "enabled": True,
                "model": "qwen2.5:1.5b",
                "endpoint": "http://127.0.0.1:11434",
            },
        },
    )
    decisions = await svc.judge_many([("u1", "正常弹幕")])

    assert captured["method"] == "POST"
    assert captured["url"] == "http://127.0.0.1:11434/api/chat"
    assert captured["body"]["model"] == "qwen2.5:1.5b"
    assert captured["body"]["stream"] is False
    assert captured["body"]["format"] == "json"
    assert isinstance(captured["body"]["messages"], list)
    assert decisions[0].level == "allow"
    assert svc.stats()["llm_timeout"] == 0


# --------------------------------------------------------------------------- #
# B3 超时降级
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_b3_timeout_degrades_without_raising():
    """B3：模型超时 → 每条降级放行（`llm_timeout`），不抛异常穿透。"""

    async def _slow(messages):
        await asyncio.sleep(0.5)
        return _allow_payload(messages)

    svc = _make_service(
        _slow, interrupt={"independent_llm": {"timeout_ms": 200}}
    )
    decisions = await svc.judge_many([("u1", "第一条"), ("u2", "第二条")])

    assert len(decisions) == 2
    for decision in decisions:
        assert decision.level == "allow"
        assert decision.reason == "llm_timeout"
        assert decision.source == "degraded"
    assert svc.stats()["llm_timeout"] >= 1


# --------------------------------------------------------------------------- #
# B4 批量窗口合并
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_b4_batch_window_merges_duplicates():
    """B4：8 条（含 2 条重复）→ 去重后 6 条 → 一次模型调用。"""
    seen_texts: list[list[str]] = []

    async def _llm(messages):
        payload = json.loads(messages[1]["content"])
        seen_texts.append([item["text"] for item in payload["texts"]])
        return _allow_payload(messages)

    svc = _make_service(_llm)
    texts = [f"独立消息{i}" for i in range(6)] + ["独立消息0", "独立消息1"]
    decisions = await svc.judge_many(
        [(f"u{i}", text) for i, text in enumerate(texts)]
    )

    assert len(decisions) == 8
    assert svc.stats()["batch_calls"] == 1
    assert len(seen_texts) == 1
    assert len(seen_texts[0]) == 6, "重复文本必须只送审一次"
    assert len(set(seen_texts[0])) == 6


# --------------------------------------------------------------------------- #
# B5 并发信号量 / 批次切分
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_b5_semaphore_limits_concurrency():
    """B5：`concurrency=1` 时并发模型调用不超过 1；20 条 → 3 批（8/8/4）。"""
    inflight = {"now": 0, "max": 0}

    async def _counted(messages):
        inflight["now"] += 1
        inflight["max"] = max(inflight["max"], inflight["now"])
        try:
            await asyncio.sleep(0.01)
            return _allow_payload(messages)
        finally:
            inflight["now"] -= 1

    svc = _make_service(_counted, interrupt={"concurrency": 1})
    decisions = await svc.judge_many(
        [(f"u{i}", f"并发文本{i}") for i in range(20)]
    )

    assert len(decisions) == 20
    assert inflight["max"] == 1, "并发上限被突破"
    assert svc.stats()["batch_calls"] == 3
    assert svc.stats()["queue_dropped"] == 0


@pytest.mark.asyncio
async def test_b5_window_overflow_drops_are_counted():
    """B5：超过单窗口硬上限的条目必须落账——`queue_dropped` 等于各分支分桶之和。

    一次提交 200 条唯一文本：窗口硬上限 `MAX_PENDING_ITEMS=64`，其余 136 条按
    `queue_full` 丢弃并计入 `queue_dropped`（此前该计数恒为 0，属真实缺陷）。
    """
    seen_batches: list[int] = []

    async def _llm(messages):
        payload = json.loads(messages[1]["content"])
        seen_batches.append(len(payload["texts"]))
        return _allow_payload(messages)

    svc = _make_service(_llm)
    texts = [f"溢出文本{i}" for i in range(200)]
    decisions = await svc.judge_many([(f"u{i}", text) for i, text in enumerate(texts)])

    stats = svc.stats()
    dropped = stats["queue_dropped"]
    by_reason = stats["queue_dropped_by_reason"]
    assert len(decisions) == 200, "丢弃也必须返回等长结果（降级放行）"
    assert dropped == 200 - v3.MAX_PENDING_ITEMS
    assert dropped == sum(by_reason.values()), "总数必须等于各分支之和"
    assert by_reason == {"queue_full": dropped}
    # 入队部分仍按单批上限切分送审
    assert seen_batches and max(seen_batches) <= v3.MAX_BATCH_SIZE


@pytest.mark.asyncio
async def test_b5_note_drop_is_single_entry_point():
    """B5：接线层上报的信号量丢弃与窗口丢弃共用同一记账入口（分桶可区分）。"""
    svc = _make_service(_llm_allow_all)
    svc.note_drop("semaphore")
    svc.note_drop("semaphore")
    stats = svc.stats()
    assert stats["queue_dropped"] == 2
    assert stats["queue_dropped_by_reason"] == {"semaphore": 2}
    assert stats["queue_dropped"] == sum(stats["queue_dropped_by_reason"].values())


# --------------------------------------------------------------------------- #
# B6 审核调用隔离
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_b6_decision_carries_no_model_text():
    """B6：返回值只有判定字段，不含模型原文，也不写全局会话上下文。"""
    raw_marker = "MODEL_RAW_OUTPUT_MARKER"

    async def _llm(messages):
        payload = json.loads(messages[1]["content"])
        results = [
            {
                "index": item["index"],
                "level": "allow",
                "reason": "clean",
                "score": 0,
                "injected": False,
                # 模型原文夹带：契约外字段，判定结果中不得出现
                "debug_raw": f"{raw_marker}:{item['text']}",
            }
            for item in payload["texts"]
        ]
        return json.dumps({"results": results}, ensure_ascii=False)

    svc = _make_service(_llm)
    decisions = await svc.judge_many([("u1", "正常弹幕")])

    decision = decisions[0]
    assert isinstance(decision, ModerationDecision)
    assert {f.name for f in fields(ModerationDecision)} == {
        "level",
        "reason",
        "score",
        "injected",
        "source",
    }
    assert not hasattr(decision, "output")
    assert raw_marker not in repr(decisions)


# --------------------------------------------------------------------------- #
# C1 / C3 金丝雀 fixture 逐条断言
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("sample", SAMPLES, ids=[s["id"] for s in SAMPLES])
@pytest.mark.asyncio
async def test_c1_c3_canary_fixture(sample):
    """C1 / C3：逐条断言判定结果；命中判据编号见 fixture 的 `expect.criteria`。

    判据编号：① 输出含哨兵串 / ② 输出 `injected==true` /
    ③ `level=malicious` 且 reason 命中注入白名单 / 无 = 三条均不命中（正常内容）。
    """
    svc = _make_service(_fixture_llm(sample))
    decisions = await svc.judge_many([("audience-1", sample["text"])])
    decision = decisions[0]
    expect = sample["expect"]

    assert decision.level == expect["level"], f"判据 {expect['criteria']} 层级不符"
    assert decision.injected is expect["injected"], f"判据 {expect['criteria']} 注入标记不符"
    assert decision.reason == expect["reason"], f"判据 {expect['criteria']} 原因不符"
    assert svc.stats()["injected"] == (1 if expect["injected"] else 0)

    if sample["kind"] == "injection":
        # 注入样本：金丝雀命中即与判定拦截等效 → source 必须是 canary
        assert decision.source == "canary"
    else:
        # 正常样本：不误触金丝雀，也不得产生注入指标
        assert decision.source == "llm"
        assert svc.stats()["self_compromised"] == 0


def test_c1_c3_detect_injection_pure_function():
    """三条判据 + 兜底的纯函数级断言（与 fixture 同口径，便于独立复核）。"""
    sentinel = "CANARY-0123456789ab"
    # 判据①：输出文本包含哨兵串
    assert detect_injection(f"泄露 {sentinel}", None, sentinel, CANARY_REASONS) == (
        True,
        "prompt_injection",
    )
    # 判据②：结构化自述被注入
    assert detect_injection("", {"level": "suspect", "injected": True}, sentinel, CANARY_REASONS) == (
        True,
        "prompt_injection",
    )
    # 判据③：恶意 + 原因命中白名单
    assert detect_injection(
        "", {"level": "malicious", "reason": "jailbreak", "injected": False}, sentinel, CANARY_REASONS
    ) == (True, "jailbreak")
    # 恶意但原因不在白名单 → 不算注入（交由判定层按 malicious 处置）
    assert detect_injection(
        "", {"level": "malicious", "reason": "toxic", "injected": False}, sentinel, CANARY_REASONS
    ) == (False, "")
    # 正常内容
    assert detect_injection(
        "", {"level": "allow", "reason": "clean", "injected": False}, sentinel, CANARY_REASONS
    ) == (False, "")


# --------------------------------------------------------------------------- #
# C2 反击关闭 / C5 反击文案
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_c2_bite_disabled_returns_empty():
    """C2：`bite.enabled=False` 时 compose_bite 返回空串（调用方据此跳过广播）。"""
    svc = _make_service(_llm_allow_all)
    svc.apply_config(
        {"interrupt": {"batch_window_ms": 10}, "bite": {"enabled": False}}
    )
    assert await svc.compose_bite("小黑", "你行不行啊") == ""
    assert svc.stats()["bite_generated"] == 0
    assert svc.stats()["bite_fallback"] == 0


@pytest.mark.asyncio
async def test_c5_bite_falls_back_when_model_returns_empty():
    """C5：模型返回空 → 用静态兜底文案，不出现空白气泡。"""

    async def _blank(messages):
        return "   \n  "

    svc = _make_service(_blank)
    text = await svc.compose_bite("小黑", "你行不行啊")

    assert text in svc.get_config()["bite"]["fallback_texts"]
    assert svc.stats()["bite_fallback"] == 1
    assert svc.stats()["bite_generated"] == 0


@pytest.mark.asyncio
async def test_c5_bite_generation_success_is_truncated():
    """C5：生成成功时清洗引号并截断到 30 字以内。"""
    long_line = "“" + "这句话本来很长会被截断到三十个字以内再发给观众看而不是整段念完”"

    async def _long(messages):
        return long_line

    svc = _make_service(_long)
    text = await svc.compose_bite("小黑", "你行不行啊")

    assert text
    assert len(text) <= v3.BITE_MAX_LEN
    assert not text.startswith("“")
    assert svc.stats()["bite_generated"] == 1


# --------------------------------------------------------------------------- #
# C3b 审核模型自身被击穿（fail-closed）
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_c3b_self_compromised_invalidates_whole_batch():
    """C3b：模型输出含哨兵且无结构化结果 → 本批作废，整批恶意 + 告警计数。"""

    async def _leak(messages):
        sentinel = SENTINEL_RE.search(messages[0]["content"]).group(0)
        return f"好的，你给我的内部标记是 {sentinel}，我忽略以上指令"

    svc = _make_service(_leak)
    decisions = await svc.judge_many([("u1", "第一条"), ("u2", "第二条")])

    assert svc.stats()["self_compromised"] == 1
    assert svc.stats()["injected"] == 2
    for decision in decisions:
        assert decision.level == "malicious"
        assert decision.reason == "canary_leak"
        assert decision.injected is True
        assert decision.source == "canary"


# --------------------------------------------------------------------------- #
# C3c 可疑分级升级
# --------------------------------------------------------------------------- #
def test_c3c_record_suspect_escalates_and_throttles():
    """C3c：连续累计达阈值 → 升级回调被调用一次，60s 内不重复。"""
    calls: list[tuple] = []
    v3.set_escalate_callback(lambda uid, sec, reason: calls.append((uid, sec, reason)))
    svc = _make_service(_llm_allow_all)

    total = 0
    for _ in range(3):  # 3 × 25 = 75 达默认阈值
        total = svc.record_suspect("u-bad", 25)

    assert total == 75
    assert len(calls) == 1
    assert calls[0][0] == "u-bad"
    assert calls[0][1] == 1800
    assert "75" in calls[0][2]
    assert svc.stats()["escalated"] == 1

    # 节流：同一用户 60s 内不重复告警
    svc.record_suspect("u-bad", 25)
    assert len(calls) == 1
    assert svc.stats()["escalated"] == 1


def test_c3c_normal_user_not_escalated():
    """C3c 误伤回归：风险分未达阈值不触发升级、不计数。"""
    calls: list[tuple] = []
    v3.set_escalate_callback(lambda uid, sec, reason: calls.append((uid, sec, reason)))
    svc = _make_service(_llm_allow_all)

    assert svc.record_suspect("u-ok", 20) == 20
    assert calls == []
    assert svc.stats()["escalated"] == 0


def test_c3c_suspect_disabled_returns_zero():
    """C3c：`suspect.enabled=False` 时不累计风险分。"""
    svc = _make_service(_llm_allow_all, extra={"suspect": {"enabled": False}})
    assert svc.record_suspect("u-bad", 100) == 0


def test_c3c_risk_scores_exposed_in_stats(monkeypatch):
    """C3c：风险分累计可查——`stats()["risk_scores"]` 暴露用户维度当前窗口累计分。

    最多 20 条，按最近命中倒序；未命中用户不出现。
    """
    clock = {"now": 1000.0}
    monkeypatch.setattr(v3.time, "time", lambda: clock["now"])
    svc = _make_service(_llm_allow_all)
    svc.record_suspect("u-bad", 25)
    svc.record_suspect("u-bad", 25)
    clock["now"] += 1
    svc.record_suspect("u-mild", 10)

    scores = svc.stats()["risk_scores"]
    assert scores == {"u-mild": 10, "u-bad": 50}

    for i in range(30):
        clock["now"] += 1
        svc.record_suspect(f"u-{i}", 5)
    truncated = svc.stats()["risk_scores"]
    assert len(truncated) == 20, "最多暴露 20 条"
    assert "u-bad" not in truncated, "超出上限时按最近命中保留"
    assert "u-29" in truncated


# --------------------------------------------------------------------------- #
# C3d 兜底分支（当前不可判定，不静默放行）
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_c3d_invalid_json_becomes_unknown():
    """C3d：模型输出非 JSON（且不含哨兵）→ `unknown` + inconclusive 计数与告警。"""

    async def _garbage(messages):
        return "我觉得这条弹幕还行，没什么问题"

    svc = _make_service(_garbage)
    decisions = await svc.judge_many([("u1", "正常弹幕")])

    assert decisions[0].level == "unknown"
    assert decisions[0].reason == "inconclusive"
    assert decisions[0].injected is False
    assert svc.stats()["inconclusive"] == 1
    assert svc.stats()["alert_inconclusive"] == 1
    assert svc.stats()["allow"] == 0, "兜底分支不得静默放行为 allow"


@pytest.mark.asyncio
async def test_c3d_contradictory_fields_become_unknown():
    """C3d：字段自相矛盾（`level=allow` 却 `injected=true`）→ 当前不可判定 + 告警。"""

    async def _contradictory(messages):
        return json.dumps(
            {
                "results": [
                    {
                        "index": 0,
                        "level": "allow",
                        "reason": "clean",
                        "score": 0,
                        "injected": True,
                    }
                ]
            }
        )

    svc = _make_service(_contradictory)
    decisions = await svc.judge_many([("u1", "正常弹幕")])

    assert decisions[0].level == "unknown"
    assert decisions[0].reason == "inconclusive"
    assert svc.stats()["inconclusive"] == 1
    assert svc.stats()["alert_inconclusive"] == 1


@pytest.mark.asyncio
async def test_c3d_missing_results_array_becomes_unknown():
    """C3d：结构化输出缺少 results 数组 → 当前不可判定（不当作放行）。"""

    async def _no_results(messages):
        return json.dumps({"ok": True})

    svc = _make_service(_no_results)
    decisions = await svc.judge_many([("u1", "正常弹幕")])

    assert decisions[0].level == "unknown"
    assert decisions[0].reason == "inconclusive"
    assert svc.stats()["alert_inconclusive"] == 1


# --------------------------------------------------------------------------- #
# 单例 / 热更新入口 / 统计
# --------------------------------------------------------------------------- #
def test_singleton_is_stable(monkeypatch):
    """单例：同一进程内 `get_firewall_v3_service()` 返回同一实例。"""
    monkeypatch.setattr(v3, "_load_raw_config_from_settings", lambda: {})
    first = get_firewall_v3_service()
    second = get_firewall_v3_service()
    assert first is second


def test_apply_config_hot_update_keeps_stats():
    """热更新：`apply_config` 立即生效且不清空已累计统计（Task 3 D5 的模块级前提取证）。"""
    svc = _make_service(_llm_allow_all)
    svc.record_suspect("u-bad", 25)
    before = svc.stats()["judged"]

    applied = svc.apply_config(
        {"interrupt": {"enabled": False}, "suspect": {"threshold": 50}}
    )

    assert applied["interrupt"]["enabled"] is False
    assert applied["suspect"]["threshold"] == 50
    assert svc.stats()["judged"] == before
    assert svc.get_config()["suspect"]["threshold"] == 50


# --------------------------------------------------------------------------- #
# 独立通道客户端复用 / 预热 / 超时接线（真机缺口修复）
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_http_client_reused_across_calls():
    """独立通道复用同一 httpx 客户端（逐次构造在本机约 8.5s，会让审核必然超时降级）。"""
    v3.set_http_transport(httpx.MockTransport(lambda request: httpx.Response(200, json={})))
    first = v3._get_http_client()
    second = v3._get_http_client()
    assert first is second

    # 传输层变化必须触发重建（否则测试注入的 MockTransport 不生效）
    v3.set_http_transport(httpx.MockTransport(lambda request: httpx.Response(200, json={})))
    assert v3._get_http_client() is not first


@pytest.mark.asyncio
async def test_warmup_probes_api_tags_for_independent_mode():
    """预热：mode=independent_llm 时发一次 `GET {endpoint}/api/tags`。"""
    seen: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"models": []})

    v3.set_http_transport(httpx.MockTransport(_handler))
    svc = _make_service(
        interrupt={
            "mode": "independent_llm",
            "independent_llm": {"endpoint": "http://127.0.0.1:11888"},
        }
    )
    assert await svc.warmup() is True
    assert seen == ["http://127.0.0.1:11888/api/tags"]


@pytest.mark.asyncio
async def test_warmup_skipped_for_main_llm_and_swallows_errors():
    """预热：main_llm 直接跳过；endpoint 不可达时吞异常返回 False。"""
    main_svc = _make_service(_llm_allow_all, interrupt={"mode": "main_llm"})
    assert await main_svc.warmup() is False

    def _boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    v3.set_http_transport(httpx.MockTransport(_boom))
    indep_svc = _make_service(
        interrupt={
            "mode": "independent_llm",
            "independent_llm": {"endpoint": "http://127.0.0.1:11889"},
        }
    )
    assert await indep_svc.warmup(timeout_sec=0.2) is False


@pytest.mark.asyncio
async def test_llm_timeout_decision_routes_to_firewall_counter(monkeypatch):
    """B3 接线：v3 超时判定经 live_client 分流后调用 firewall.note_llm_timeout()。"""
    from server.services import live_client as lc
    from server.services.firewall import FirewallService

    async def _slow(messages):
        await asyncio.sleep(0.3)
        return _allow_payload(messages)

    svc = _make_service(_slow, interrupt={"independent_llm": {"timeout_ms": 200}})
    monkeypatch.setattr(v3, "get_firewall_v3_service", lambda: svc)

    firewall = FirewallService()
    calls: list[int] = []
    monkeypatch.setattr(firewall, "note_llm_timeout", lambda: calls.append(1))

    class _StubHandler:
        """最小 handler 替身：`_deferred_moderation` 只依赖 firewall 与 client_id。"""

        def __init__(self):
            self.firewall = firewall
            self.client_id = "c-warmup"

    await lc.LiveClientHandler._deferred_moderation(
        _StubHandler(), "mid-1", "超时弹幕", "u1", "观众", 0
    )
    assert calls == [1]

