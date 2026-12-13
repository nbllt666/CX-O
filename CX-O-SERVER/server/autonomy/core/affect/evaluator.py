"""T6 独立语义评价（LLM/VLM）：受限 JSON 输出、故障回退与迟到保护。

设计依据：``t6_jev_questions.md`` §7（受限输出）、§7.3（超时/非法/迟到回退）、
§7.4（``state_version`` 保护）、§8/§15（图像题与校准门槛）、§9.3（受限评价 → payload 投影）。

硬边界：

* 允许字段只有 ``need_relevance / goal_state / goal_target / valence / arousal /
  control / certainty / confidence / reason``；任何层号/系数/向量/STEER 字段双层拦截
  （``additionalProperties=false`` + 递归键名 denylist，FR-5 / AC-4）。
* 超时 / 连接失败 / 非法 JSON / 越界 / 合法受限 JSON / 迟到 六类故障各有确定结果；
  降级事件**不携带 probabilities**（不得伪造中性，FR-7）。
* 图像题在 ``calibration_passed`` 缺失或为 false 时一律 ``skip``：不发事件、不写中性、
  只记账（``skip`` 不占 24/24 分子、也不缩分母）。
* T6 不写 needs/episode/intent，也不 import T5/T8 内部实现；只经注入的 ``emit`` 发布
  ``appraisal.created``（INV-T6-7）。
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import jsonschema
from jsonschema import Draft7Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT7

from .events import (  # AC-12 概率和容差的唯一来源在 events.py，本模块不得另抄字面量
    PROBABILITY_SUM_TOLERANCE,
    resolve_probability_sum_tolerance,
)
from .models import EventEnvelope, MotivationV2Error
from .questions import Question, QuestionBank, QuestionBankError

#: 外部 HTTP 评价的超时默认值（D3 草案未冻结，可由配置覆盖；不在 join 关键路径）。
APPRAISAL_TIMEOUT_MS_DEFAULT = 1200.0
REASON_MAX_LENGTH = 512

NEED_IDS: tuple[str, ...] = (
    "curiosity",
    "social_need",
    "creative_drive",
    "fatigue",
    "belonging",
    "competence",
    "autonomy",
    "safety",
)
GOAL_STATES: tuple[str, ...] = ("facilitated", "obstructed", "neutral", "unknown")
ALLOWED_FIELDS: tuple[str, ...] = (
    "need_relevance",
    "goal_state",
    "goal_target",
    "valence",
    "arousal",
    "control",
    "certainty",
    "confidence",
    "reason",
)
REQUIRED_FIELDS: tuple[str, ...] = (
    "need_relevance",
    "goal_state",
    "valence",
    "arousal",
    "control",
    "certainty",
    "confidence",
    "reason",
)
#: 运行时键名 denylist（第 2 层拦截；第 1 层是 ``additionalProperties=false``）。
DEFAULT_FORBIDDEN_KEYS: frozenset[str] = frozenset(
    {
        "layer",
        "layers",
        "layer_index",
        "layer_id",
        "dir_slot",
        "slot",
        "slot_neg",
        "alpha",
        "alpha_abs",
        "alpha_norm",
        "g",
        "g_raw",
        "kappa",
        "tau",
        "units",
        "unit_role",
        "pair_mode",
        "steering_spec",
        "steer",
        "direction",
        "direction_id",
        "direction_vector",
        "vector",
        "embedding",
        "embeddings",
        "hidden_state",
        "tensor",
        "coef",
        "coefficient",
        "weight_matrix",
        "probability_is_accuracy",
    }
)
FORBIDDEN_PREFIXES: tuple[str, ...] = ("alpha", "direction", "steering", "steer_", "layer_")

#: 故障分类（与 ``jevResult.degraded_reason`` / AC-4 六类故障对齐）。
FAULT_KINDS: tuple[str, ...] = (
    "timeout",
    "connection_error",
    "invalid_json",
    "out_of_range",
    "schema_mismatch",
    "forbidden_field",
    "missing_field",
    "unknown_need_key",
    "empty_need_relevance",
    "valid",
    "late",
)

_APPRAISAL_SCHEMA_CACHE: dict[str, Any] = {}


class AppraisalOutputError(ValueError):
    """受限输出校验失败。``kind`` 取故障分类，供上层映射降级原因与审计。"""

    def __init__(self, kind: str, message: str, *, detail: Mapping[str, Any] | None = None) -> None:
        """记录故障分类、可读原因与可审计细节。"""
        super().__init__(message)
        self.kind = kind
        self.detail = dict(detail or {})


# ---------------------------------------------------------------- 受限输出校验
def validate_appraisal_output(
    payload: Any,
    *,
    schema: Mapping[str, Any] | None = None,
    forbidden_keys: Sequence[str] | None = None,
    reason_max_length: int = REASON_MAX_LENGTH,
) -> dict[str, Any]:
    """按 §7.1/§7.2 校验独立评价输出并返回规范化字典。

    Raises:
        AppraisalOutputError: 非法 JSON / 缺字段 / 越界 / 未知 need 键 / 空 need_relevance /
            禁止字段（含嵌套）。
    """
    if isinstance(payload, (bytes, bytearray)):
        try:
            payload = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise AppraisalOutputError("invalid_json", f"输出不是 UTF-8：{exc}") from exc
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise AppraisalOutputError("invalid_json", f"输出不是合法 JSON：{exc}") from exc
    if not isinstance(payload, Mapping):
        raise AppraisalOutputError("schema_mismatch", "输出必须是 JSON 对象")

    blocked = set(DEFAULT_FORBIDDEN_KEYS) | set(forbidden_keys or ())
    _scan_forbidden_keys(payload, blocked)

    unknown_top = [key for key in payload if key not in ALLOWED_FIELDS]
    if unknown_top:
        raise AppraisalOutputError(
            "schema_mismatch",
            f"输出包含未声明字段：{sorted(unknown_top)}（只允许 {list(ALLOWED_FIELDS)}）",
            detail={"fields": [str(key) for key in unknown_top]},
        )

    validator = _appraisal_validator(schema)
    errors = sorted(validator.iter_errors(dict(payload)), key=lambda error: _path_key(error.path))
    if errors:
        first = errors[0]
        kind = _classify_validation_error(first)
        raise AppraisalOutputError(
            kind,
            f"受限评价不满足 schema：{first.message}",
            detail={"path": [str(part) for part in first.path], "validator": first.validator},
        )

    normalized = dict(payload)
    reason = normalized["reason"]
    if len(reason) > reason_max_length:
        raise AppraisalOutputError(
            "schema_mismatch",
            f"reason 长度 {len(reason)} 超过 {reason_max_length}",
        )
    for key in ("valence", "arousal", "control", "certainty", "confidence"):
        normalized[key] = float(normalized[key])
    normalized["need_relevance"] = {
        str(key): float(value) for key, value in normalized["need_relevance"].items()
    }
    return normalized


def _scan_forbidden_keys(payload: Mapping[str, Any], blocked: set[str]) -> None:
    """递归扫描嵌套对象键名（防 ``{"meta": {"alpha_abs": ...}}`` 绕过）。"""
    stack: list[Any] = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, Mapping):
            for key, value in node.items():
                normalized = str(key).strip().lower()
                if normalized in blocked or normalized.startswith(FORBIDDEN_PREFIXES):
                    raise AppraisalOutputError(
                        "forbidden_field",
                        f"输出包含禁止字段 {key!r}（层号/系数/向量不得由模型生成）",
                        detail={"key": str(key)},
                    )
                stack.append(value)
        elif isinstance(node, (list, tuple)):
            stack.extend(node)


def _classify_validation_error(error: jsonschema.ValidationError) -> str:
    """把 jsonschema 错误映射到故障分类（决定 degraded_reason 与审计标签）。"""
    if error.validator == "additionalProperties":
        return "schema_mismatch"
    if error.validator in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
        return "out_of_range"
    if error.validator == "required":
        return "missing_field"
    if "propertyNames" in error.schema_path:
        return "unknown_need_key"
    if error.validator == "minProperties" and list(error.path)[:1] == ["need_relevance"]:
        return "empty_need_relevance"
    if error.validator in ("minLength", "maxLength"):
        return "schema_mismatch"
    return "schema_mismatch"


def _path_key(path: Sequence[Any]) -> tuple[str, ...]:
    """把 jsonschema 的相对路径转成可排序字符串元组（避免 str/int 混排报错）。"""
    return tuple(str(part) for part in path)


def _appraisal_validator(schema: Mapping[str, Any] | None) -> Draft7Validator:
    """构造（并缓存）受限输出校验器；未给 schema 时用内置等价定义。"""
    key = "builtin" if schema is None else "external"
    cached = _APPRAISAL_SCHEMA_CACHE.get(key)
    if cached is not None:
        return cached
    definition = dict(schema) if schema is not None else _builtin_appraisal_schema()
    validator = Draft7Validator(definition)
    _APPRAISAL_SCHEMA_CACHE[key] = validator
    return validator


def _builtin_appraisal_schema() -> dict[str, Any]:
    """内置的受限输出 schema（与 ``t6_question_bank.json`` 的 ``appraisal_restricted_schema`` 等价）。"""
    return {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "additionalProperties": False,
        "required": list(REQUIRED_FIELDS),
        "properties": {
            "need_relevance": {
                "type": "object",
                "minProperties": 1,
                "maxProperties": len(NEED_IDS),
                "propertyNames": {"enum": list(NEED_IDS)},
                "additionalProperties": {"type": "number", "minimum": 0, "maximum": 1},
            },
            "goal_state": {"enum": list(GOAL_STATES)},
            "goal_target": {"type": ["string", "null"], "maxLength": 128},
            "valence": {"type": "number", "minimum": -1, "maximum": 1},
            "arousal": {"type": "number", "minimum": 0, "maximum": 1},
            "control": {"type": "number", "minimum": 0, "maximum": 1},
            "certainty": {"type": "number", "minimum": 0, "maximum": 1},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "reason": {"type": "string", "minLength": 1, "maxLength": REASON_MAX_LENGTH},
        },
    }


# ---------------------------------------------------------------- 视觉校准门槛
@dataclass(frozen=True)
class VisualGateContext:
    """图像题作答前置：服务端签发的只读视觉证据 + 信任配置（T6 只读，不置位）。"""

    visual_evidence: Mapping[str, Any] | None = None
    request_image_sha256: str | None = None
    vision_encode_calls: int = 0
    trusted_registry_versions: tuple[str, ...] = ()
    registry_eval_set_version: str | None = None
    visual_zero_epoch_at: datetime | None = None
    fixture_environment: bool = False


def image_question_verdict(
    *,
    requires_calibration: bool,
    ctx: VisualGateContext,
    now: datetime,
) -> tuple[bool, str | None]:
    """§15.1 五条门槛 + 视觉可用前置（fail-closed）。返回 ``(allow, skip_reason)``。"""
    if not requires_calibration:
        return True, None
    evidence = ctx.visual_evidence
    if not isinstance(evidence, Mapping) or not evidence.get("vision_handle"):
        return False, "visual_evidence_absent"
    try:
        expires_at = _parse_timestamp(evidence.get("expires_at"))
    except ValueError:
        return False, "visual_evidence_absent"
    if now >= expires_at:
        return False, "vision_handle_expired"
    evidence_sha = evidence.get("content_sha256")
    if ctx.request_image_sha256 is not None and evidence_sha != ctx.request_image_sha256:
        return False, "visual_evidence_absent"
    if ctx.vision_encode_calls != 1:
        return False, "visual_evidence_absent"
    if not (evidence.get("visual_status") == "calibrated" and evidence.get("calibration_passed") is True):
        return False, "visual_not_calibrated"
    registry_version = evidence.get("calibration_registry_version")
    if not isinstance(registry_version, str) or not registry_version:
        return False, "visual_registry_untrusted"
    if registry_version.startswith("fixture:"):
        if not ctx.fixture_environment:
            return False, "visual_registry_untrusted"
    elif registry_version not in set(ctx.trusted_registry_versions):
        return False, "visual_registry_untrusted"
    eval_set_version = evidence.get("evaluation_set_version")
    if not isinstance(eval_set_version, str) or not eval_set_version:
        return False, "visual_eval_set_mismatch"
    if ctx.registry_eval_set_version is not None and eval_set_version != ctx.registry_eval_set_version:
        return False, "visual_eval_set_mismatch"
    if ctx.visual_zero_epoch_at is not None:
        issued_at_raw = evidence.get("issued_at")
        if issued_at_raw is not None:
            try:
                issued_at = _parse_timestamp(issued_at_raw)
            except ValueError:
                return False, "visual_evidence_absent"
            if ctx.visual_zero_epoch_at > issued_at:
                return False, "visual_zeroed"
    return True, None


def _parse_timestamp(value: Any) -> datetime:
    """解析 RFC3339 时间（``Z`` 结尾）；不可解析即抛 ``ValueError``（fail-closed）。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("时间字段必须是非空 RFC3339 字符串")
    text = value.strip()
    parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


