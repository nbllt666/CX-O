"""T6 独立语义评价 / JEV 问题集测试。

覆盖清单（对应 tasks.md Task 6 TR-6.1/6.2 与 ``t6_jev_questions.md`` §5/§6/§7/§14.6/§15）：

| 组 | 覆盖点 |
|---|---|
| 问题库 | 24 问加载、type 分布、9 图像题、meta 双向覆盖、K 一致、jevQuestion 契约 |
| 轮换 | offset 可复现、attempt_index 均衡、回映/展示互逆、question_id 与短语不变 |
| 在线子集 | ≤2 问、只取双轨题、图像题未校准不入池、join 预算收口 |
| JEV 客户端 | 概率归一（1e-5）、choice=argmax、轮换回映、E 6 位、noul 显式 yes、非法候选 |
| 评价故障 | 六类：超时 / 连接失败 / 非法 JSON / 越界 / 合法受限 JSON / 迟到 |
| 迟到保护 | state_version 过期丢弃、deadline 过期丢弃、重复 turn 不重复发布 |
| 图像题 | 未校准 skip（不发事件、不写中性）、五类门槛 reason、记账「已执行 N/24，skip M」 |
| 禁止项 | 层号/系数/向量（含嵌套）双层拦截、payload 无 STEER 字段 |

运行：``& 'c:\\CX-O\\py311\\Scripts\\python.exe' -m pytest -q tests/test_affect_evaluator.py``
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

import pytest

from server.autonomy.core.affect.evaluator import (
    ALLOWED_FIELDS,
    AppraisalEvaluator,
    AppraisalOutputError,
    EvaluatorConfig,
    SkipRecord,
    VisualGateContext,
    image_question_verdict,
    project_restricted_to_payload,
    validate_appraisal_output,
)
from server.autonomy.core.affect.events import EventStore
from server.autonomy.core.affect.jev_client import (
    JevClient,
    JevFormatError,
    quantize_score,
    validate_jev_result,
)
from server.autonomy.core.affect.questions import (
    QuestionBank,
    QuestionBankError,
    AttemptCounter,
    rotation_offset,
    select_online_subset,
)

BASE_TS = "2026-12-12T12:00:00Z"
NOW = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)


# ================================================================ 夹具与工具
@pytest.fixture(scope="module")
def bank() -> QuestionBank:
    """加载随包 24 问题库（含 schema 校验）。"""
    return QuestionBank.load()


class FakeTime:
    """可控时钟：单调时钟与 UTC 墙钟同步推进，避免真实等待。"""

    def __init__(self) -> None:
        """以固定基准时间起算。"""
        self.mono = 0.0
        self.wall = NOW

    def monotonic(self) -> float:
        """返回伪单调时间（秒）。"""
        return self.mono

    def utcnow(self) -> datetime:
        """返回伪墙钟时间。"""
        return self.wall

    def advance_ms(self, ms: float) -> None:
        """同时推进单调与墙钟。"""
        self.mono += ms / 1000.0
        self.wall += timedelta(milliseconds=ms)


def valid_appraisal(**overrides: Any) -> dict[str, Any]:
    """构造一份合法受限评价（样本 ``valid`` 的等价物）。"""
    payload: dict[str, Any] = {
        "need_relevance": {"curiosity": 0.72, "competence": 0.35},
        "goal_state": "facilitated",
        "goal_target": "解释当前报错原因",
        "valence": 0.31,
        "arousal": 0.44,
        "control": 0.62,
        "certainty": 0.55,
        "confidence": 0.68,
        "reason": "用户连续追问同一报错并给出了完整堆栈，表明目标明确且进展正向",
    }
    payload.update(overrides)
    return payload


def calibrated_evidence(**overrides: Any) -> dict[str, Any]:
    """一份通过五条门槛的服务端视觉证据。"""
    evidence: dict[str, Any] = {
        "visual_status": "calibrated",
        "vision_handle": "vh-1",
        "content_sha256": "sha-image-1",
        "calibration_passed": True,
        "calibration_registry_version": "reg-v1",
        "evaluation_set_version": "eval-v1",
        "issued_at": "2026-12-12T11:00:00Z",
        "expires_at": "2026-12-12T13:00:00Z",
        "fixture": False,
    }
    evidence.update(overrides)
    return evidence


_DEFAULT_EVIDENCE = object()


def visual_context(evidence: Any = _DEFAULT_EVIDENCE, **overrides: Any) -> VisualGateContext:
    """构造与 ``calibrated_evidence`` 配套的门槛上下文（显式传 None 表示无证据）。"""
    resolved = calibrated_evidence() if evidence is _DEFAULT_EVIDENCE else evidence
    kwargs: dict[str, Any] = {
        "visual_evidence": None if resolved is None else dict(resolved),
        "request_image_sha256": "sha-image-1",
        "vision_encode_calls": 1,
        "trusted_registry_versions": ("reg-v1",),
        "registry_eval_set_version": "eval-v1",
    }
    kwargs.update(overrides)
    return VisualGateContext(**kwargs)


def make_evaluator(
    bank: QuestionBank,
    call,
    *,
    time: FakeTime | None = None,
    **kwargs: Any,
) -> AppraisalEvaluator:
    """构造评价器（默认冻结时间、无外部状态推进）。"""
    fake_time = time or FakeTime()
    kwargs.setdefault("clock", fake_time.monotonic)
    kwargs.setdefault("utcnow", fake_time.utcnow)
    return AppraisalEvaluator(bank=bank, call_evaluator=call, **kwargs)


# ================================================================ 问题库
def test_question_bank_loads_24_fixed_questions(bank: QuestionBank) -> None:
    """24 问固定夹具：24/24 唯一、8/8/8、9 个图像题、通过 jevQuestion 契约。"""
    assert len(bank.questions) == 24
    assert len({q.question_id for q in bank.questions}) == 24
    assert bank.type_counts == {"choice": 8, "noul": 8, "score": 8}
    assert len(bank.image_question_ids) == 9
    assert bank.schema_validated is True
    assert bank.bank_revision == "r2-2026-12-12"
    assert len(bank.text_surrogates) == 3


def test_question_bank_meta_is_bidirectional_and_k_consistent(bank: QuestionBank) -> None:
    """question_meta 与 questions 双向覆盖，K = 候选数，8 need / 4 情绪维度全覆盖。"""
    ids = {q.question_id for q in bank.questions}
    assert set(bank.question_meta) == ids
    for question in bank.questions:
        assert question.meta.k == question.k
        assert len({c.value for c in question.candidates}) == question.k
    needs = {need for meta in bank.question_meta.values() for need in meta.need_ids}
    dims = {dim for meta in bank.question_meta.values() for dim in meta.affect_dims}
    assert needs == {
        "curiosity",
        "social_need",
        "creative_drive",
        "fatigue",
        "belonging",
        "competence",
        "autonomy",
        "safety",
    }
    assert dims == {"valence", "arousal", "control", "certainty"}


def test_question_registry_exposes_need_ids(bank: QuestionBank) -> None:
    """``question_registry`` 供 T5 建 episode 使用（T6 归属）。"""
    registry = bank.question_registry()
    assert set(registry) == {q.question_id for q in bank.questions}
    assert registry["q-c03"] == ("social_need", "belonging")
    assert all(entries for entries in registry.values())


def test_unknown_question_is_rejected(bank: QuestionBank) -> None:
    """未知题号 fail-closed，不得静默跳过。"""
    with pytest.raises(QuestionBankError):
        bank.question("q-x99")


# ================================================================ 轮换
def test_rotation_offset_is_reproducible(bank: QuestionBank) -> None:
    """同一 attempt_index / seed 必得同一 offset；无 seed 且无计数时拒绝。"""
    question = bank.question("q-c01")
    assert rotation_offset(question.question_id, question.k, attempt_index=0) == 0
    assert rotation_offset(question.question_id, question.k, attempt_index=5) == 1
    assert rotation_offset(question.question_id, question.k, rotation_seed="seed-a") == rotation_offset(
        question.question_id, question.k, rotation_seed="seed-a"
    )
    with pytest.raises(QuestionBankError):
        rotation_offset(question.question_id, question.k)


def test_rotation_is_balanced_over_attempts(bank: QuestionBank) -> None:
    """``offset = attempt_index mod K``：N=K*3 次后每个候选在每个位置出现次数差 ≤1。"""
    question = bank.question("q-c01")
    histogram = {value: {position: 0 for position in range(question.k)} for value in question.canonical_values}
    counter = AttemptCounter()
    for _ in range(question.k * 3):
        offset = counter.offset_for(question)
        presented = question.presented(offset)
        for item in presented:
            histogram[item.value][item.position] += 1
        counter.advance(question.question_id)
    for value, positions in histogram.items():
        counts = list(positions.values())
        assert max(counts) - min(counts) <= 1, f"{value} 位置分布不均衡：{counts}"


def test_rotation_keeps_question_semantics_and_remap_is_inverse(bank: QuestionBank) -> None:
    """轮换只换展示位置：question_id/短语/K 不变；展示↔规范回映互逆。"""
    question = bank.question("q-c04")
    offset = 3
    presented = question.presented(offset)
    assert {item.value for item in presented} == set(question.canonical_values)
    assert [item.label for item in presented] == ["A", "B", "C", "D"]
    assert presented[0].value == question.candidates[3].value

    canonical = question.remap_to_canonical([0.1, 0.2, 0.3, 0.4], offset)
    assert canonical == pytest.approx((0.2, 0.3, 0.4, 0.1))
    # 反算：p_presented[i] = p_canonical[(i + offset) % K]
    back = [canonical[(index + offset) % question.k] for index in range(question.k)]
    assert back == pytest.approx([0.1, 0.2, 0.3, 0.4])


def test_candidate_block_renders_letters_and_phrases(bank: QuestionBank) -> None:
    """候选块渲染为「{letter}. {phrase}」，不是 token id / 单字母。"""
    block = bank.question("q-n01").candidate_block(1)
    assert block.splitlines()[0].startswith("A. no")
    assert block.splitlines()[1].startswith("B. yes")


# ================================================================ 在线子集
def test_online_subset_is_at_most_two(bank: QuestionBank) -> None:
    """在线子集每轮 ≤2 题，且全部来自双轨池。"""
    subset = select_online_subset(bank, calibration_passed=False)
    assert 0 < len(subset) <= 2
    assert all(q.meta.execution_track == "both" for q in subset)
    assert not any(q.meta.is_image for q in subset)


def test_online_subset_respects_calibration_and_budget(bank: QuestionBank) -> None:
    """未校准图像题不入池；join 预算不足时返回空集（本轮 0 题，不是失败）。"""
    assert all(not q.meta.is_image for q in select_online_subset(bank, calibration_passed=False))
    calibrated = select_online_subset(bank, calibration_passed=True)
    assert all(q.meta.execution_track == "both" for q in calibrated)

    slow = select_online_subset(bank, calibration_passed=False, per_question_ms=80.0)
    assert len(slow) == 1
    none_fits = select_online_subset(bank, calibration_passed=False, per_question_ms=200.0)
    assert none_fits == ()
    assert len(bank.offline_questions) == 24


# ================================================================ JEV 客户端
def test_jev_client_normalizes_probabilities_and_choice(bank: QuestionBank) -> None:
    """choice-token 分数 → 候选短语概率（归一化）+ choice=argmax。"""
    question = bank.question("q-c01")
    client = JevClient(
        lambda prompt, tokens: [0.1, 2.0, 0.3, 0.5],
        model_revision="qwen3.6-35b-a3b/q4_k_xl@rev1",
        bank=bank,
        clock=lambda: 0.0,
    )
    outcome = client.evaluate(question, turn_id="turn-1", attempt_index=0)
    assert outcome.ok and outcome.result is not None
    payload = outcome.result.to_dict()
    assert set(payload["probabilities"]) == set(question.canonical_values)
    assert abs(math.fsum(payload["probabilities"].values()) - 1.0) <= 1e-5
    assert payload["choice"] == "换个角度"
    assert payload["type"] == "choice"
    assert payload["head_version"].endswith("@uncalibrated")
    assert outcome.to_appraisal_payload()["source"] == "jev"
    assert outcome.to_appraisal_payload()["probabilities_source"] == "model"


def test_jev_client_remaps_probabilities_after_rotation(bank: QuestionBank) -> None:
    """展示顺序不同，但概率键仍是规范短语；回映后 argmax 指向正确短语。"""
    question = bank.question("q-c02")
    scores = [3.0, 0.1, 0.1, 0.1]  # 展示位 0 = canonical[(0+offset)%K] 最大
    client = JevClient(lambda prompt, tokens: scores, model_revision="m", bank=bank, clock=lambda: 0.0)
    outcome = client.evaluate(question, turn_id="turn-2", attempt_index=2)
    assert outcome.ok and outcome.result is not None
    offset = outcome.result.rotation_offset
    expected = question.candidates[offset].value
    assert outcome.result.choice == expected
    assert outcome.result.to_dict()["choice"] == expected


def test_jev_client_noul_requires_explicit_yes(bank: QuestionBank) -> None:
    """Noul 必须同时给 yes/no 并显式 choice；平局取 no。"""
    question = bank.question("q-n01")
    ok_client = JevClient(lambda p, t: {"yes": 0.9, "no": 0.1}, model_revision="m", bank=bank, clock=lambda: 0.0)
    outcome = ok_client.evaluate(question, turn_id="turn-n1", attempt_index=0)
    assert outcome.ok and outcome.result is not None
    assert outcome.result.to_dict()["choice"] == "yes"
    assert set(outcome.result.to_dict()["probabilities"]) == {"yes", "no"}

    tie_client = JevClient(lambda p, t: {"yes": 0.5, "no": 0.5}, model_revision="m", bank=bank, clock=lambda: 0.0)
    tie = tie_client.evaluate(question, turn_id="turn-n2", attempt_index=0)
    assert tie.ok and tie.result is not None
    assert tie.result.choice == "no"
    assert tie.result.tie_at_max is True

    missing_yes = JevClient(lambda p, t: {"yes": 0.0}, model_revision="m", bank=bank, clock=lambda: 0.0)
    degraded = missing_yes.evaluate(question, turn_id="turn-n3", attempt_index=0)
    assert degraded.failure is not None
    assert degraded.failure.error_code == "jev_invalid_output"
    assert "probabilities" not in degraded.to_appraisal_payload()


def test_jev_client_score_expected_uses_six_decimals(bank: QuestionBank) -> None:
    """Score 的 E = Σ(k·p_k)，``ROUND_HALF_UP`` 保留 6 位，且能通过复算断言。"""
    question = bank.question("q-s01")
    scores = [0.1, 0.2, 0.4, 0.2, 0.1]
    client = JevClient(lambda p, t: scores, model_revision="m", bank=bank, clock=lambda: 0.0)
    outcome = client.evaluate(question, turn_id="turn-s1", attempt_index=0)
    assert outcome.ok and outcome.result is not None
    payload = outcome.result.to_dict()
    probabilities = list(payload["probabilities"].values())
    raw = math.fsum(index * probability for index, probability in enumerate(probabilities))
    assert payload["score_expected"] == pytest.approx(quantize_score(raw))
    assert abs(payload["score_expected"] - raw) <= 5e-7
    # 银行家舍入会给出 0.039062（偶数），ROUND_HALF_UP 必须给出 0.039063
    assert quantize_score(0.0390625) == 0.039063
    assert round(0.0390625, 6) == 0.039062


def test_jev_client_rejects_illegal_candidates_and_unnormalized(bank: QuestionBank) -> None:
    """非法候选键 / 概率和不为 1 一律降级为 jev_invalid_output。"""
    question = bank.question("q-c01")
    illegal = JevClient(
        lambda p, t: {"curious": 0.5, "calm": 0.5}, model_revision="m", bank=bank, clock=lambda: 0.0
    ).evaluate(question, turn_id="turn-i1", attempt_index=0)
    assert illegal.failure is not None
    assert illegal.failure.error_code == "jev_invalid_output"
    assert illegal.failure.failure_kind == "schema_mismatch"

    unnormalized = JevClient(
        lambda p, t: {"继续深入": 0.9, "换个角度": 0.9, "转移话题": 0.0, "暂停休息": 0.0},
        model_revision="m",
        bank=bank,
        clock=lambda: 0.0,
    ).evaluate(question, turn_id="turn-i2", attempt_index=0)
    assert unnormalized.failure is not None
    assert unnormalized.failure.degraded_reason == "out_of_range"
    assert "probabilities" not in unnormalized.to_appraisal_payload()


def test_jev_client_timeout_and_connection_failure(bank: QuestionBank) -> None:
    """超时 / 连接失败 → ``jev_unavailable`` + ``same_request_limited``，不带概率。"""
    question = bank.question("q-c01")
    fake = FakeTime()

    def slow_call(prompt, tokens):
        fake.advance_ms(300)
        return [1.0, 2.0, 3.0, 4.0]

    timed_out = JevClient(
        slow_call,
        model_revision="m",
        bank=bank,
        clock=fake.monotonic,
    ).evaluate(question, turn_id="turn-t1", attempt_index=0)
    assert timed_out.failure is not None
    assert timed_out.failure.error_code == "jev_unavailable"
    assert timed_out.failure.retry == "same_request_limited"
    assert timed_out.failure.degraded_reason == "timeout"
    assert timed_out.failure.probabilities_source == "fallback"
    assert "probabilities" not in timed_out.to_appraisal_payload()

    def boom(prompt, tokens):
        raise ConnectionError("evaluator down")

    down = JevClient(boom, model_revision="m", bank=bank, clock=lambda: 0.0).evaluate(
        question, turn_id="turn-t2", attempt_index=0
    )
    assert down.failure is not None
    assert down.failure.error_code == "jev_unavailable"
    assert down.failure.failure_kind == "connection_error"


def test_jev_client_suppresses_duplicate_request(bank: QuestionBank) -> None:
    """同一 ``(question, turn, round)`` 默认只允许一次调用。"""
    question = bank.question("q-c01")
    client = JevClient(lambda p, t: [1.0, 0.0, 0.0, 0.0], model_revision="m", bank=bank, clock=lambda: 0.0)
    first = client.evaluate(question, turn_id="turn-d1", generation_round=1, attempt_index=0)
    second = client.evaluate(question, turn_id="turn-d1", generation_round=1, attempt_index=0)
    assert first.ok
    assert second.failure is not None
    assert second.failure.failure_kind == "retry_suppressed"


def test_validate_jev_result_rejects_bad_choice_and_score() -> None:
    """口径校验独立可用：choice≠argmax、score 期望不符都必须拒绝。"""
    with pytest.raises(JevFormatError):
        validate_jev_result(
            {
                "question_id": "q-c01",
                "type": "choice",
                "probabilities": {"a": 0.2, "b": 0.8},
                "choice": "a",
            },
            question=None,
        )
    with pytest.raises(JevFormatError):
        validate_jev_result(
            {
                "question_id": "q-s01",
                "type": "score",
                "probabilities": {"a": 0.5, "b": 0.5},
                "score_expected": 9.0,
            },
            question=None,
        )


# ================================================================ 受限评价校验
def test_valid_restricted_output_publishes_jev_payload(bank: QuestionBank) -> None:
    """合法受限 JSON → ``source=independent_llm`` + ``probabilities_source=model`` + 投影概率和为 1。"""
    evaluator = make_evaluator(bank, lambda request: json.dumps(valid_appraisal(), ensure_ascii=False))
    outcome = evaluator.evaluate("q-c01", turn_id="turn-v1", generation_round=1, observed_state_version=3)
    assert outcome.status == "published" and outcome.publish is not None
    payload = outcome.publish.payload
    assert payload["source"] == "independent_llm"
    assert payload["probabilities_source"] == "model"
    assert payload["degraded"] is False
    assert abs(math.fsum(payload["probabilities"].values()) - 1.0) <= 1e-5
    assert payload["probabilities"]["positive"] == pytest.approx(0.31)
    assert payload["probabilities"]["negative"] == pytest.approx(0.0)
    assert payload["confidence"] == pytest.approx(0.68)
    assert evaluator.payload_schema_checked is True
    assert outcome.audit["producer"] == "independent_llm"
    assert set(ALLOWED_FIELDS) >= set(valid_appraisal())


def test_projection_is_lossy_and_bounded() -> None:
    """§9.3 投影：正/负/中性恒和为 1，arousal/control 等不进 payload。"""
    payload = project_restricted_to_payload(valid_appraisal(valence=-0.4), question_id="q-n02")
    assert payload["probabilities"]["positive"] == 0.0
    assert payload["probabilities"]["negative"] == pytest.approx(0.4)
    assert payload["probabilities"]["neutral"] == pytest.approx(0.6)
    assert "arousal" not in payload and "need_relevance" not in payload
    assert set(payload) <= {
        "source",
        "degraded",
        "question_id",
        "probabilities",
        "probabilities_source",
        "confidence",
        "intent_created",
    }


def test_invalid_json_degrades_without_probabilities(bank: QuestionBank) -> None:
    """非法 JSON → ``jev_invalid_output``，降级事件不带 probabilities。"""
    evaluator = make_evaluator(bank, lambda request: "curious: 0.7 / calm: 0.3")
    outcome = evaluator.evaluate("q-c02", turn_id="turn-j1", observed_state_version=1)
    assert outcome.status == "degraded" and outcome.publish is not None
    payload = outcome.publish.payload
    assert payload["reason"] == "jev_invalid_output"
    assert payload["probabilities_source"] == "deterministic_rule"
    assert "probabilities" not in payload
    assert outcome.audit["degraded_reason"] == "invalid_json"
    assert outcome.audit["retry"] == "no"


def test_out_of_range_degrades_with_out_of_range_reason(bank: QuestionBank) -> None:
    """越界（arousal=1.4）→ degraded_reason=out_of_range。"""
    evaluator = make_evaluator(bank, lambda request: valid_appraisal(arousal=1.4))
    outcome = evaluator.evaluate("q-c02", turn_id="turn-o1", observed_state_version=1)
    assert outcome.status == "degraded"
    assert outcome.audit["degraded_reason"] == "out_of_range"
    assert outcome.audit["failure_kind"] == "out_of_range"
    assert "probabilities" not in outcome.publish.payload


def test_forbidden_steer_fields_rejected_at_both_layers(bank: QuestionBank) -> None:
    """层号/系数/向量双层拦截：顶层与嵌套都要拒（FR-5 / AC-4）。"""
    evaluator = make_evaluator(bank, lambda request: valid_appraisal(alpha_abs=0.35))
    top = evaluator.evaluate("q-c05", turn_id="turn-f1", observed_state_version=1)
    assert top.status == "degraded"
    assert top.audit["failure_kind"] == "forbidden_field"

    nested = dict(valid_appraisal())
    nested["need_relevance"] = {"curiosity": {"alpha": 1}}
    nested_evaluator = make_evaluator(bank, lambda request: nested)
    deep = nested_evaluator.evaluate("q-c05", turn_id="turn-f2", observed_state_version=1)
    assert deep.status == "degraded"
    assert deep.audit["failure_kind"] == "forbidden_field"

    steer = dict(valid_appraisal())
    steer["steering_spec"] = {"layer": 12, "direction_vector": [0.1, 0.2]}
    with pytest.raises(AppraisalOutputError) as excinfo:
        validate_appraisal_output(json.dumps(steer, ensure_ascii=False), schema=bank.appraisal_schema)
    assert excinfo.value.kind == "forbidden_field"


@pytest.mark.parametrize(
    ("mutate", "expected_kind"),
    [
        (lambda p: p.pop("reason"), "missing_field"),
        (lambda p: p.update({"need_relevance": {}}), "empty_need_relevance"),
        (lambda p: p.update({"need_relevance": {"libido": 0.6}}), "unknown_need_key"),
        (lambda p: p.update({"goal_state": "unknown2"}), "schema_mismatch"),
        (lambda p: p.update({"reason": "x" * 513}), "schema_mismatch"),
    ],
)
def test_restricted_schema_rejects_bad_shapes(bank: QuestionBank, mutate, expected_kind: str) -> None:
    """缺字段 / 空 need_relevance / 未知 need / 非法枚举 / reason 超长均拒绝，且分类正确。"""
    payload = valid_appraisal()
    mutate(payload)
    with pytest.raises(AppraisalOutputError) as excinfo:
        validate_appraisal_output(payload, schema=bank.appraisal_schema)
    assert excinfo.value.kind == expected_kind


def test_unknown_top_level_field_is_rejected(bank: QuestionBank) -> None:
    """``additionalProperties=false``：候选之外的自由字段（如 ``probabilities``）拒收。"""
    payload = valid_appraisal()
    payload["probabilities"] = {"positive": 0.5}
    with pytest.raises(AppraisalOutputError) as excinfo:
        validate_appraisal_output(payload, schema=bank.appraisal_schema)
    assert excinfo.value.kind == "schema_mismatch"


def test_timeout_and_connection_failure_degrade(bank: QuestionBank) -> None:
    """独立评价超时 / 连接失败 → ``jev_unavailable``（同 request 至多一次）。"""
    fake = FakeTime()

    def slow(request):
        fake.advance_ms(1300)
        return valid_appraisal()

    evaluator = make_evaluator(bank, slow, time=fake)
    timed_out = evaluator.evaluate("q-c02", turn_id="turn-to1", observed_state_version=0)
    assert timed_out.status == "degraded"
    assert timed_out.publish is not None
    assert timed_out.publish.payload["reason"] == "jev_unavailable"
    assert "probabilities" not in timed_out.publish.payload
    assert timed_out.audit["retry"] == "same_request_limited"

    def boom(request):
        raise ConnectionError("vlm down")

    down = make_evaluator(bank, boom).evaluate("q-c06", turn_id="turn-to2", observed_state_version=0)
    assert down.status == "degraded"
    assert down.publish is not None
    assert down.publish.payload["reason"] == "jev_unavailable"


# ================================================================ 迟到 / 重复
def test_late_state_version_is_dropped(bank: QuestionBank) -> None:
    """迟到（observed < current state_version）→ 丢弃，不写状态、不发布。"""
    evaluator = make_evaluator(
        bank,
        lambda request: valid_appraisal(),
        state_version_provider=lambda: 9,
    )
    outcome = evaluator.evaluate("q-c02", turn_id="turn-l1", observed_state_version=3)
    assert outcome.status == "dropped"
    assert outcome.drop_reason == "appraisal_state_version_stale"
    assert outcome.publish is None
    assert evaluator.published == []
    assert evaluator.coverage.report().executed == ()


def test_deadline_exceeded_is_dropped(bank: QuestionBank) -> None:
    """超过 deadline（T6 侧）同样丢弃，只留审计。"""
    fake = FakeTime()

    def slow_but_within_timeout(request):
        fake.advance_ms(200)
        return valid_appraisal()

    evaluator = make_evaluator(bank, slow_but_within_timeout, time=fake)
    outcome = evaluator.evaluate(
        "q-c02",
        turn_id="turn-l2",
        observed_state_version=0,
        deadline_at=NOW + timedelta(milliseconds=50),
    )
    assert outcome.status == "dropped"
    assert outcome.drop_reason == "t6_late_dropped"
    assert evaluator.published == []


def test_duplicate_turn_is_not_published_twice(bank: QuestionBank) -> None:
    """同一 turn/round 的重复评价只发布一次。"""
    evaluator = make_evaluator(bank, lambda request: valid_appraisal())
    first = evaluator.evaluate("q-c02", turn_id="turn-dup", generation_round=2, observed_state_version=0)
    second = evaluator.evaluate("q-c02", turn_id="turn-dup", generation_round=2, observed_state_version=0)
    assert first.status == "published"
    assert second.status == "duplicate"
    assert second.drop_reason == "duplicate_turn"
    assert len(evaluator.published) == 1


# ================================================================ 图像题 skip
def test_image_question_skipped_when_evidence_missing(bank: QuestionBank) -> None:
    """缺失视觉证据 → skip（不发事件、不写中性、不占分子）。"""
    emitted: list[Any] = []
    evaluator = make_evaluator(
        bank,
        lambda request: (_ for _ in ()).throw(AssertionError("图像题未校准不得调用评价器")),
        emit=emitted.append,
    )
    outcome = evaluator.evaluate("q-c03", turn_id="turn-img1", observed_state_version=0)
    assert outcome.status == "skipped"
    assert outcome.publish is None
    assert outcome.skip is not None
    assert outcome.skip.reason == "visual_evidence_absent"
    assert emitted == []
    assert evaluator.published == []
    report = evaluator.coverage.report()
    assert report.executed == ()
    assert report.total == 24


def test_image_question_gate_reasons(bank: QuestionBank) -> None:
    """五类门槛 reason 逐条可复现（校准优先，任一失败即 skip）。"""
    question = bank.question("q-c03")
    base = calibrated_evidence()

    def verdict(evidence: Mapping[str, Any] | None, **kwargs: Any) -> tuple[bool, str | None]:
        return image_question_verdict(
            requires_calibration=question.meta.requires_calibration,
            ctx=visual_context(evidence, **kwargs),
            now=NOW,
        )

    assert verdict(calibrated_evidence()) == (True, None)
    assert verdict(None) == (False, "visual_evidence_absent")
    assert verdict(calibrated_evidence(calibration_passed=False))[1] == "visual_not_calibrated"
    assert verdict(calibrated_evidence(visual_status="uncalibrated"))[1] == "visual_not_calibrated"
    assert verdict(base, trusted_registry_versions=())[1] == "visual_registry_untrusted"
    assert verdict(base, registry_eval_set_version="eval-v2")[1] == "visual_eval_set_mismatch"
    assert verdict(calibrated_evidence(evaluation_set_version=""))[1] == "visual_eval_set_mismatch"
    assert verdict(calibrated_evidence(expires_at="2026-12-12T12:00:00Z"))[1] == "vision_handle_expired"
    assert verdict(base, vision_encode_calls=2)[1] == "visual_evidence_absent"
    assert verdict(base, request_image_sha256="other")[1] == "visual_evidence_absent"
    assert verdict(base, visual_zero_epoch_at=NOW)[1] == "visual_zeroed"
    assert verdict(calibrated_evidence(calibration_registry_version="fixture:reg"))[1] == (
        "visual_registry_untrusted"
    )


def test_calibrated_image_question_is_answered(bank: QuestionBank) -> None:
    """校准合格后图像题允许作答，并带同一 vision_handle 读取（不二次编码）。"""
    seen: list[Any] = []

    def call(request):
        seen.append(request)
        return valid_appraisal()

    evaluator = make_evaluator(bank, call)
    outcome = evaluator.evaluate(
        "q-c03",
        turn_id="turn-img2",
        observed_state_version=0,
        visual_context=visual_context(),
    )
    assert outcome.status == "published"
    assert seen and seen[0].vision_handle == "vh-1"
    assert seen[0].image_sha256 == "sha-image-1"
    assert evaluator.coverage.report().executed == ("q-c03",)


def test_text_surrogate_is_disabled_by_default(bank: QuestionBank) -> None:
    """文本替代句默认关闭（D9②）：只能显式开启后使用。"""
    evaluator = make_evaluator(bank, lambda request: valid_appraisal())
    with pytest.raises(QuestionBankError):
        evaluator.evaluate("q-c07-t", turn_id="turn-sur1", observed_state_version=0)
    enabled = make_evaluator(
        bank,
        lambda request: valid_appraisal(),
        config=EvaluatorConfig(allow_text_surrogate=True),
    )
    outcome = enabled.evaluate("q-c07-t", turn_id="turn-sur2", observed_state_version=0)
    assert outcome.status == "published"


def test_skip_ledger_reports_15_executed_and_9_skipped(bank: QuestionBank) -> None:
    """24 题全跑：文本 15 题执行 + 图像 9 题未校准 skip，报告必须是「已执行 15/24，skip 9」。"""
    evaluator = make_evaluator(bank, lambda request: valid_appraisal())
    for question in bank.questions:
        outcome = evaluator.evaluate(
            question.question_id,
            turn_id="turn-cov",
            observed_state_version=0,
            visual_context=visual_context() if not question.meta.is_image else None,
        )
        assert outcome.status in ("published", "skipped")
        if question.meta.is_image:
            assert outcome.status == "skipped"

    report = evaluator.coverage.report()
    assert len(report.executed) == 15
    assert len(report.skipped) == 9
    assert report.total == 24
    assert report.complete is True
    text = report.format()
    assert text.startswith("已执行 15/24，skip 9")
    for record in report.skipped:
        assert isinstance(record, SkipRecord)
        assert record.question_id in bank.image_question_ids
        assert record.reason == "visual_evidence_absent"


def test_degraded_counts_as_executed_not_skipped(bank: QuestionBank) -> None:
    """降级是「已执行但降级」，不是 skip；分母恒为 24。"""
    evaluator = make_evaluator(bank, lambda request: "not-json")
    evaluator.evaluate("q-c02", turn_id="turn-deg", observed_state_version=0)
    report = evaluator.coverage.report()
    assert report.executed == ("q-c02",)
    assert report.skipped == ()
    assert report.total == 24


# ================================================================ 事件与禁止项
def test_published_event_envelope_is_contract_valid(bank: QuestionBank) -> None:
    """T6 产出的 publish 可由 T3 信封校验并落库（T6 不写 state_version）。"""
    evaluator = make_evaluator(bank, lambda request: valid_appraisal())
    outcome = evaluator.evaluate("q-c01", turn_id="turn-env", generation_round=3, observed_state_version=5)
    assert outcome.publish is not None
    envelope = outcome.publish.to_envelope(
        event_id="evt-t6-1",
        cxo_agent_id="agent-default",
        session_id="session-1",
        seq=0,
        ts=BASE_TS,
        state_version=6,
    )
    assert envelope["type"] == "appraisal.created"
    assert envelope["payload"]["source"] == "independent_llm"
    assert envelope["turn_id"] == "turn-env"
    assert envelope["generation_round"] == 3

    store = EventStore(":memory:")
    try:
        result = store.append(envelope)
        assert result.accepted, result.to_dict()
    finally:
        store.close()


def test_payload_and_audit_never_contain_steer_fields(bank: QuestionBank) -> None:
    """发布 payload 与审计都不含层号/系数/向量（AC-4）。"""
    forbidden = {
        "layer",
        "alpha",
        "alpha_abs",
        "g",
        "kappa",
        "tau",
        "units",
        "steer",
        "direction_vector",
        "embedding",
        "coef",
        "weight_matrix",
    }

    def walk(node: Any) -> set[str]:
        found: set[str] = set()
        if isinstance(node, Mapping):
            for key, value in node.items():
                found.add(str(key))
                found |= walk(value)
        elif isinstance(node, (list, tuple)):
            for item in node:
                found |= walk(item)
        return found

    evaluator = make_evaluator(bank, lambda request: valid_appraisal())
    outcome = evaluator.evaluate("q-c01", turn_id="turn-audit", observed_state_version=0)
    assert outcome.publish is not None
    assert walk(outcome.publish.payload) & forbidden == set()
    assert walk(outcome.audit) & forbidden == set()
