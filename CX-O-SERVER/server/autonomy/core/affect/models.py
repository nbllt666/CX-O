"""T3 事件存储的模型层：事件信封与 8 类 payload 的形状定义。

与冻结契约逐字段对齐（只读引用，不复制契约文件进本仓）：

* ``motivation_v2.schema.json#/definitions/event`` —— 信封 10 个必填字段
  （``schema_version`` / ``event_id`` / ``cxo_agent_id`` / ``session_id`` / ``seq`` /
  ``ts`` / ``type`` / ``privacy_class`` / ``state_version`` / ``payload``）；
  其中 ``state_version`` 必填（由 reducer 赋值），``generation_round`` 出现时 ``turn_id`` 必填。
* ``motivation_v2.schema.json#/definitions/need`` / ``episode`` / ``deletionReceipt``。
* ``motivation_v2_ext.schema.json#/definitions/*Payload`` —— 8 类事件载荷
  （``eventPayload.oneOf``，与 ``event.type`` 一一对应）。

本模块只负责「形状 / 取值域 / 规范化」，不含存储与业务逻辑；
``canonical`` 口径复用 ``canonicalization.md`` §4.1-4.2（键排序 + 紧凑分隔符 + UTF-8 +
``ensure_ascii=false``），**刻意不**复用 §4.3 的 float32 规则（那是
``candidate_execution_hash`` 的口径，套到事件 payload 会改写 ``probabilities`` 之类的数值）。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence, TypedDict

SCHEMA_VERSION = 1

# ---------------------------------------------------------------- 取值域（逐字来自 schema enum）
EVENT_TYPES: tuple[str, ...] = (
    "observation.text",
    "observation.asr",
    "observation.visual",
    "action.result",
    "appraisal.created",
    "calibration.manual",
    "lifecycle",
    "deletion.tombstone",
    "feedback",
    "calibration.affect",
)
PRIVACY_CLASSES: tuple[str, ...] = (
    "ephemeral",
    "local_metadata",
    "sensitive_content",
    "research_authorized",
)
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
NEED_SOURCES: tuple[str, ...] = (
    "v1_time",
    "action_success",
    "action_failure",
    "manual",
    "appraisal",
    "migration",
)
EPISODE_STATUSES: tuple[str, ...] = ("active", "decaying", "ended")
EVIDENCE_KINDS: tuple[str, ...] = ("event", "episode", "trace", "visual", "request", "export")
DELETION_SCOPES: tuple[str, ...] = ("agent", "session", "episode", "export")
DELETION_STATUSES: tuple[str, ...] = (
    "accepted",
    "propagating",
    "deleted",
    "failed",
    "pending_retry",
)
RETRY_VALUES: tuple[str, ...] = (
    "no",
    "same_request_limited",
    "after_repair",
    "rearbitrate",
    "safe_restart_once",
    "poll",
)


# ---------------------------------------------------------------- 异常契约（errors.md §4）
class MotivationV2Error(Exception):
    """动机 v2 域统一异常。

    ``error_code`` 逐字取自 ``errors.md`` §1，``retry`` 逐字取自 §2 六值枚举。
    """

    def __init__(
        self,
        error_code: str,
        message: str,
        retry: str = "no",
        details: dict[str, Any] | None = None,
    ) -> None:
        if retry not in RETRY_VALUES:
            raise ValueError(f"retry 必须是 {RETRY_VALUES} 之一，收到 {retry!r}")
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.retry = retry
        self.details = details


def invalid_event(message: str, details: dict[str, Any] | None = None) -> MotivationV2Error:
    """构造 ``motivation_event_invalid``（422 / retry=no）。"""
    return MotivationV2Error("motivation_event_invalid", message, "no", details)


# ---------------------------------------------------------------- canonical 序列化与指纹
def canonical_json(obj: Any) -> str:
    """按 canonicalization.md §4.1-4.2 序列化：键排序、紧凑分隔符、UTF-8、不转义非 ASCII。"""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def sha256_hex(text: str) -> str:
    """返回 ``text`` 的 UTF-8 SHA-256 小写 hex。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def payload_sha256(payload: Mapping[str, Any]) -> str:
    """payload 的幂等指纹：canonical JSON 后取 SHA-256（不读原文即可比较等价性）。"""
    return sha256_hex(canonical_json(dict(payload)))