# ---------------------------------------------------------------- 记账模型
@dataclass(frozen=True)
class SkipRecord:
    """一道图像题被 ``skip`` 的记账（不产生事件、不写中性、不占分子）。"""

    question_id: str
    reason: str
    visual_status: str | None
    calibration_registry_version: str | None
    evaluated_at: str

    def to_audit(self) -> dict[str, Any]:
        """导出审计行（``image_question_skipped:<qid>`` 语义）。"""
        return {
            "event": f"image_question_skipped:{self.question_id}",
            "question_id": self.question_id,
            "reason": self.reason,
            "visual_status": self.visual_status,
            "calibration_registry_version": self.calibration_registry_version,
            "evaluated_at": self.evaluated_at,
        }


@dataclass(frozen=True)
class CoverageReport:
    """24 问覆盖报告：``skip`` 不占分子、不缩分母（§15.3）。"""

    executed: tuple[str, ...]
    skipped: tuple[SkipRecord, ...]
    total: int = 24

    @property
    def complete(self) -> bool:
        """是否 24 题全部有结果（执行 + skip = 24）。"""
        return len(self.executed) + len(self.skipped) == self.total

    def format(self) -> str:
        """固定报告格式：「已执行 N/24，skip M（qid:reason, ...）」。"""
        detail = ", ".join(f"{record.question_id}:{record.reason}" for record in self.skipped)
        tail = f"（{detail}）" if detail else ""
        return f"已执行 {len(self.executed)}/{self.total}，skip {len(self.skipped)}{tail}"


