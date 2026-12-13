"""T6 在线 Strata choice-token 判定客户端：概率解析与 ``jevResult`` 口径校验。

设计依据：``t6_jev_questions.md`` §4（label 投影）、§5（输出口径）、§7.3（降级）、
``t6_question_bank.json`` 的 ``scoring_rules``、``public/schema/motivation_v2.schema.json#/definitions/jevResult``。

关键约束：

* 只调用注入的 callable（``call_choice_tokens``），本模块不依赖 HTTP / 引擎，也不 import
  T5/T8 内部实现（NFR-7 / INV-T6-7）。
* 概率键永远回映到**候选短语**，不写字母、不写 token id（§4.4）。
* 概率和（float64）``|Σp − 1| ≤ 1e-5``；``choice = argmax``（并列取规范下标最小）；
  Score 的 ``E = Σ(k·p_k)`` 保留 6 位（``ROUND_HALF_UP``）；Noul 必须显式 ``yes``/``no``。
* 降级结果**不携带 probabilities**（缺失就是缺失，不得用均匀分布伪造中性，FR-7 §7.3）。
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable, Mapping, Sequence

from .events import (  # AC-12 概率和容差的唯一来源在 events.py，本模块不得另抄字面量
    PROBABILITY_SUM_TOLERANCE,
    resolve_probability_sum_tolerance,
)
from .questions import PresentedCandidate, Question, QuestionBank, rotation_offset

SCORE_QUANT_EXP = Decimal("0.000001")
SCORE_ROUNDING_TOLERANCE = 5e-7
TEMPERATURE_DEFAULT = 1.0
JEV_TIMEOUT_MS_DEFAULT = 100.0

DEGRADED_REASONS = ("invalid_json", "out_of_range", "timeout", "schema_mismatch")
PROBABILITIES_SOURCES = ("model", "rule", "fallback")

#: 注入的 choice-token 调用：入参是渲染好的 prompt 与展示顺序的 label token 映射，
#: 返回每个 label 的 logits（按展示顺序，或 ``{label: logit}`` 映射）。
ChoiceTokenCallable = Callable[[str, Mapping[str, int]], Sequence[float] | Mapping[str, float]]


class JevFormatError(ValueError):
    """判定结果不满足 ``jevResult`` 口径（键集合/归一化/argmax/期望值/yes 显式）。"""

    def __init__(self, kind: str, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        """``kind`` 取 ``degraded_reason`` 词表，便于直接映射为降级原因。"""
        super().__init__(message)
        self.kind = kind
        self.details = dict(details or {})


# ---------------------------------------------------------------- 提示词
def build_prompt(
    question: Question,
    presented: Sequence[PresentedCandidate],
    prompt_contracts: Mapping[str, str],
    *,
    observation_text: str = "",
) -> str:
    """展开 ``instructions`` 的占位符（``{candidate_block}`` / ``{output_contract_*}``）。

    观测文本作为运行时追加的 ``[观测]`` 段，不写进模板本身（§3.1）；
    图像不以 base64 内嵌 prompt（判定分支只读共享视觉表示，FR-6）。
    """
    block = "\n".join(f"{item.label}. {item.value}" for item in presented)
    contract = prompt_contracts.get(question.type, "")
    text = question.instructions
    text = text.replace("{candidate_block}", block)
    text = text.replace(f"{{output_contract_{question.type}}}", contract)
    text = text.replace("{output_contract_choice}", prompt_contracts.get("choice", ""))
    text = text.replace("{output_contract_noul}", prompt_contracts.get("noul", ""))
    text = text.replace("{output_contract_score}", prompt_contracts.get("score", ""))
    if observation_text:
        text = f"{text}\n\n[观测]\n{observation_text}"
    return text


# ---------------------------------------------------------------- 结果模型
@dataclass(frozen=True)
class JevResult:
    """合格判定结果（逐字段对齐 ``jevResult``，额外字段只进审计）。"""

    question_id: str
    type: str
    probabilities: tuple[tuple[str, float], ...]
    choice: str | None
    score_expected: float | None
    temperature: float
    confidence: float
    confidence_basis: str
    model_revision: str
    head_version: str
    prompt_version: str
    calibration_version: str | None
    elapsed_ms: float
    rotation_offset: int
    candidate_order: tuple[int, ...]
    tie_at_max: bool = False
    degraded: bool = False

    @property
    def probabilities_dict(self) -> dict[str, float]:
        """规范顺序的 ``{候选短语: 概率}``（float64）。"""
        return dict(self.probabilities)

    def to_dict(self, *, probability_sum_tolerance: float = PROBABILITY_SUM_TOLERANCE) -> dict[str, Any]:
        """导出为 ``jevResult`` 形状并做一次完整口径复核（不通过即抛 ``JevFormatError``）。"""
        payload: dict[str, Any] = {
            "question_id": self.question_id,
            "type": self.type,
            "probabilities": self.probabilities_dict,
            "temperature": self.temperature,
            "confidence": self.confidence,
            "model_revision": self.model_revision,
            "head_version": self.head_version,
            "prompt_version": self.prompt_version,
            "calibration_version": self.calibration_version,
            "elapsed_ms": self.elapsed_ms,
            "degraded": self.degraded,
        }
        if self.choice is not None:
            payload["choice"] = self.choice
        if self.score_expected is not None:
            payload["score_expected"] = self.score_expected
        validate_jev_result(
            payload,
            question=None,
            probability_sum_tolerance=probability_sum_tolerance,
            expected_type=self.type,
            expected_choice=self.choice,
            expected_score=self.score_expected,
        )
        return payload

    def to_appraisal_payload(self) -> dict[str, Any]:
        """投影为 ``appraisalCreatedPayload``（``source=jev`` / ``probabilities_source=model``）。"""
        return {
            "source": "jev",
            "degraded": False,
            "question_id": self.question_id,
            "probabilities": self.probabilities_dict,
            "probabilities_source": "model",
            "confidence": self.confidence,
            "intent_created": False,
            "model_revision": self.model_revision,
            "head_version": self.head_version,
            "prompt_version": self.prompt_version,
            "calibration_version": self.calibration_version,
        }


@dataclass(frozen=True)
class JevFailure:
    """降级结果：只描述失败原因，**不携带 probabilities**（防止伪造中性）。"""

    question_id: str
    failure_kind: str
    degraded_reason: str
    probabilities_source: str
    error_code: str
    retry: str
    elapsed_ms: float
    model_revision: str
    head_version: str
    prompt_version: str
    detail: str = ""
    rotation_offset: int = 0

    def __post_init__(self) -> None:
        """取值域 fail-closed（避免把任意字符串写进契约字段）。"""
        if self.degraded_reason not in DEGRADED_REASONS:
            raise ValueError(f"degraded_reason 非法：{self.degraded_reason!r}")
        if self.probabilities_source not in PROBABILITIES_SOURCES:
            raise ValueError(f"probabilities_source 非法：{self.probabilities_source!r}")
        if self.error_code not in ("jev_unavailable", "jev_invalid_output"):
            raise ValueError(f"error_code 非法：{self.error_code!r}")

    def to_dict(self) -> dict[str, Any]:
        """导出降级记录（明确 ``is_jev_result=False``：这不是一份 jevResult）。"""
        return {
            "question_id": self.question_id,
            "type": None,
            "is_jev_result": False,
            "degraded": True,
            "degraded_reason": self.degraded_reason,
            "probabilities_source": self.probabilities_source,
            "error_code": self.error_code,
            "retry": self.retry,
            "failure_kind": self.failure_kind,
            "detail": self.detail,
            "elapsed_ms": self.elapsed_ms,
            "model_revision": self.model_revision,
            "head_version": self.head_version,
            "prompt_version": self.prompt_version,
            "rotation_offset": self.rotation_offset,
        }

    def to_appraisal_payload(self) -> dict[str, Any]:
        """投影为**不含 probabilities** 的降级 ``appraisalCreatedPayload``（§7.3）。"""
        return {
            "source": "deterministic_fallback",
            "degraded": True,
            "reason": self.error_code,
            "question_id": self.question_id,
            "probabilities_source": "deterministic_rule",
            "intent_created": False,
        }


@dataclass(frozen=True)
class JevOutcome:
    """一次判定的结果：要么合格 ``jevResult``，要么降级记录（互斥）。"""

    result: JevResult | None = None
    failure: JevFailure | None = None

    def __post_init__(self) -> None:
        """二者必须恰有其一。"""
        if (self.result is None) == (self.failure is None):
            raise ValueError("JevOutcome 必须恰有 result 或 failure 之一")

    @property
    def ok(self) -> bool:
        """是否拿到合格判定结果。"""
        return self.result is not None

    def to_appraisal_payload(self) -> dict[str, Any]:
        """投影为 ``appraisalCreatedPayload``（成功走 ``jev``，失败走降级且无 probabilities）。"""
        if self.result is not None:
            return self.result.to_appraisal_payload()
        assert self.failure is not None
        return self.failure.to_appraisal_payload()


# ---------------------------------------------------------------- 口径校验
def validate_jev_result(
    payload: Mapping[str, Any],
    *,
    question: Question | None,
    probability_sum_tolerance: float = PROBABILITY_SUM_TOLERANCE,
    expected_type: str | None = None,
    expected_choice: str | None = None,
    expected_score: float | None = None,
) -> None:
    """按 §5 的三条硬规则 + 类型专属规则复核一份 ``jevResult``。

    Raises:
        JevFormatError: 键集合不等 / 概率越界 / 未归一化 / choice≠argmax /
            score 期望不符 / noul 缺显式 yes/no。
    """
    result_type = expected_type or str(payload.get("type") or "")
    probabilities = payload.get("probabilities")
    if not isinstance(probabilities, Mapping) or len(probabilities) < 2:
        raise JevFormatError("schema_mismatch", "probabilities 至少要有 2 个键")
    keys = set(probabilities)
    if question is not None and keys != set(question.canonical_values):
        raise JevFormatError(
            "schema_mismatch",
            f"概率键集合与候选短语不逐字相等：{sorted(keys)} != {sorted(question.canonical_values)}",
        )
    values: list[float] = []
    for key, value in probabilities.items():
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise JevFormatError("schema_mismatch", f"概率必须是数字：{key}={value!r}")
        number = float(value)
        if not math.isfinite(number):
            raise JevFormatError("out_of_range", f"概率必须是有限值：{key}={value!r}")
        if not 0.0 <= number <= 1.0:
            raise JevFormatError("out_of_range", f"概率越界：{key}={number}")
        values.append(number)
    total = math.fsum(values)
    if abs(total - 1.0) > probability_sum_tolerance:
        raise JevFormatError(
            "out_of_range",
            f"概率和与 1 的偏差 {abs(total - 1.0)!r} 超过容差 {probability_sum_tolerance!r}",
        )

    order = list(probabilities)
    probabilities_list = [float(probabilities[key]) for key in order]
    argmax_index = _argmax(probabilities_list)
    argmax_value = order[argmax_index]

    if result_type in ("choice", "noul"):
        choice = payload.get("choice")
        if not isinstance(choice, str) or not choice:
            raise JevFormatError("schema_mismatch", "choice/noul 题必须显式给出 choice")
        if result_type == "noul" and set(order) != {"yes", "no"}:
            raise JevFormatError("schema_mismatch", "noul 的 probabilities 键必须恰为 yes/no")
        if expected_choice is not None and choice != expected_choice:
            raise JevFormatError("schema_mismatch", f"choice 与客户端口径不一致：{choice} != {expected_choice}")
        expected = argmax_value
        if result_type == "noul":
            yes = float(probabilities["yes"])
            no = float(probabilities["no"])
            expected = "no" if yes <= no else "yes"
        if choice != expected:
            raise JevFormatError("schema_mismatch", f"choice={choice} 不是 argmax={expected}")

    if result_type == "score":
        score = payload.get("score_expected")
        if not isinstance(score, (int, float)) or isinstance(score, bool):
            raise JevFormatError("schema_mismatch", "score 题必须给出 score_expected")
        if expected_score is not None and float(score) != float(expected_score):
            raise JevFormatError("schema_mismatch", f"score_expected 不一致：{score} != {expected_score}")
        raw = math.fsum(index * probability for index, probability in enumerate(probabilities_list))
        if abs(float(score) - raw) > SCORE_ROUNDING_TOLERANCE:
            raise JevFormatError(
                "out_of_range",
                f"score_expected={score} 与复算 E={raw!r} 的偏差超过 {SCORE_ROUNDING_TOLERANCE}",
            )


def _argmax(values: Sequence[float]) -> int:
    """并列最大时取下标最小者（design §5.3）。"""
    best_index = 0
    best_value = values[0]
    for index in range(1, len(values)):
        if values[index] > best_value:
            best_value = values[index]
            best_index = index
    return best_index


def quantize_score(raw: float) -> float:
    """把 ``E_raw`` 按 ``ROUND_HALF_UP`` 量化到 6 位（不用 Python ``round`` 的银行家舍入）。"""
    quantized = Decimal(raw).quantize(SCORE_QUANT_EXP, rounding=ROUND_HALF_UP)
    return float(quantized)


# ---------------------------------------------------------------- 客户端
@dataclass(frozen=True)
class JevClientConfig:
    """判定客户端配置（默认值取自 design §5.6 / §7.3；D3 超时值未冻结，可注入覆盖）。"""

    timeout_ms: float = JEV_TIMEOUT_MS_DEFAULT
    probability_sum_tolerance: float = PROBABILITY_SUM_TOLERANCE
    temperature: float = TEMPERATURE_DEFAULT
    max_attempts_per_request: int = 1


class JevClient:
    """在线 choice-token 判定客户端（Strata GGUF 的 label token 读数）。"""

    def __init__(
        self,
        call_choice_tokens: ChoiceTokenCallable,
        *,
        model_revision: str,
        bank: QuestionBank,
        head_version: str = "choice_token/space-a-d@uncalibrated",
        prompt_version: str | None = None,
        calibration_version: str | None = None,
        config: JevClientConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """注入 ``call_choice_tokens``（避免硬依赖 HTTP/引擎）与单一时间源。"""
        if not model_revision:
            raise ValueError("model_revision 必填（jevResult 要求非空）")
        self._call = call_choice_tokens
        self._model_revision = model_revision
        self._bank = bank
        self._head_version = head_version
        self._prompt_version = prompt_version or bank.prompt_version
        self._calibration_version = calibration_version
        # 未显式给 config 时，容差从 motivation_v2 配置读取（缺键回落 schema 默认 1e-5）
        self._config = config or JevClientConfig(
            probability_sum_tolerance=resolve_probability_sum_tolerance()
        )
        self._clock = clock
        self._attempts: dict[tuple[str, str, int | None], int] = {}

    # ---- 公共入口
    def evaluate(
        self,
        question: Question,
        *,
        turn_id: str = "",
        generation_round: int | None = None,
        rotation_seed: str = "",
        attempt_index: int | None = None,
        observation_text: str = "",
        confidence: float | None = None,
        label_tokens: Mapping[str, int] | None = None,
        allow_retry: bool = False,
    ) -> JevOutcome:
        """执行一次判定并返回合格结果或降级记录。

        ``same_request_limited``：同一 ``(question_id, turn_id, generation_round)``
        默认只允许一次调用；``allow_retry=True`` 时才允许第二次（仍受 ``max_attempts_per_request`` 约束）。
        """
        attempt_key = (question.question_id, turn_id, generation_round)
        used = self._attempts.get(attempt_key, 0)
        limit = self._config.max_attempts_per_request + (1 if allow_retry else 0)
        if used >= limit:
            return self._failure(
                question,
                failure_kind="retry_suppressed",
                degraded_reason="timeout",
                probabilities_source="fallback",
                error_code="jev_unavailable",
                retry="same_request_limited",
                elapsed_ms=0.0,
                detail="same_request_limited：同一 request 已用过一次判定",
            )
        self._attempts[attempt_key] = used + 1

        offset = _resolve_offset(
            question,
            attempt_index=attempt_index,
            rotation_seed=rotation_seed or (f"turn:{turn_id}" if turn_id else ""),
        )
        presented = question.presented(offset)
        prompt = build_prompt(question, presented, self._bank.prompt_contracts, observation_text=observation_text)
        tokens = dict(label_tokens) if label_tokens is not None else {
            item.label: index for index, item in enumerate(presented)
        }

        started = self._clock()
        try:
            raw = self._call(prompt, tokens)
        except (TimeoutError, OSError, ConnectionError) as exc:
            elapsed = self._elapsed_ms(started)
            return self._failure(
                question,
                failure_kind="connection_error",
                degraded_reason="timeout",
                probabilities_source="fallback",
                error_code="jev_unavailable",
                retry="same_request_limited",
                elapsed_ms=elapsed,
                detail=f"{type(exc).__name__}: {exc}",
            )
        except Exception as exc:  # noqa: BLE001 - 判定分支任何异常都只允许降级，不得上抛
            elapsed = self._elapsed_ms(started)
            return self._failure(
                question,
                failure_kind="call_error",
                degraded_reason="schema_mismatch",
                probabilities_source="fallback",
                error_code="jev_invalid_output",
                retry="no",
                elapsed_ms=elapsed,
                detail=f"{type(exc).__name__}: {exc}",
            )
        elapsed = self._elapsed_ms(started)
        if elapsed > self._config.timeout_ms:
            return self._failure(
                question,
                failure_kind="timeout",
                degraded_reason="timeout",
                probabilities_source="fallback",
                error_code="jev_unavailable",
                retry="same_request_limited",
                elapsed_ms=elapsed,
                detail=f"elapsed {elapsed:.3f}ms > timeout {self._config.timeout_ms}ms",
            )

        try:
            presented_probabilities = self._parse(raw, presented)
            canonical = question.remap_to_canonical(presented_probabilities, offset)
            return JevOutcome(
                result=self._build_result(
                    question,
                    canonical,
                    offset=offset,
                    elapsed_ms=elapsed,
                    confidence=confidence,
                    tie_at_max=_has_tie(presented_probabilities),
                )
            )
        except JevFormatError as exc:
            return self._failure(
                question,
                failure_kind=exc.kind,
                degraded_reason=exc.kind if exc.kind in DEGRADED_REASONS else "schema_mismatch",
                probabilities_source="fallback",
                error_code="jev_invalid_output",
                retry="no",
                elapsed_ms=elapsed,
                detail=str(exc),
            )

    # ---- 内部
    def _elapsed_ms(self, started: float) -> float:
        """判定分支自身耗时（不含主 prefill，NFR-5）。"""
        return max(0.0, (self._clock() - started) * 1000.0)

    def _parse(
        self,
        raw: Any,
        presented: Sequence[PresentedCandidate],
    ) -> list[float]:
        """把 callable 的返回值解析成「展示顺序」的概率列表。"""
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise JevFormatError("invalid_json", f"判定输出不是合法 JSON：{exc}") from exc
        if isinstance(raw, Mapping):
            if "probabilities" in raw:
                raw = raw["probabilities"]
            if not isinstance(raw, Mapping):
                raise JevFormatError("schema_mismatch", "probabilities 必须是对象")
            return self._parse_probability_mapping(raw, presented)
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            scores = [float(item) for item in raw]
            if len(scores) != len(presented):
                raise JevFormatError(
                    "schema_mismatch",
                    f"label 分数个数 {len(scores)} != K={len(presented)}",
                )
            if not all(math.isfinite(score) for score in scores):
                raise JevFormatError("out_of_range", "label 分数必须是有限值")
            return _softmax(scores, self._config.temperature)
        raise JevFormatError("schema_mismatch", f"无法解析的判定输出类型：{type(raw).__name__}")

    def _parse_probability_mapping(
        self,
        probabilities: Mapping[str, Any],
        presented: Sequence[PresentedCandidate],
    ) -> list[float]:
        """接受「短语键」或「label 字母键」两种形态，统一回映到展示顺序。"""
        phrase_keys = {item.value for item in presented}
        label_keys = {item.label for item in presented}
        keys = set(probabilities)
        if keys == phrase_keys:
            values = [float(probabilities[item.value]) for item in presented]
        elif keys == label_keys:
            values = [float(probabilities[item.label]) for item in presented]
        else:
            raise JevFormatError(
                "schema_mismatch",
                f"概率键集合非法：{sorted(keys)}（应为候选短语或 label 字母）",
            )
        for value in values:
            if not math.isfinite(value) or not 0.0 <= value <= 1.0:
                raise JevFormatError("out_of_range", f"概率越界或非有限：{value!r}")
        total = math.fsum(values)
        if abs(total - 1.0) > self._config.probability_sum_tolerance:
            raise JevFormatError(
                "out_of_range",
                f"概率和 {total!r} 与 1 的偏差超过 {self._config.probability_sum_tolerance}",
            )
        return values

    def _build_result(
        self,
        question: Question,
        canonical: Sequence[float],
        *,
        offset: int,
        elapsed_ms: float,
        confidence: float | None,
        tie_at_max: bool,
    ) -> JevResult:
        """按规范顺序构造 ``JevResult``（argmax / 平局 / 期望值 / noul 显式）。"""
        values = [float(item) for item in canonical]
        total = math.fsum(values)
        if abs(total - 1.0) > self._config.probability_sum_tolerance:
            raise JevFormatError("out_of_range", f"回映后概率和 {total!r} 未归一化")
        phrases = question.canonical_values
        probability_pairs = tuple(zip(phrases, values))

        if question.type == "noul":
            table = dict(probability_pairs)
            if set(table) != {"yes", "no"}:
                raise JevFormatError("schema_mismatch", "noul 的概率键必须恰为 yes/no")
            choice = "no" if table["yes"] <= table["no"] else "yes"
            tie = table["yes"] == table["no"]
            score_expected = None
        elif question.type == "score":
            raw = math.fsum(index * probability for index, probability in enumerate(values))
            score_expected = quantize_score(raw)
            choice = None
            tie = False
        else:
            index = _argmax(values)
            choice = phrases[index]
            tie = bool(tie_at_max)
            score_expected = None

        if confidence is None:
            confidence_value = max(values)
            confidence_basis = "max_probability_uncalibrated"
        else:
            confidence_value = float(confidence)
            confidence_basis = "calibrated"
        if not 0.0 <= confidence_value <= 1.0:
            raise JevFormatError("out_of_range", f"confidence 越界：{confidence_value}")

        return JevResult(
            question_id=question.question_id,
            type=question.type,
            probabilities=probability_pairs,
            choice=choice,
            score_expected=score_expected,
            temperature=self._config.temperature,
            confidence=confidence_value,
            confidence_basis=confidence_basis,
            model_revision=self._model_revision,
            head_version=self._head_version,
            prompt_version=self._prompt_version,
            calibration_version=self._calibration_version,
            elapsed_ms=elapsed_ms,
            rotation_offset=offset,
            candidate_order=tuple(range(question.k)),
            tie_at_max=tie,
        )

    def _failure(
        self,
        question: Question,
        *,
        failure_kind: str,
        degraded_reason: str,
        probabilities_source: str,
        error_code: str,
        retry: str,
        elapsed_ms: float,
        detail: str,
    ) -> JevOutcome:
        """构造降级结果（永不携带 probabilities）。"""
        return JevOutcome(
            failure=JevFailure(
                question_id=question.question_id,
                failure_kind=failure_kind,
                degraded_reason=degraded_reason,
                probabilities_source=probabilities_source,
                error_code=error_code,
                retry=retry,
                elapsed_ms=elapsed_ms,
                model_revision=self._model_revision,
                head_version=self._head_version,
                prompt_version=self._prompt_version,
                detail=detail,
            )
        )


# ---------------------------------------------------------------- 工具
def _resolve_offset(question: Question, *, attempt_index: int | None, rotation_seed: str) -> int:
    """解析轮换偏移（带 attempt_index 用计数，否则要求 rotation_seed）。"""
    return rotation_offset(
        question.question_id,
        question.k,
        attempt_index=attempt_index,
        rotation_seed=rotation_seed,
    )


def _softmax(scores: Sequence[float], temperature: float) -> list[float]:
    """按温度做数值稳定的 softmax（temperature=1.0 时即候选 logits 直接归一化）。"""
    if temperature <= 0:
        raise JevFormatError("schema_mismatch", f"temperature 必须 >0：{temperature}")
    scaled = [score / temperature for score in scores]
    peak = max(scaled)
    exps = [math.exp(value - peak) for value in scaled]
    total = math.fsum(exps)
    if total <= 0 or not math.isfinite(total):
        raise JevFormatError("out_of_range", "softmax 分母非正或非有限")
    return [value / total for value in exps]


def _has_tie(values: Sequence[float]) -> bool:
    """是否存在并列最大值（写审计 ``tie_at_max``，不写 ``jevResult``）。"""
    if not values:
        return False
    peak = max(values)
    return sum(1 for value in values if value == peak) > 1


__all__ = [
    "JEV_TIMEOUT_MS_DEFAULT",
    "JevClient",
    "JevClientConfig",
    "JevFailure",
    "JevFormatError",
    "JevOutcome",
    "JevResult",
    "PROBABILITY_SUM_TOLERANCE",
    "SCORE_ROUNDING_TOLERANCE",
    "build_prompt",
    "quantize_score",
    "validate_jev_result",
]