def normalize_timestamp(value: str) -> str:
    """把任意 RFC3339 时间归一为定宽 UTC 串 ``YYYY-MM-DDTHH:MM:SS.sssZ``。

    定宽后字典序等于时间序（TTL 清理与展示依赖该性质）；毫秒以下精度按 schema 契约截断。
    """
    if not isinstance(value, str) or not value.strip():
        raise invalid_event("ts 必须是非空 RFC3339 字符串")
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00") if text.endswith("Z") else text)
    except ValueError as exc:
        raise invalid_event(f"ts 不是可解析的 RFC3339 时间：{value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    parsed = parsed.astimezone(timezone.utc)
    return parsed.strftime("%Y-%m-%dT%H:%M:%S.") + f"{parsed.microsecond // 1000:03d}Z"


# ---------------------------------------------------------------- 8 类事件载荷（ext.eventPayload）
class ObservationTextPayload(TypedDict, total=False):
    text: str
    lang: str | None
    is_final: bool
    turn_id: str | None


class ObservationAsrPayload(TypedDict, total=False):
    text: str
    lang: str | None
    confidence: float
    duration_ms: float
    is_final: bool


class VisualEvidence(TypedDict, total=False):
    visual_status: str
    vision_handle: str | None
    content_sha256: str | None
    calibration_passed: bool
    calibration_registry_version: str | None
    evaluation_set_version: str | None
    visual_single_weight: float
    visual_total_weight: float
    half_life_s: float
    expires_at: str
    fixture: bool
    missing_reason: str


class ObservationVisualPayload(TypedDict, total=False):
    visual_evidence: VisualEvidence
    mode: str
    fusion_delta: float


class ActionResultPayload(TypedDict, total=False):
    action_id: str
    outcome: str
    tool_name: str | None
    error_code: str | None
    result_sha256: str | None
    latency_ms: float
    state_version: int


class AppraisalCreatedPayload(TypedDict, total=False):
    source: str
    degraded: bool
    reason: str | None
    question_id: str | None
    probabilities: dict[str, float]
    probabilities_source: str
    confidence: float
    intent_created: bool
    episode_id: str | None
    model_revision: str | None
    head_version: str | None
    prompt_version: str | None
    calibration_version: str | None


class CalibrationManualPayload(TypedDict, total=False):
    need_id: str
    before: float
    after: float
    delta: float
    reason: str | None
    confirmed_by_human: bool
    cooldown_s: int
    state_version: int


class LifecyclePayload(TypedDict, total=False):
    event: str
    reason: str | None
    component: str
    state_version: int
    ts: str


class DeletionCounts(TypedDict):
    cxo: int
    cx_s: int


class DeletionTombstonePayload(TypedDict, total=False):
    deletion_id: str
    deletion_epoch: int
    scope: str
    redacted_counts: DeletionCounts
    failed_counts: DeletionCounts
    next_retry_at: str | None


EventPayload = (
    ObservationTextPayload
    | ObservationAsrPayload
    | ObservationVisualPayload
    | ActionResultPayload
    | AppraisalCreatedPayload
    | CalibrationManualPayload
    | LifecyclePayload
    | DeletionTombstonePayload
)

#: 各 payload 的必填键（逐条对应 ext schema 的 ``required``），用于入库前的形状校验。
PAYLOAD_REQUIRED: dict[str, tuple[str, ...]] = {
    "observation.text": ("text",),
    "observation.asr": ("text",),
    "observation.visual": ("visual_evidence",),
    "action.result": ("action_id", "outcome"),
    "appraisal.created": ("source",),
    "calibration.manual": ("need_id", "before", "after"),
    "lifecycle": ("event", "component", "state_version", "ts"),
    "deletion.tombstone": (
        "deletion_id",
        "deletion_epoch",
        "scope",
        "redacted_counts",
        "failed_counts",
        "next_retry_at",
    ),
    "feedback": ("rating", "intent_id", "intent_version"),
    "calibration.affect": ("target", "before", "after", "confirmed_by_human"),
}

_ACTION_OUTCOMES = ("success", "failure", "rejected", "unknown")
_APPRAISAL_SOURCES = ("jev", "deterministic_fallback", "rule", "manual", "independent_llm")
_LIFECYCLE_STATES = ("started", "stopped", "degraded", "recovered")

#: 信封已知键（``additionalProperties=false``）：出现未知键即视为违约载荷。
ENVELOPE_KEYS = frozenset(
    {
        "schema_version",
        "event_id",
        "cxo_agent_id",
        "session_id",
        "turn_id",
        "generation_round",
        "seq",
        "ts",
        "type",
        "privacy_class",
        "causation_id",
        "evidence_refs",
        "state_version",
        "payload",
    }
)


# ---------------------------------------------------------------- 事件信封
@dataclass(frozen=True)
class EvidenceRef:
    """``evidenceRef``：证据引用（``kind`` + ``ref``，可选内容哈希）。"""

    kind: str
    ref: str
    sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """导出为 schema 形状（``sha256`` 为 None 时省略）。"""
        data: dict[str, Any] = {"kind": self.kind, "ref": self.ref}
        if self.sha256 is not None:
            data["sha256"] = self.sha256
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "EvidenceRef":
        """从 schema 形状构造，非法取值抛 ``motivation_event_invalid``。"""
        if not isinstance(data, Mapping):
            raise invalid_event("evidence_refs 的每一项必须是对象")
        kind = data.get("kind")
        ref = data.get("ref")
        if kind not in EVIDENCE_KINDS:
            raise invalid_event(f"evidence_refs.kind 非法：{kind!r}")
        if not isinstance(ref, str) or not ref:
            raise invalid_event("evidence_refs.ref 必须是非空字符串")
        return cls(kind=kind, ref=ref, sha256=data.get("sha256"))


def _check_identifier(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise invalid_event(f"{name} 必须是非空字符串")
    if len(value) > 128:
        raise invalid_event(f"{name} 长度不得超过 128：{len(value)}")
    return value


def _check_payload(event_type: str, payload: Any) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise invalid_event("payload 必须是对象")
    data = dict(payload)
    for key in PAYLOAD_REQUIRED.get(event_type, ()):
        if key not in data:
            raise invalid_event(f"{event_type} 的 payload 缺少必填字段 {key!r}")
    if event_type == "action.result" and data.get("outcome") not in _ACTION_OUTCOMES:
        raise invalid_event(f"action.result.outcome 非法：{data.get('outcome')!r}")
    if event_type == "appraisal.created" and data.get("source") not in _APPRAISAL_SOURCES:
        raise invalid_event(f"appraisal.created.source 非法：{data.get('source')!r}")
    if event_type == "calibration.manual" and data.get("need_id") not in NEED_IDS:
        raise invalid_event(f"calibration.manual.need_id 非法：{data.get('need_id')!r}")
    if event_type == "lifecycle" and data.get("event") not in _LIFECYCLE_STATES:
        raise invalid_event(f"lifecycle.event 非法：{data.get('event')!r}")
    if event_type == "deletion.tombstone":
        if data.get("scope") not in DELETION_SCOPES:
            raise invalid_event(f"deletion.tombstone.scope 非法：{data.get('scope')!r}")
        epoch = data.get("deletion_epoch")
        if not isinstance(epoch, int) or epoch < 1:
            raise invalid_event("deletion.tombstone.deletion_epoch 必须是 >=1 的整数")
    return data


@dataclass(frozen=True)
class EventEnvelope:
    """事件信封。必填字段顺序与 schema ``required`` 顺序一致（``state_version`` 必填）。"""

    schema_version: int
    event_id: str
    cxo_agent_id: str
    session_id: str
    seq: int
    ts: str
    type: str
    privacy_class: str
    state_version: int
    payload: dict[str, Any]
    turn_id: str | None = None
    generation_round: int | None = None
    causation_id: str | None = None
    evidence_refs: tuple[EvidenceRef, ...] = ()

    # ---- 构造与校验
    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "EventEnvelope":
        """从 JSON 形状构造信封；任何违约（含缺 ``state_version``）抛 422 语义异常。"""
        if not isinstance(data, Mapping):
            raise invalid_event("事件必须是对象")
        unknown = set(data) - ENVELOPE_KEYS
        if unknown:
            raise invalid_event(f"事件含未知字段：{sorted(unknown)}")

        for key in ("schema_version", "event_id", "cxo_agent_id", "session_id", "seq",
                    "ts", "type", "privacy_class", "state_version", "payload"):
            if key not in data:
                raise invalid_event(f"事件缺少必填字段 {key!r}")

        schema_version = data["schema_version"]
        if schema_version != SCHEMA_VERSION:
            raise invalid_event(f"schema_version 必须为 {SCHEMA_VERSION}，收到 {schema_version!r}")

        seq = data["seq"]
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
            raise invalid_event(f"seq 必须是 >=0 的整数，收到 {seq!r}")

        state_version = data["state_version"]
        if not isinstance(state_version, int) or isinstance(state_version, bool) or state_version < 0:
            raise invalid_event(f"state_version 必须是 >=0 的整数，收到 {state_version!r}")

        event_type = data["type"]
        if event_type not in EVENT_TYPES:
            raise invalid_event(f"type 非法：{event_type!r}")

        privacy_class = data["privacy_class"]
        if privacy_class not in PRIVACY_CLASSES:
            raise invalid_event(f"privacy_class 非法：{privacy_class!r}")

        turn_id = data.get("turn_id")
        if turn_id is not None and not isinstance(turn_id, str):
            raise invalid_event("turn_id 必须是字符串或 null")

        generation_round = data.get("generation_round")
        if generation_round is not None:
            if not isinstance(generation_round, int) or isinstance(generation_round, bool) \
                    or generation_round < 1:
                raise invalid_event(f"generation_round 必须是 >=1 的整数，收到 {generation_round!r}")
            # schema allOf[0]：出现 generation_round 时 turn_id 必填
            if not turn_id:
                raise invalid_event("出现 generation_round 时 turn_id 必填")

        causation_id = data.get("causation_id")
        if causation_id is not None and not isinstance(causation_id, str):
            raise invalid_event("causation_id 必须是字符串或 null")

        raw_refs = data.get("evidence_refs") or ()
        if not isinstance(raw_refs, Sequence) or isinstance(raw_refs, (str, bytes)):
            raise invalid_event("evidence_refs 必须是数组")
        if len(raw_refs) > 64:
            raise invalid_event(f"evidence_refs 不得超过 64 项：{len(raw_refs)}")
        evidence_refs = tuple(EvidenceRef.from_dict(item) for item in raw_refs)

        return cls(
            schema_version=schema_version,
            event_id=_check_identifier("event_id", data["event_id"]),
            cxo_agent_id=_check_identifier("cxo_agent_id", data["cxo_agent_id"]),
            session_id=_check_identifier("session_id", data["session_id"]),
            seq=seq,
            ts=normalize_timestamp(data["ts"]),
            type=event_type,
            privacy_class=privacy_class,
            state_version=state_version,
            payload=_check_payload(event_type, data["payload"]),
            turn_id=turn_id,
            generation_round=generation_round,
            causation_id=causation_id,
            evidence_refs=evidence_refs,
        )

    # ---- 导出
    def to_dict(self) -> dict[str, Any]:
        """导出为 schema 形状（可缺省字段为 None 时省略，``evidence_refs`` 恒输出）。"""
        data: dict[str, Any] = {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "cxo_agent_id": self.cxo_agent_id,
            "session_id": self.session_id,
            "seq": self.seq,
            "ts": self.ts,
            "type": self.type,
            "privacy_class": self.privacy_class,
            "state_version": self.state_version,
            "payload": dict(self.payload),
        }
        if self.turn_id is not None:
            data["turn_id"] = self.turn_id
        if self.generation_round is not None:
            data["generation_round"] = self.generation_round
        if self.causation_id is not None:
            data["causation_id"] = self.causation_id
        if self.evidence_refs:
            data["evidence_refs"] = [ref.to_dict() for ref in self.evidence_refs]
        return data

    @property
    def payload_hash(self) -> str:
        """payload 的 canonical SHA-256（幂等判定用）。"""
        return payload_sha256(self.payload)


# ---------------------------------------------------------------- 落库行视图
@dataclass(frozen=True)
class StoredEvent:
    """``events`` 表的一行（回放视图）。``payload`` 为 None 且 ``deleted=1`` 即已脱敏。"""

    event_id: str
    cxo_agent_id: str
    session_id: str
    seq: int
    ts: str
    type: str
    privacy_class: str
    state_version: int | None
    payload: dict[str, Any] | None
    payload_sha256: str | None
    evidence_refs: tuple[dict[str, Any], ...] = ()
    turn_id: str | None = None
    generation_round: int | None = None
    causation_id: str | None = None
    deleted: int = 0
    deletion_epoch: int = 0

    @property
    def redacted(self) -> bool:
        """该行是否已被删除/脱敏（回放必须显式标注，不得假装还能重建原状态）。"""
        return bool(self.deleted)

    def to_dict(self) -> dict[str, Any]:
        """导出回放视图（含 ``redacted`` 标记，便于导出/校验直接消费）。"""
        return {
            "event_id": self.event_id,
            "cxo_agent_id": self.cxo_agent_id,
            "session_id": self.session_id,
            "seq": self.seq,
            "ts": self.ts,
            "type": self.type,
            "privacy_class": self.privacy_class,
            "state_version": self.state_version,
            "turn_id": self.turn_id,
            "generation_round": self.generation_round,
            "causation_id": self.causation_id,
            "payload": None if self.payload is None else dict(self.payload),
            "payload_sha256": self.payload_sha256,
            "evidence_refs": [dict(ref) for ref in self.evidence_refs],
            "deleted": self.deleted,
            "deletion_epoch": self.deletion_epoch,
            "redacted": self.redacted,
        }


# ---------------------------------------------------------------- need / episode
@dataclass(frozen=True)
class Need:
    """``motivation_v2.schema.json#/definitions/need``。"""

    need_id: str
    value: float
    confidence: float
    source: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        """导出为 schema 形状。"""
        return {
            "need_id": self.need_id,
            "value": self.value,
            "confidence": self.confidence,
            "source": self.source,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Need":
        """从 schema 形状构造并校验取值域。"""
        if data.get("need_id") not in NEED_IDS:
            raise invalid_event(f"need_id 非法：{data.get('need_id')!r}")
        if data.get("source") not in NEED_SOURCES:
            raise invalid_event(f"need.source 非法：{data.get('source')!r}")
        for key in ("value", "confidence"):
            number = data.get(key)
            if not isinstance(number, (int, float)) or not 0.0 <= float(number) <= 1.0:
                raise invalid_event(f"need.{key} 必须在 [0,1]：{number!r}")
        return cls(
            need_id=data["need_id"],
            value=float(data["value"]),
            confidence=float(data["confidence"]),
            source=data["source"],
            updated_at=normalize_timestamp(data["updated_at"]),
        )


@dataclass(frozen=True)
class Episode:
    """``motivation_v2.schema.json#/definitions/episode``（必填字段全集）。"""

    episode_id: str
    cxo_agent_id: str
    state_version: int
    started_at: str
    valence: float
    arousal: float
    control: float
    certainty: float
    confidence: float
    status: str
    evidence_refs: tuple[EvidenceRef, ...] = ()
    need_ids: tuple[str, ...] = ()
    updated_at: str | None = None
    ended_at: str | None = None
    appraisal: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """导出为 schema 形状。"""
        data: dict[str, Any] = {
            "episode_id": self.episode_id,
            "cxo_agent_id": self.cxo_agent_id,
            "state_version": self.state_version,
            "started_at": self.started_at,
            "valence": self.valence,
            "arousal": self.arousal,
            "control": self.control,
            "certainty": self.certainty,
            "confidence": self.confidence,
            "status": self.status,
            "evidence_refs": [ref.to_dict() for ref in self.evidence_refs],
        }
        if self.need_ids:
            data["need_ids"] = list(self.need_ids)
        if self.updated_at is not None:
            data["updated_at"] = self.updated_at
        if self.ended_at is not None:
            data["ended_at"] = self.ended_at
        if self.appraisal is not None:
            data["appraisal"] = dict(self.appraisal)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Episode":
        """从 schema 形状构造并校验取值范围。"""
        if data.get("status") not in EPISODE_STATUSES:
            raise invalid_event(f"episode.status 非法：{data.get('status')!r}")
        if not -1.0 <= float(data.get("valence", 0.0)) <= 1.0:
            raise invalid_event(f"episode.valence 必须在 [-1,1]：{data.get('valence')!r}")
        for key in ("arousal", "control", "certainty", "confidence"):
            number = float(data.get(key, 0.0))
            if not 0.0 <= number <= 1.0:
                raise invalid_event(f"episode.{key} 必须在 [0,1]：{data.get(key)!r}")
        refs = tuple(EvidenceRef.from_dict(item) for item in (data.get("evidence_refs") or ()))
        return cls(
            episode_id=_check_identifier("episode_id", data.get("episode_id")),
            cxo_agent_id=_check_identifier("cxo_agent_id", data.get("cxo_agent_id")),
            state_version=int(data.get("state_version", 0)),
            started_at=normalize_timestamp(data.get("started_at", "")),
            valence=float(data.get("valence", 0.0)),
            arousal=float(data.get("arousal", 0.0)),
            control=float(data.get("control", 0.0)),
            certainty=float(data.get("certainty", 0.0)),
            confidence=float(data.get("confidence", 0.0)),
            status=data["status"],
            evidence_refs=refs,
            need_ids=tuple(data.get("need_ids") or ()),
            updated_at=normalize_timestamp(data["updated_at"]) if data.get("updated_at") else None,
            ended_at=data.get("ended_at"),
            appraisal=data.get("appraisal"),
        )


# ---------------------------------------------------------------- 删除回执
@dataclass(frozen=True)
class DeletionReceipt:
    """``motivation_v2.schema.json#/definitions/deletionReceipt``。

    ``status='deleted'`` 只在两仓均成功、旧 ref 不可读、``failures`` 为空时成立
    （schema 两条 ``allOf`` 同时由存储层 CHECK 兜底）。
    """

    deletion_id: str
    status: str
    cxo_delete_ok: bool
    cx_s_delete_ok: bool
    all_old_refs_unreadable: bool
    deletion_epoch: int
    failures: tuple[str, ...] = ()
    cxo_deleted: int = 0
    cx_s_deleted: int = 0
    next_retry_at: str | None = None
    scope: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """导出为 schema ``deletionReceipt`` 形状（``scope`` 属请求侧，不进回执主体）。"""
        return {
            "deletion_id": self.deletion_id,
            "status": self.status,
            "cxo_delete_ok": self.cxo_delete_ok,
            "cx_s_delete_ok": self.cx_s_delete_ok,
            "cxo_deleted": self.cxo_deleted,
            "cx_s_deleted": self.cx_s_deleted,
            "failures": list(self.failures),
            "all_old_refs_unreadable": self.all_old_refs_unreadable,
            "next_retry_at": self.next_retry_at,
            "deletion_epoch": self.deletion_epoch,
        }

    @property
    def is_deleted(self) -> bool:
        """是否达到两仓终态 ``deleted``（不得由单侧成功推出）。"""
        return self.status == "deleted"