class SkipLedger:
    """执行/跳过记账器（按规范题号顺序输出，保证报告可复现）。"""

    def __init__(self, bank: QuestionBank) -> None:
        """绑定问题库以获得规范顺序。"""
        self._bank = bank
        self._order = {question.question_id: index for index, question in enumerate(bank.questions)}
        self._executed: set[str] = set()
        self._skipped: dict[str, SkipRecord] = {}

    def mark_executed(self, question_id: str) -> None:
        """记录「该题已实际作答」（含降级作答）。"""
        if question_id in self._skipped:
            raise ValueError(f"{question_id} 已 skip，不得再计入已执行")
        self._executed.add(question_id)

    def record_skip(self, record: SkipRecord) -> None:
        """记录一次 skip（同一题重复 skip 以最后一次为准，但不得覆盖已执行）。"""
        if record.question_id in self._executed:
            raise ValueError(f"{record.question_id} 已执行，不得再记 skip")
        self._skipped[record.question_id] = record

    def report(self) -> CoverageReport:
        """导出覆盖报告。"""
        executed = tuple(sorted(self._executed, key=lambda qid: self._order.get(qid, 10**6)))
        skipped = tuple(
            sorted(self._skipped.values(), key=lambda rec: self._order.get(rec.question_id, 10**6))
        )
        return CoverageReport(executed=executed, skipped=skipped)


# ---------------------------------------------------------------- 发布模型
@dataclass(frozen=True)
class AppraisalPublish:
    """一次待发布的 ``appraisal.created``（T6 只给 payload + 审计，不写状态）。"""

    question_id: str
    payload: dict[str, Any]
    turn_id: str
    generation_round: int | None
    observed_state_version: int
    audit: dict[str, Any]
    privacy_class: str = "local_metadata"
    evidence_refs: tuple[dict[str, Any], ...] = ()

    def to_envelope(
        self,
        *,
        event_id: str,
        cxo_agent_id: str,
        session_id: str,
        seq: int,
        ts: str,
        state_version: int,
    ) -> dict[str, Any]:
        """由编排层补齐信封字段后，按 T3 ``EventEnvelope`` 契约校验并导出。"""
        raw: dict[str, Any] = {
            "schema_version": 1,
            "event_id": event_id,
            "cxo_agent_id": cxo_agent_id,
            "session_id": session_id,
            "seq": seq,
            "ts": ts,
            "type": "appraisal.created",
            "privacy_class": self.privacy_class,
            "state_version": state_version,
            "payload": dict(self.payload),
        }
        if self.turn_id:
            raw["turn_id"] = self.turn_id
        if self.generation_round is not None:
            raw["generation_round"] = self.generation_round
        if self.evidence_refs:
            raw["evidence_refs"] = list(self.evidence_refs)
        return EventEnvelope.from_dict(raw).to_dict()


@dataclass(frozen=True)
class AppraisalOutcome:
    """一次评价的结果分类（published / degraded / skipped / dropped / duplicate）。"""

    status: str
    publish: AppraisalPublish | None
    audit: dict[str, Any]
    skip: SkipRecord | None = None
    drop_reason: str | None = None

    @property
    def published(self) -> bool:
        """是否发布了事件（含降级事件）。"""
        return self.publish is not None


@dataclass(frozen=True)
class AppraisalRequest:
    """交给注入评价 callable 的请求（不含 base64 图像；视觉分支只读共享 handle）。"""

    question_id: str
    question_type: str
    instructions: str
    candidates: tuple[str, ...]
    observation_text: str
    turn_id: str
    generation_round: int | None
    image_sha256: str | None
    vision_handle: str | None


@dataclass(frozen=True)
class EvaluatorConfig:
    """评价器配置（超时值 D3 未冻结，由配置注入覆盖；容差来自 config 同名键）。"""

    timeout_ms: float = APPRAISAL_TIMEOUT_MS_DEFAULT
    probability_sum_tolerance: float = PROBABILITY_SUM_TOLERANCE
    max_attempts_per_request: int = 1
    reason_max_length: int = REASON_MAX_LENGTH
    allow_text_surrogate: bool = False


# ---------------------------------------------------------------- 评价器
class AppraisalEvaluator:
    """独立语义评价器：调用注入的 LLM/VLM，产出受限 appraisal 事件或确定降级。"""

    def __init__(
        self,
        *,
        bank: QuestionBank,
        call_evaluator: Callable[[AppraisalRequest], str | Mapping[str, Any]],
        config: EvaluatorConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
        utcnow: Callable[[], datetime] | None = None,
        state_version_provider: Callable[[], int] | None = None,
        emit: Callable[[AppraisalPublish], None] | None = None,
    ) -> None:
        """注入评价 callable、单一时间源、状态版本读取与事件发布口。"""
        self._bank = bank
        self._call = call_evaluator
        # 未显式给 config 时，容差从 motivation_v2 配置读取（缺键回落 schema 默认 1e-5）
        self._config = config or EvaluatorConfig(
            probability_sum_tolerance=resolve_probability_sum_tolerance()
        )
        self._clock = clock
        self._utcnow = utcnow or (lambda: datetime.now(timezone.utc))
        self._state_version_provider = state_version_provider
        self._emit = emit
        self._forbidden_keys = tuple(bank.appraisal_schema.get("x-forbidden-keys") or ())
        self._schema = bank.appraisal_schema or None
        self._seen: set[tuple[str, int | None, str]] = set()
        self._attempts: dict[tuple[str, int | None, str], int] = {}
        self.published: list[AppraisalPublish] = []
        self.coverage = SkipLedger(bank)
        self.payload_schema_checked = False

    # ---- 公共入口
    def evaluate(
        self,
        question_id: str,
        *,
        observation_text: str = "",
        turn_id: str = "",
        generation_round: int | None = None,
        observed_state_version: int = 0,
        visual_context: VisualGateContext | None = None,
        deadline_at: datetime | None = None,
        timeout_ms: float | None = None,
    ) -> AppraisalOutcome:
        """执行一次独立评价。

        Args:
            question_id: 24 问之一（文本替代句需 ``allow_text_surrogate``）。
            observation_text: 最近一轮观测文本（图像不以 base64 进入 prompt）。
            turn_id / generation_round: 重复 turn 与迟到判定的键。
            observed_state_version: 发起时的只读 state 快照（不写入事件）。
            visual_context: 图像题校准门槛的只读上下文。
            deadline_at: 结果被接受的绝对截止时刻（默认由 ``timeout_ms`` 推导）；
                超过即 ``t6_late_dropped``（turn 已被取代，不得绑定下一轮）。
            timeout_ms: 本次调用允许的判定耗时；默认取 ``config.timeout_ms``。

        Returns:
            ``AppraisalOutcome``；``status`` ∈ published/degraded/skipped/dropped/duplicate。
        """
        question = self._resolve_question(question_id)
        now = self._utcnow()
        limit_ms = self._config.timeout_ms if timeout_ms is None else float(timeout_ms)
        deadline = deadline_at or (now + timedelta(milliseconds=max(0.0, limit_ms)))
        cell = (turn_id, generation_round, question.question_id)

        if cell in self._seen:
            return AppraisalOutcome(
                status="duplicate",
                publish=None,
                drop_reason="duplicate_turn",
                audit=self._audit(
                    question,
                    observed_state_version=observed_state_version,
                    reason="duplicate_turn",
                    degraded=False,
                ),
            )

        if question.meta.requires_calibration:
            allow, skip_reason = image_question_verdict(
                requires_calibration=True,
                ctx=visual_context or VisualGateContext(),
                now=now,
            )
            if not allow:
                evidence = (visual_context.visual_evidence if visual_context else None) or {}
                record = SkipRecord(
                    question_id=question.question_id,
                    reason=str(skip_reason),
                    visual_status=evidence.get("visual_status"),
                    calibration_registry_version=evidence.get("calibration_registry_version"),
                    evaluated_at=now.isoformat(),
                )
                self.coverage.record_skip(record)
                return AppraisalOutcome(
                    status="skipped",
                    publish=None,
                    skip=record,
                    audit={
                        **record.to_audit(),
                        "producer": "independent_llm",
                        "execution_track": question.meta.execution_track,
                    },
                )

        if self._attempts.get(cell, 0) >= self._config.max_attempts_per_request:
            return AppraisalOutcome(
                status="dropped",
                publish=None,
                drop_reason="same_request_limited",
                audit=self._audit(
                    question,
                    observed_state_version=observed_state_version,
                    reason="same_request_limited",
                    degraded=False,
                ),
            )
        self._attempts[cell] = self._attempts.get(cell, 0) + 1

        request = self._build_request(question, observation_text, turn_id, generation_round, visual_context)
        started = self._clock()
        try:
            raw = self._call(request)
        except (TimeoutError, OSError, ConnectionError) as exc:
            return self._publish_failure(
                question,
                failure_kind="connection_error",
                error_code="jev_unavailable",
                degraded_reason="timeout",
                retry="same_request_limited",
                detail=f"{type(exc).__name__}: {exc}",
                elapsed_ms=self._elapsed_ms(started),
                observed_state_version=observed_state_version,
                turn_id=turn_id,
                generation_round=generation_round,
            )
        except Exception as exc:  # noqa: BLE001 - 评价分支异常只允许降级，不得上抛
            return self._publish_failure(
                question,
                failure_kind="schema_mismatch",
                error_code="jev_invalid_output",
                degraded_reason="schema_mismatch",
                retry="no",
                detail=f"{type(exc).__name__}: {exc}",
                elapsed_ms=self._elapsed_ms(started),
                observed_state_version=observed_state_version,
                turn_id=turn_id,
                generation_round=generation_round,
            )

        elapsed_ms = self._elapsed_ms(started)
        if elapsed_ms > limit_ms:
            return self._publish_failure(
                question,
                failure_kind="timeout",
                error_code="jev_unavailable",
                degraded_reason="timeout",
                retry="same_request_limited",
                detail=f"elapsed {elapsed_ms:.3f}ms > timeout {limit_ms}ms",
                elapsed_ms=elapsed_ms,
                observed_state_version=observed_state_version,
                turn_id=turn_id,
                generation_round=generation_round,
            )

        try:
            appraisal = validate_appraisal_output(
                raw,
                schema=self._schema,
                forbidden_keys=self._forbidden_keys,
                reason_max_length=self._config.reason_max_length,
            )
        except AppraisalOutputError as exc:
            return self._publish_failure(
                question,
                failure_kind=exc.kind,
                error_code="jev_invalid_output",
                degraded_reason=_degraded_reason(exc.kind),
                retry="no",
                detail=str(exc),
                elapsed_ms=elapsed_ms,
                observed_state_version=observed_state_version,
                turn_id=turn_id,
                generation_round=generation_round,
            )

        # 迟到保护：先按 state_version（T5 侧同口径），再按 deadline（T6 侧）。
        current_state_version = self._current_state_version(observed_state_version)
        if observed_state_version < current_state_version:
            return AppraisalOutcome(
                status="dropped",
                publish=None,
                drop_reason="appraisal_state_version_stale",
                audit=self._audit(
                    question,
                    observed_state_version=observed_state_version,
                    reason="appraisal_state_version_stale",
                    degraded=False,
                    extra={"current_state_version": current_state_version, "elapsed_ms": elapsed_ms},
                ),
            )
        if self._utcnow() > deadline:
            return AppraisalOutcome(
                status="dropped",
                publish=None,
                drop_reason="t6_late_dropped",
                audit=self._audit(
                    question,
                    observed_state_version=observed_state_version,
                    reason="t6_late_dropped",
                    degraded=False,
                    extra={"current_state_version": current_state_version, "elapsed_ms": elapsed_ms},
                ),
            )

        payload = project_restricted_to_payload(
            appraisal,
            question_id=question.question_id,
            probability_sum_tolerance=self._config.probability_sum_tolerance,
        )
        self._validate_payload(payload)
        publish = AppraisalPublish(
            question_id=question.question_id,
            payload=payload,
            turn_id=turn_id,
            generation_round=generation_round,
            observed_state_version=observed_state_version,
            audit=self._audit(
                question,
                observed_state_version=observed_state_version,
                reason="valid",
                degraded=False,
                extra={
                    "elapsed_ms": elapsed_ms,
                    "current_state_version": current_state_version,
                    "goal_state": appraisal["goal_state"],
                    "need_relevance": appraisal["need_relevance"],
                    "producer": "independent_llm",
                },
            ),
        )
        self._seen.add(cell)
        self.published.append(publish)
        self.coverage.mark_executed(question.question_id)
        if self._emit is not None:
            self._emit(publish)
        return AppraisalOutcome(status="published", publish=publish, audit=publish.audit)

    # ---- 内部
    def _resolve_question(self, question_id: str) -> Question:
        """取题；未知题或未启用的文本替代句直接失败（不得静默跳过）。"""
        question = self._bank.try_question(question_id)
        if question is None:
            raise QuestionBankError(f"未知 question_id：{question_id!r}")
        is_surrogate = any(
            question.question_id == surrogate.question_id for surrogate in self._bank.text_surrogates
        )
        if is_surrogate and not self._config.allow_text_surrogate:
            raise QuestionBankError(
                f"文本替代句 {question_id} 未启用（D9② 默认关闭，仅服务无图场景）"
            )
        return question

    def _build_request(
        self,
        question: Question,
        observation_text: str,
        turn_id: str,
        generation_round: int | None,
        visual_context: VisualGateContext | None,
    ) -> AppraisalRequest:
        """构造注入 callable 的请求（不含图像字节，只带 handle/hash）。"""
        evidence = (visual_context.visual_evidence if visual_context else None) or {}
        return AppraisalRequest(
            question_id=question.question_id,
            question_type=question.type,
            instructions=question.instructions,
            candidates=question.canonical_values,
            observation_text=observation_text,
            turn_id=turn_id,
            generation_round=generation_round,
            image_sha256=evidence.get("content_sha256"),
            vision_handle=evidence.get("vision_handle"),
        )

    def _publish_failure(
        self,
        question: Question,
        *,
        failure_kind: str,
        error_code: str,
        degraded_reason: str,
        retry: str,
        detail: str,
        elapsed_ms: float,
        observed_state_version: int,
        turn_id: str,
        generation_round: int | None,
    ) -> AppraisalOutcome:
        """发布降级事件（``source=deterministic_fallback``，**无 probabilities**）。"""
        payload = {
            "source": "deterministic_fallback",
            "degraded": True,
            "reason": error_code,
            "question_id": question.question_id,
            "probabilities_source": "deterministic_rule",
            "intent_created": False,
        }
        self._validate_payload(payload)
        publish = AppraisalPublish(
            question_id=question.question_id,
            payload=payload,
            turn_id=turn_id,
            generation_round=generation_round,
            observed_state_version=observed_state_version,
            audit=self._audit(
                question,
                observed_state_version=observed_state_version,
                reason=error_code,
                degraded=True,
                extra={
                    "failure_kind": failure_kind,
                    "degraded_reason": degraded_reason,
                    "retry": retry,
                    "detail": detail,
                    "elapsed_ms": elapsed_ms,
                    "producer": "independent_llm",
                },
            ),
        )
        self.published.append(publish)
        self.coverage.mark_executed(question.question_id)
        if self._emit is not None:
            self._emit(publish)
        return AppraisalOutcome(status="degraded", publish=publish, audit=publish.audit)

    def _audit(
        self,
        question: Question,
        *,
        observed_state_version: int,
        reason: str,
        degraded: bool,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """构造统一审计行（审计字段不进 payload，payload 是 ``additionalProperties=false``）。"""
        audit: dict[str, Any] = {
            "question_id": question.question_id,
            "execution_track": question.meta.execution_track,
            "requires_calibration": question.meta.requires_calibration,
            "reason": reason,
            "degraded": degraded,
            "observed_state_version": observed_state_version,
            "current_state_version": self._current_state_version(observed_state_version),
            "producer": "independent_llm",
            "evaluated_at": self._utcnow().isoformat(),
        }
        audit.update(dict(extra or {}))
        return audit

    def _current_state_version(self, fallback: int) -> int:
        """读取当前 state_version（无 provider 时退回发起时的快照）。"""
        if self._state_version_provider is None:
            return fallback
        return int(self._state_version_provider())

    def _elapsed_ms(self, started: float) -> float:
        """评价分支自身耗时。"""
        return max(0.0, (self._clock() - started) * 1000.0)

    def _validate_payload(self, payload: Mapping[str, Any]) -> None:
        """按 ``appraisalCreatedPayload`` 契约复核（schema 不可定位时跳过并记录）。"""
        validator = _payload_validator()
        if validator is None:
            self.payload_schema_checked = False
            return
        errors = sorted(validator.iter_errors(dict(payload)), key=lambda error: _path_key(error.path))
        if errors:
            raise MotivationV2Error(
                "motivation_event_invalid",
                f"appraisal payload 不满足契约：{errors[0].message}",
                "no",
                {"path": [str(part) for part in errors[0].path]},
            )
        self.payload_schema_checked = True


# ---------------------------------------------------------------- 投影与契约
def project_restricted_to_payload(
    appraisal: Mapping[str, Any],
    *,
    question_id: str,
    probability_sum_tolerance: float = PROBABILITY_SUM_TOLERANCE,
) -> dict[str, Any]:
    """§9.3：受限评价 → ``appraisalCreatedPayload`` 的**有损**投影。

    ``positive = clamp(valence,0,1)``、``negative = clamp(-valence,0,1)``、
    ``neutral = clamp(1 - positive - negative,0,1)``；三键构造保证和为 1，
    仍执行一次 float64 断言。arousal/control/certainty/need_relevance 只进审计，
    不得假装它们已进入状态。

    ``source`` 取 ``independent_llm``（AC-3 P2 载体，可用性由
    ``motivation_v2_ext.schema.json#/definitions/appraisalCreatedPayload`` 的枚举承载）。
    """
    valence = float(appraisal["valence"])
    positive = min(max(valence, 0.0), 1.0)
    negative = min(max(-valence, 0.0), 1.0)
    neutral = min(max(1.0 - positive - negative, 0.0), 1.0)
    probabilities = {"positive": positive, "negative": negative, "neutral": neutral}
    total = math.fsum(probabilities.values())
    if abs(total - 1.0) > probability_sum_tolerance:
        raise AppraisalOutputError(
            "out_of_range",
            f"投影概率和 {total!r} 与 1 的偏差超过 {probability_sum_tolerance}",
        )
    confidence = float(appraisal["confidence"])
    if not 0.0 <= confidence <= 1.0:
        raise AppraisalOutputError("out_of_range", f"confidence 越界：{confidence}")
    return {
        "source": "independent_llm",
        "degraded": False,
        "question_id": question_id,
        "probabilities": probabilities,
        "probabilities_source": "model",
        "confidence": confidence,
        "intent_created": False,
    }


def _degraded_reason(kind: str) -> str:
    """把故障分类映射到 ``jevResult.degraded_reason`` 四值枚举。"""
    if kind == "invalid_json":
        return "invalid_json"
    if kind in ("out_of_range",):
        return "out_of_range"
    if kind == "timeout":
        return "timeout"
    return "schema_mismatch"


# ---------------------------------------------------------------- 契约定位
def _repo_root() -> Path:
    """仓库根：``<repo>/CX-O-SERVER/server/autonomy/core/affect/evaluator.py`` → ``<repo>``。"""
    return Path(__file__).resolve().parents[4].parent


@lru_cache(maxsize=1)
def _payload_validator() -> Draft7Validator | None:
    """构造 ``appraisalCreatedPayload`` 校验器；schema 不可定位时返回 None。"""
    schema_dir = _repo_root() / "public" / "schema"
    ext_path = schema_dir / "motivation_v2_ext.schema.json"
    core_path = schema_dir / "motivation_v2.schema.json"
    if not ext_path.exists() or not core_path.exists():
        return None
    ext = json.loads(ext_path.read_text(encoding="utf-8"))
    core = json.loads(core_path.read_text(encoding="utf-8"))
    registry = Registry().with_resources(
        [
            (core_path.as_uri(), Resource.from_contents(core, default_specification=DRAFT7)),
            (ext_path.as_uri(), Resource.from_contents(ext, default_specification=DRAFT7)),
        ]
    )
    reference = f"{ext_path.as_uri()}#/definitions/appraisalCreatedPayload"
    return Draft7Validator({"$ref": reference}, registry=registry)


__all__ = [
    "ALLOWED_FIELDS",
    "APPRAISAL_TIMEOUT_MS_DEFAULT",
    "AppraisalEvaluator",
    "AppraisalOutcome",
    "AppraisalOutputError",
    "AppraisalPublish",
    "AppraisalRequest",
    "CoverageReport",
    "DEFAULT_FORBIDDEN_KEYS",
    "EvaluatorConfig",
    "FAULT_KINDS",
    "GOAL_STATES",
    "NEED_IDS",
    "SkipLedger",
    "SkipRecord",
    "VisualGateContext",
    "image_question_verdict",
    "project_restricted_to_payload",
    "validate_appraisal_output",
]
