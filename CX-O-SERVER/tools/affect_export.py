"""T14 动机/情绪 v2 研究导出：把事件库导出为**固定形状 JSONL**，默认脱敏。

数据来源只有一个：T3 事件存储（``server.autonomy.core.affect.events.EventStore``）。
本工具不写库、不联网、不调用模型，只**读**已落库的真相并投影成可离线回放的导出物。

导出物（``<export_id>.jsonl``，每行一个固定信封 ``{record_version, export_id,
record_type, record_index, body}``）：

| record_type | 来源 | 说明 |
|---|---|---|
| ``export_header`` | 本工具 | 导出元信息（agent/session/导出策略/脱敏策略版本） |
| ``event`` | ``events`` 表逐行 | 含 9 个回放哈希字段，脱敏后 payload + 被脱敏字段清单 |
| ``jev_candidate`` | ``appraisal.created`` | JEV 候选/概率/choice + 模型版本（双轨各自记录 model_revision/head_version） |
| ``manual_correction`` | ``calibration.manual`` | 人工修正（before/after/delta/confirmed_by_human） |
| ``policy_audit`` | 调用方提供 | ``intent`` / ``a10`` / ``ack`` 三类，逐条按 ext schema 校验 |
| ``authorization`` | 调用方提供 | 授权（研究用途、隐私类、被授权外部 ref） |
| ``model_version`` | 调用方提供 + 事件投影汇总 | 模型/评分口径版本 |
| ``state_hash`` | ``EventStore.snapshot_hash`` | 导出时的状态哈希（供离线回放比对） |

默认脱敏口径：**去原文 / 原图 / 音频 / 完整张量**，只保留 ``ref`` 与哈希。授权（
``ExportAuthorization``）只决定"哪些隐私类与哪些外部 ref 允许出现在导出里"，
**不**解除脱敏——研究导出始终不携带原文。

三道闸门全部 fail-closed（不通过则一行都不写）：

1. 导出前 schema 校验：未脱敏事件按 ``public/schema/motivation_v2.schema.json#
   /definitions/event`` 校验；``policy_audit`` 按 ext 的 ``intent`` /
   ``a10Attestation`` / ``steerAck`` 校验。
2. 导出策略：``ephemeral`` 永不导出；``sensitive_content`` 与外部 ref 需授权。
3. 产物隐私扫描：对最终 JSONL 逐行复核敏感键/长文本/张量/内联二进制，命中即阻断。

T14 边界（明确不做）：AC-13 的 30 场景评估报告需要真实交互数据，不在本工具内；
TTL 清理、跨进程写锁、加密均属其它 Task。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Sequence

_SERVER_ROOT = Path(os.path.dirname(os.path.abspath(__file__))).parents[0]
if str(_SERVER_ROOT) not in sys.path:  # 允许 ``python tools/affect_export.py`` 直跑
    sys.path.insert(0, str(_SERVER_ROOT))

from server.autonomy.core.affect.events import EventStore  # noqa: E402
from server.autonomy.core.affect.models import (  # noqa: E402
    PRIVACY_CLASSES,
    StoredEvent,
    canonical_json,
    sha256_hex,
)

#: 导出记录形状版本（改动行结构必须 +1，回放侧据此拒绝未知版本）
RECORD_VERSION = "motivation-export-v2.1.0"

#: 导出物默认落盘目录：``<CX-O-SERVER>/data/exports/motivation_v2/``
DEFAULT_OUT_DIR = Path(os.path.abspath(__file__)).parents[1] / "data" / "exports" / "motivation_v2"

RECORD_TYPES: tuple[str, ...] = (
    "export_header",
    "event",
    "jev_candidate",
    "manual_correction",
    "policy_audit",
    "authorization",
    "model_version",
    "state_hash",
)

#: ``policy_audit`` 允许的三类（逐条对应 ext schema 定义）。
POLICY_AUDIT_KINDS: dict[str, str] = {
    "intent": "intent",
    "a10": "a10Attestation",
    "ack": "steerAck",
}

#: 永不导出的隐私类：``ephemeral`` 按要求不留存、不可复现。
NON_EXPORTABLE_PRIVACY_CLASSES: tuple[str, ...] = ("ephemeral",)

#: 默认即可导出的隐私类（不含 ``sensitive_content``，它需要显式授权）。
DEFAULT_EXPORTABLE_PRIVACY_CLASSES: tuple[str, ...] = ("local_metadata", "research_authorized")

#: 需要授权才能导出的隐私类。
AUTHORIZATION_REQUIRED_PRIVACY_CLASSES: tuple[str, ...] = ("sensitive_content",)

#: 需要授权的外部证据 ref 类型（``event`` / ``episode`` 是导出内自引用，无需授权）。
AUTHORIZATION_REQUIRED_REF_KINDS: tuple[str, ...] = ("visual", "trace", "request", "export")

#: 脱敏键名黑名单（大小写不敏感，命中即脱敏为哈希标记）。
SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "text", "raw_text", "transcript", "utterance", "speech", "speech_text",
        "content", "body", "message", "messages", "chat_history", "conversation",
        "audio", "audio_b64", "audio_bytes", "wav", "pcm", "waveform",
        "image", "image_b64", "image_bytes", "img", "pixels", "frames", "frame",
        "thumbnail", "video", "video_bytes",
        "embedding", "embeddings", "vector", "vectors", "tensor", "tensors",
        "logits", "hidden_state", "hidden_states", "activation", "activations",
        "feature_vector", "attention", "attention_map",
        "prompt", "completion", "raw", "raw_payload", "payload_raw",
        "attachment", "attachments", "diary", "note", "note_text",
    }
)

#: 仅对特定事件类型生效的敏感键（人工填写的自由文本）。
SENSITIVE_KEYS_BY_TYPE: Mapping[str, frozenset[str]] = {
    "calibration.manual": frozenset({"reason"}),
}

#: 超长自由文本阈值（超过即视为原文内容，脱敏为哈希）。
MAX_FREE_TEXT_CHARS = 256
#: 数值数组被判为张量的最小长度。
MIN_TENSOR_LENGTH = 16
#: 内联 base64 探测阈值。
BASE64_MIN_CHARS = 512

_BASE64_RE = re.compile(r"^[A-Za-z0-9+/=\r\n]+$")

#: 参与 ``snapshot_hash`` 的字段顺序（与 ``EventStore.snapshot_hash`` 逐位一致）。
HASH_FIELDS: tuple[str, ...] = (
    "seq", "event_id", "ts", "type", "privacy_class",
    "state_version", "payload_sha256", "deleted", "deletion_epoch",
)


class ExportError(Exception):
    """导出被闸门阻断（fail-closed：阻断时一行都不写）。"""

    def __init__(self, code: str, message: str, details: Mapping[str, Any] | None = None) -> None:
        """记录错误码、说明与可审计明细。"""
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        """导出为可写进报告的字典。"""
        return {"code": self.code, "message": self.message, "details": self.details}


# ====================================================================== 授权
@dataclass(frozen=True)
class ExportAuthorization:
    """研究导出授权（谁在何时、为什么、覆盖哪些隐私类与外部 ref）。"""

    authorization_id: str
    granted_by: str
    granted_at: str
    scope: str = "research_export"
    privacy_classes: tuple[str, ...] = ("research_authorized", "sensitive_content")
    refs: tuple[str, ...] = ()
    expires_at: str | None = None
    purpose: str | None = None

    def __post_init__(self) -> None:
        """校验授权自身合法性（id 非空、隐私类在取值域内）。"""
        for name in ("authorization_id", "granted_by", "granted_at", "scope"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ExportError("export_authorization_invalid", f"授权字段 {name} 必须是非空字符串")
        unknown = [item for item in self.privacy_classes if item not in PRIVACY_CLASSES]
        if unknown:
            raise ExportError(
                "export_authorization_invalid",
                f"授权隐私类不在契约取值域内：{unknown}",
                {"allowed": list(PRIVACY_CLASSES)},
            )

    def covers_privacy_class(self, privacy_class: str) -> bool:
        """该授权是否覆盖某隐私类。"""
        return privacy_class in self.privacy_classes

    def covers_ref(self, ref: str) -> bool:
        """该授权是否覆盖某个外部 ref（精确匹配或 ``前缀*`` 通配）。"""
        for pattern in self.refs:
            if pattern == ref:
                return True
            if pattern.endswith("*") and ref.startswith(pattern[:-1]):
                return True
        return False

    def to_dict(self) -> dict[str, Any]:
        """导出为记录体（含被授权 ref 的 sha256，避免把定位串当原文外泄）。"""
        return {
            "authorization_id": self.authorization_id,
            "granted_by": self.granted_by,
            "granted_at": self.granted_at,
            "scope": self.scope,
            "privacy_classes": list(self.privacy_classes),
            "expires_at": self.expires_at,
            "purpose": self.purpose,
            "authorized_ref_count": len(self.refs),
            "authorized_ref_sha256": [sha256_hex(ref) for ref in self.refs],
        }


# ====================================================================== 结果
@dataclass(frozen=True)
class ExportResult:
    """一次导出的产物与自证信息。"""

    export_id: str
    jsonl_path: Path
    manifest_path: Path
    manifest: dict[str, Any]
    record_counts: dict[str, int]
    line_count: int
    snapshot_hash: str
    store_snapshot_hash: str
    privacy_findings: tuple[dict[str, Any], ...] = ()
    excluded: dict[str, int] = field(default_factory=dict)
    redacted_field_count: int = 0
    schema_checked: int = 0

    def to_dict(self) -> dict[str, Any]:
        """导出为可写入报告的字典。"""
        return {
            "export_id": self.export_id,
            "jsonl_path": str(self.jsonl_path),
            "manifest_path": str(self.manifest_path),
            "line_count": self.line_count,
            "record_counts": dict(self.record_counts),
            "snapshot_hash": self.snapshot_hash,
            "store_snapshot_hash": self.store_snapshot_hash,
            "privacy_findings": list(self.privacy_findings),
            "excluded": dict(self.excluded),
            "redacted_field_count": self.redacted_field_count,
            "schema_checked": self.schema_checked,
            "manifest": dict(self.manifest),
        }


# ====================================================================== 契约校验
def _repo_root() -> Path:
    """仓库根：``<repo>/CX-O-SERVER/tools/affect_export.py`` → ``<repo>``。"""
    return Path(os.path.abspath(__file__)).parents[2]


@lru_cache(maxsize=1)
def _validators() -> dict[str, Any]:
    """构造四类契约校验器（``event`` / ``intent`` / ``a10`` / ``ack``）；缺契约即阻断。"""
    from jsonschema import Draft7Validator
    from referencing import Registry, Resource
    from referencing.jsonschema import DRAFT7

    schema_dir = _repo_root() / "public" / "schema"
    core_path = schema_dir / "motivation_v2.schema.json"
    ext_path = schema_dir / "motivation_v2_ext.schema.json"
    if not core_path.exists() or not ext_path.exists():
        raise ExportError(
            "export_schema_unavailable",
            "找不到 public/schema 下的 motivation_v2 契约，导出前 schema 校验无法执行",
            {"core": str(core_path), "ext": str(ext_path)},
        )
    core = json.loads(core_path.read_text(encoding="utf-8"))
    ext = json.loads(ext_path.read_text(encoding="utf-8"))
    registry = Registry().with_resources(
        [
            (core_path.as_uri(), Resource.from_contents(core, default_specification=DRAFT7)),
            (ext_path.as_uri(), Resource.from_contents(ext, default_specification=DRAFT7)),
        ]
    )
    return {
        "event": Draft7Validator({"$ref": f"{core_path.as_uri()}#/definitions/event"}, registry=registry),
        "intent": Draft7Validator({"$ref": f"{ext_path.as_uri()}#/definitions/intent"}, registry=registry),
        "a10": Draft7Validator(
            {"$ref": f"{ext_path.as_uri()}#/definitions/a10Attestation"}, registry=registry
        ),
        "ack": Draft7Validator({"$ref": f"{ext_path.as_uri()}#/definitions/steerAck"}, registry=registry),
    }


def _validator(key: str):
    """取单个契约校验器（缓存在模块级，避免逐事件重读 schema）。"""
    return _validators()[key]


def _validate_event_shape(envelope: Mapping[str, Any]) -> None:
    """按 ``event`` 契约校验一条**未脱敏**事件；不通过即阻断导出。"""
    validator = _validator("event")
    errors = sorted(validator.iter_errors(dict(envelope)), key=lambda err: list(err.absolute_path))
    if errors:
        first = errors[0]
        raise ExportError(
            "export_schema_invalid",
            f"事件不满足 motivation_v2#event 契约：{first.message}",
            {"event_id": envelope.get("event_id"), "path": [str(p) for p in first.absolute_path]},
        )


def _validate_policy_audit(kind: str, body: Mapping[str, Any]) -> None:
    """按 ext 的 ``intent`` / ``a10Attestation`` / ``steerAck`` 校验审计记录。"""
    definition = POLICY_AUDIT_KINDS.get(kind)
    if definition is None:
        raise ExportError(
            "export_policy_audit_invalid",
            f"未知 policy_audit.kind={kind!r}，只接受 {sorted(POLICY_AUDIT_KINDS)}",
        )
    validator = _validator(kind)
    errors = sorted(validator.iter_errors(dict(body)), key=lambda err: list(err.absolute_path))
    if errors:
        first = errors[0]
        raise ExportError(
            "export_policy_audit_invalid",
            f"policy_audit[{kind}] 不满足 ext#{definition} 契约：{first.message}",
            {"kind": kind, "path": [str(p) for p in first.absolute_path]},
        )


# ====================================================================== 脱敏
def _is_number_sequence(value: Any) -> bool:
    """是否为纯数值序列（张量候选）。"""
    return (
        isinstance(value, (list, tuple))
        and len(value) >= MIN_TENSOR_LENGTH
        and all(isinstance(item, (int, float)) and not isinstance(item, bool) for item in value)
    )


def _redaction_marker(value: Any) -> dict[str, Any]:
    """把被脱敏的值替换成"只留哈希与规模"的标记。"""
    if isinstance(value, str):
        kind = "string"
        payload = value
        size = len(value)
    elif isinstance(value, (list, tuple)):
        kind = "array"
        payload = list(value)
        size = len(value)
    elif isinstance(value, Mapping):
        kind = "object"
        payload = dict(value)
        size = len(payload)
    else:
        kind = "scalar"
        payload = value
        size = 1
    return {
        "redacted": True,
        "value_type": kind,
        "value_sha256": sha256_hex(canonical_json(payload)),
        "value_size": size,
    }


def _is_inline_binary(text: str) -> bool:
    """探测内联二进制/base64/data URI。"""
    if text.startswith("data:"):
        return True
    if len(text) >= BASE64_MIN_CHARS and _BASE64_RE.match(text):
        return True
    return False


def redact_value(
    value: Any,
    *,
    event_type: str,
    path: str,
    redacted_fields: list[str],
) -> Any:
    """递归脱敏：敏感键、超长原文、张量、内联二进制一律替换为哈希标记。"""
    sensitive = SENSITIVE_KEYS | SENSITIVE_KEYS_BY_TYPE.get(event_type, frozenset())
    if isinstance(value, Mapping):
        output: dict[str, Any] = {}
        for key, item in value.items():
            child_path = f"{path}.{key}" if path else str(key)
            if str(key).lower() in sensitive:
                redacted_fields.append(child_path)
                output[key] = _redaction_marker(item)
                continue
            output[key] = redact_value(
                item, event_type=event_type, path=child_path, redacted_fields=redacted_fields
            )
        return output
    if isinstance(value, (list, tuple)):
        if _is_number_sequence(value):
            redacted_fields.append(path)
            return _redaction_marker(list(value))
        return [
            redact_value(item, event_type=event_type, path=f"{path}[{index}]", redacted_fields=redacted_fields)
            for index, item in enumerate(value)
        ]
    if isinstance(value, str):
        if _is_inline_binary(value) or len(value) > MAX_FREE_TEXT_CHARS:
            redacted_fields.append(path)
            return _redaction_marker(value)
        return value
    return value


def redact_payload(event_type: str, payload: Mapping[str, Any] | None) -> tuple[dict[str, Any] | None, list[str]]:
    """脱敏单个事件 payload，返回（脱敏后 payload，被脱敏字段路径）。"""
    if payload is None:
        return None, []
    redacted_fields: list[str] = []
    clean = redact_value(
        dict(payload), event_type=event_type, path="payload", redacted_fields=redacted_fields
    )
    return clean, redacted_fields


# ====================================================================== 隐私扫描
def _is_redaction_marker(node: Any) -> bool:
    """是否为合法脱敏标记（``{redacted: true, value_sha256: ...}``）。"""
    return isinstance(node, Mapping) and node.get("redacted") is True and "value_sha256" in node


def scan_privacy(record: Mapping[str, Any], *, prefix: str = "body") -> list[dict[str, Any]]:
    """扫描一条导出记录体（脱敏后）是否仍残留敏感内容。"""
    findings: list[dict[str, Any]] = []

    def walk(node: Any, path: str) -> None:
        if isinstance(node, Mapping):
            if _is_redaction_marker(node):
                return  # 合法脱敏标记：只留哈希与规模
            for key, item in node.items():
                child = f"{path}.{key}"
                if str(key).lower() in SENSITIVE_KEYS:
                    if not _is_redaction_marker(item):
                        findings.append({"path": child, "kind": "sensitive_key", "detail": str(key)})
                    continue
                walk(item, child)
            return
        if isinstance(node, (list, tuple)):
            if _is_number_sequence(node):
                findings.append({"path": path, "kind": "raw_tensor", "detail": f"length={len(node)}"})
                return
            for index, item in enumerate(node):
                walk(item, f"{path}[{index}]")
            return
        if isinstance(node, str):
            if node.startswith("data:"):
                findings.append({"path": path, "kind": "inline_data_uri", "detail": node[:16]})
            elif _is_inline_binary(node):
                findings.append({"path": path, "kind": "inline_base64", "detail": f"length={len(node)}"})
            elif len(node) > MAX_FREE_TEXT_CHARS:
                findings.append({"path": path, "kind": "long_text", "detail": f"length={len(node)}"})

    walk(record, prefix)
    return findings


def scan_records(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """扫描全部导出记录的**记录体**（信封键如 ``body`` 本身不参与判定）。"""
    findings: list[dict[str, Any]] = []
    for record in records:
        for finding in scan_privacy(dict(record.get("body") or {})):
            findings.append({"record_type": record.get("record_type"), **finding})
    return findings


# ====================================================================== 记录构造
def _record(export_id: str, record_type: str, index: int, body: Mapping[str, Any]) -> dict[str, Any]:
    """构造一行固定信封记录。"""
    return {
        "record_version": RECORD_VERSION,
        "export_id": export_id,
        "record_type": record_type,
        "record_index": index,
        "body": dict(body),
    }


def _envelope_from_stored(item: StoredEvent) -> dict[str, Any]:
    """把落库行还原成 schema ``event`` 形状（仅用于导出前契约校验）。"""
    envelope: dict[str, Any] = {
        "schema_version": 1,
        "event_id": item.event_id,
        "cxo_agent_id": item.cxo_agent_id,
        "session_id": item.session_id,
        "seq": item.seq,
        "ts": item.ts,
        "type": item.type,
        "privacy_class": item.privacy_class,
        "state_version": item.state_version,
        "payload": dict(item.payload or {}),
    }
    if item.turn_id is not None:
        envelope["turn_id"] = item.turn_id
    if item.generation_round is not None:
        envelope["generation_round"] = item.generation_round
    if item.causation_id is not None:
        envelope["causation_id"] = item.causation_id
    if item.evidence_refs:
        envelope["evidence_refs"] = [dict(ref) for ref in item.evidence_refs]
    return envelope


def _event_record_body(
    item: StoredEvent,
    *,
    payload: Mapping[str, Any] | None,
    schema_checked: bool,
    redacted_fields: Sequence[str],
) -> dict[str, Any]:
    """构造 ``event`` 记录体（含回放哈希所需的 9 个字段）。"""
    return {
        "schema_version": 1,
        "event_id": item.event_id,
        "cxo_agent_id": item.cxo_agent_id,
        "session_id": item.session_id,
        "seq": item.seq,
        "ts": item.ts,
        "type": item.type,
        "privacy_class": item.privacy_class,
        "state_version": item.state_version,
        "turn_id": item.turn_id,
        "generation_round": item.generation_round,
        "causation_id": item.causation_id,
        "payload": payload,
        "payload_sha256": item.payload_sha256,
        "evidence_refs": [dict(ref) for ref in item.evidence_refs],
        "deleted": item.deleted,
        "deletion_epoch": item.deletion_epoch,
        "redacted": item.redacted,
        "redacted_fields": list(redacted_fields),
        "schema_checked": schema_checked,
    }


def _jev_record_body(item: StoredEvent, payload: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """``appraisal.created`` → JEV 候选/概率记录（无概率时返回 None）。"""
    if not payload:
        return None
    probabilities = payload.get("probabilities")
    if not isinstance(probabilities, Mapping) or len(probabilities) < 1:
        return None
    candidates = [
        {"candidate": str(name), "probability": float(value)}
        for name, value in sorted(probabilities.items(), key=lambda pair: str(pair[0]))
    ]
    choice = max(candidates, key=lambda entry: (entry["probability"], entry["candidate"]))["candidate"]
    return {
        "event_id": item.event_id,
        "seq": item.seq,
        "ts": item.ts,
        "question_id": payload.get("question_id"),
        "candidates": candidates,
        "choice": choice,
        "confidence": payload.get("confidence"),
        "source": payload.get("source"),
        "degraded": payload.get("degraded", False),
        "probabilities_source": payload.get("probabilities_source"),
        "intent_created": payload.get("intent_created"),
        "episode_id": payload.get("episode_id"),
        # 双轨（在线 choice-token / 离线 pointer+score）各自记录自己的版本，不互相替代
        "model_version": {
            "model_revision": payload.get("model_revision"),
            "head_version": payload.get("head_version"),
            "prompt_version": payload.get("prompt_version"),
            "calibration_version": payload.get("calibration_version"),
        },
        "execution_track": payload.get("execution_track"),
    }


def _manual_record_body(item: StoredEvent, payload: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """``calibration.manual`` → 人工修正记录（自由文本 reason 只留哈希）。"""
    if not payload:
        return None
    reason = payload.get("reason")
    return {
        "event_id": item.event_id,
        "seq": item.seq,
        "ts": item.ts,
        "need_id": payload.get("need_id"),
        "before": payload.get("before"),
        "after": payload.get("after"),
        "delta": payload.get("delta"),
        "confirmed_by_human": payload.get("confirmed_by_human"),
        "cooldown_s": payload.get("cooldown_s"),
        "state_version": payload.get("state_version"),
        "reason_sha256": sha256_hex(canonical_json(reason)) if reason is not None else None,
    }


def _hash_rows(bodies: Sequence[Mapping[str, Any]]) -> str:
    """按 ``EventStore.snapshot_hash`` 同口径计算导出行的状态哈希。"""
    rows = [[body[name] for name in HASH_FIELDS] for body in bodies]
    return sha256_hex(canonical_json(rows))


def _order_key(session_scope: bool):
    """返回导出排序键（与 ``EventStore.replay`` 一致）。"""
    if session_scope:
        return lambda body: (body["seq"], body["event_id"])
    return lambda body: (body["session_id"], body["seq"], body["event_id"])


# ====================================================================== 主流程
def export_affect(
    *,
    cxo_agent_id: str,
    session_id: str | None = None,
    db_path: str | os.PathLike[str] | None = None,
    store: EventStore | None = None,
    export_id: str | None = None,
    out_dir: str | os.PathLike[str] | None = None,
    authorization: ExportAuthorization | None = None,
    model_version: Mapping[str, Any] | None = None,
    policy_audit: Sequence[Mapping[str, Any]] = (),
    now: str | None = None,
) -> ExportResult:
    """把事件库导出为脱敏 JSONL + 清单。

    Args:
        cxo_agent_id: 导出作用域 agent。
        session_id: 指定会话；None 表示该 agent 全部会话。
        db_path: 事件库路径（与 ``store`` 二选一）。
        store: 已打开的 ``EventStore``（优先；不会被本函数关闭）。
        export_id: 导出 id（默认随机生成，测试可注入以保证可复现）。
        out_dir: 落盘目录（默认 ``data/exports/motivation_v2``）。
        authorization: 研究授权；缺省时 ``sensitive_content`` 与外部 ref 一律不可导出。
        model_version: 模型/口径版本记录（可选）。
        policy_audit: ``intent`` / ``a10`` / ``ack`` 审计记录（各条 ``{kind, body}``）。
        now: 导出时间戳（RFC3339；默认取当前 UTC）。

    Returns:
        ``ExportResult``：产物路径、清单、哈希与自证信息。

    Raises:
        ExportError: 任一闸门未通过（此时不会产生任何文件）。
    """
    if store is None:
        if db_path is None:
            raise ExportError("export_argument_invalid", "必须提供 store 或 db_path")
        # 只读打开：导出完成后立即关闭自己打开的库（调用方传入的 store 不由本函数关闭）
        with EventStore(db_path) as owned:
            return export_affect(
                cxo_agent_id=cxo_agent_id,
                session_id=session_id,
                store=owned,
                export_id=export_id,
                out_dir=out_dir,
                authorization=authorization,
                model_version=model_version,
                policy_audit=policy_audit,
                now=now,
            )

    export_id = export_id or f"exp-{uuid.uuid4().hex[:16]}"
    stamp = now or _utc_now()
    out_dir = Path(out_dir) if out_dir is not None else DEFAULT_OUT_DIR
    redacted_fields_total = 0
    schema_checked = 0
    excluded: dict[str, int] = {}

    rows = store.replay(cxo_agent_id, session_id)
    order_key = _order_key(session_id is not None)

    event_bodies: list[dict[str, Any]] = []
    jev_bodies: list[dict[str, Any]] = []
    manual_bodies: list[dict[str, Any]] = []
    redacted_entries: list[list[int]] = []
    unauthorized_refs: list[dict[str, Any]] = []
    unauthorized_classes: list[dict[str, Any]] = []

    for item in sorted(rows, key=lambda row: order_key(_row_projection(row))):
        # ① 策略：ephemeral 不导出
        if item.privacy_class in NON_EXPORTABLE_PRIVACY_CLASSES:
            excluded["privacy_class:ephemeral"] = excluded.get("privacy_class:ephemeral", 0) + 1
            continue
        # ② 策略：内容事件需要授权
        if item.privacy_class in AUTHORIZATION_REQUIRED_PRIVACY_CLASSES and not (
            authorization is not None and authorization.covers_privacy_class(item.privacy_class)
        ):
            unauthorized_classes.append(
                {"event_id": item.event_id, "seq": item.seq, "privacy_class": item.privacy_class}
            )
            continue
        # ③ 策略：外部 ref 需要授权
        for ref in item.evidence_refs:
            kind = str(ref.get("kind"))
            target = str(ref.get("ref"))
            if kind in AUTHORIZATION_REQUIRED_REF_KINDS and not (
                authorization is not None and authorization.covers_ref(target)
            ):
                unauthorized_refs.append(
                    {"event_id": item.event_id, "seq": item.seq, "kind": kind, "ref": target}
                )
        # ④ 导出前 schema 校验（已脱敏行无 payload，标注 skipped）
        if not item.redacted:
            _validate_event_shape(_envelope_from_stored(item))
            schema_checked += 1

        payload, redacted_fields = redact_payload(item.type, item.payload)
        redacted_fields_total += len(redacted_fields)
        body = _event_record_body(
            item,
            payload=payload,
            schema_checked=not item.redacted,
            redacted_fields=redacted_fields,
        )
        event_bodies.append(body)
        if item.redacted:
            redacted_entries.append([item.seq, item.deletion_epoch])

        jev = _jev_record_body(item, payload) if item.type == "appraisal.created" else None
        if jev is not None:
            jev_bodies.append(jev)
        manual = _manual_record_body(item, payload) if item.type == "calibration.manual" else None
        if manual is not None:
            manual_bodies.append(manual)

    if unauthorized_classes:
        raise ExportError(
            "export_unauthorized_privacy_class",
            "存在未授权的内容级隐私类事件，导出已阻断（不允许静默丢弃）",
            {"events": unauthorized_classes},
        )
    if unauthorized_refs:
        raise ExportError(
            "export_unauthorized_ref",
            "存在未授权的外部证据 ref，导出已阻断（不允许静默丢证）",
            {"refs": unauthorized_refs},
        )

    audit_bodies: list[dict[str, Any]] = []
    for entry in policy_audit:
        kind = str(entry.get("kind") or "")
        body = entry.get("body") or {}
        if not isinstance(body, Mapping):
            raise ExportError("export_policy_audit_invalid", "policy_audit.body 必须是对象", {"kind": kind})
        _validate_policy_audit(kind, body)
        audit_bodies.append({"kind": kind, "record": dict(body)})

    snapshot_hash = _hash_rows(event_bodies)
    store_snapshot_hash = store.snapshot_hash(cxo_agent_id, session_id)

    checkpoint = (
        {session_id: store.checkpoint(cxo_agent_id, session_id)}
        if session_id is not None
        else {
            name: store.checkpoint(cxo_agent_id, name)
            for name in sorted({row.session_id for row in rows})
        }
    )

    header_body: dict[str, Any] = {
        "exported_at": stamp,
        "cxo_agent_id": cxo_agent_id,
        "session_id": session_id,
        "record_version": RECORD_VERSION,
        "source": {
            "store": "EventStore",
            "db": None if store is None else _store_label(store),
            "schema": "public/schema/motivation_v2.schema.json",
        },
        "policy": {
            "non_exportable_privacy_classes": list(NON_EXPORTABLE_PRIVACY_CLASSES),
            "default_exportable_privacy_classes": list(DEFAULT_EXPORTABLE_PRIVACY_CLASSES),
            "authorization_required_privacy_classes": list(AUTHORIZATION_REQUIRED_PRIVACY_CLASSES),
            "authorization_required_ref_kinds": list(AUTHORIZATION_REQUIRED_REF_KINDS),
            "desensitized": True,
            "redacted_payload_policy": "keys/long-text/tensor/inline-binary -> sha256 marker",
            "max_free_text_chars": MAX_FREE_TEXT_CHARS,
            "min_tensor_length": MIN_TENSOR_LENGTH,
        },
        "row_count": len(rows),
        "exported_event_count": len(event_bodies),
        "excluded": dict(sorted(excluded.items())),
        "authorized": authorization is not None,
    }

    state_hash_body: dict[str, Any] = {
        "snapshot_hash": snapshot_hash,
        "store_snapshot_hash": store_snapshot_hash,
        "algorithm": (
            "sha256(canonical_json([[seq,event_id,ts,type,privacy_class,state_version,"
            "payload_sha256,deleted,deletion_epoch],...]))"
        ),
        "order": ["seq", "event_id"] if session_id is not None else ["session_id", "seq", "event_id"],
        "event_count": len(event_bodies),
        "state_version": store.state_version,
        "checkpoint": checkpoint,
        "redacted_entries": redacted_entries,
    }

    model_body: dict[str, Any] = {
        "declared": dict(model_version) if model_version is not None else {},
        "event_model_revisions": sorted(
            {
                str(entry["model_version"]["model_revision"])
                for entry in jev_bodies
                if entry["model_version"]["model_revision"]
            }
        ),
        "event_head_versions": sorted(
            {
                str(entry["model_version"]["head_version"])
                for entry in jev_bodies
                if entry["model_version"]["head_version"]
            }
        ),
        "execution_tracks": sorted(
            {str(entry["execution_track"]) for entry in jev_bodies if entry["execution_track"]}
        ),
    }

    records: list[dict[str, Any]] = []
    index = 0
    for record_type, bodies in (
        ("export_header", [header_body]),
        ("event", event_bodies),
        ("jev_candidate", jev_bodies),
        ("manual_correction", manual_bodies),
        ("policy_audit", audit_bodies),
        ("authorization", [authorization.to_dict()] if authorization is not None else []),
        ("model_version", [model_body]),
        ("state_hash", [state_hash_body]),
    ):
        for body in bodies:
            records.append(_record(export_id, record_type, index, body))
            index += 1

    # 隐私扫描（产物级复核）：命中即阻断，且不落盘
    findings = scan_records(records)
    if findings:
        raise ExportError(
            "export_privacy_violation",
            f"导出产物隐私扫描发现 {len(findings)} 处疑似敏感内容，导出已阻断",
            {"findings": findings[:32], "total": len(findings)},
        )

    lines = [canonical_json(record) for record in records]
    content = "".join(line + "\n" for line in lines)
    payload_bytes = content.encode("utf-8")
    file_sha256 = hashlib.sha256(payload_bytes).hexdigest()

    out_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = out_dir / f"{export_id}.jsonl"
    jsonl_path.write_text(content, encoding="utf-8", newline="\n")

    record_counts = {name: 0 for name in RECORD_TYPES}
    for record in records:
        record_counts[record["record_type"]] += 1

    manifest = {
        "export_id": export_id,
        "record_version": RECORD_VERSION,
        "created_at": stamp,
        "cxo_agent_id": cxo_agent_id,
        "session_id": session_id,
        "file": {
            "name": jsonl_path.name,
            "sha256": file_sha256,
            "bytes": len(payload_bytes),
            "line_count": len(lines),
        },
        "entry_count": len(lines),
        "record_counts": record_counts,
        "excluded": dict(sorted(excluded.items())),
        "redacted_entries": redacted_entries,
        "redacted_field_count": redacted_fields_total,
        "schema_check": {"checked": schema_checked, "skipped_redacted": sum(1 for body in event_bodies if body["redacted"])},
        "privacy_scan": {"clean": True, "findings": 0},
        "state_hash": {
            "snapshot_hash": snapshot_hash,
            "store_snapshot_hash": store_snapshot_hash,
        },
        "authorization_id": None if authorization is None else authorization.authorization_id,
    }
    manifest_path = out_dir / f"{export_id}.manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    return ExportResult(
        export_id=export_id,
        jsonl_path=jsonl_path,
        manifest_path=manifest_path,
        manifest=manifest,
        record_counts=record_counts,
        line_count=len(lines),
        snapshot_hash=snapshot_hash,
        store_snapshot_hash=store_snapshot_hash,
        privacy_findings=(),
        excluded=dict(sorted(excluded.items())),
        redacted_field_count=redacted_fields_total,
        schema_checked=schema_checked,
    )


def _row_projection(row: StoredEvent) -> dict[str, Any]:
    """抽出排序所需的三个键（避免为排序构造整行）。"""
    return {"session_id": row.session_id, "seq": row.seq, "event_id": row.event_id}


def _store_label(store: EventStore) -> str:
    """事件库的可审计标签（库文件名，不含绝对路径）。"""
    return Path(str(getattr(store, "_db_path", ":memory:"))).name or ":memory:"


def _utc_now() -> str:
    """当前 UTC 时间（定宽毫秒串，与 ``models.normalize_timestamp`` 同格式）。"""
    current = datetime.now(timezone.utc)
    return current.strftime("%Y-%m-%dT%H:%M:%S.") + f"{current.microsecond // 1000:03d}Z"


# ====================================================================== CLI
def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口：对指定事件库执行一次真实导出。"""
    parser = argparse.ArgumentParser(description="动机 v2 研究导出（脱敏 JSONL + 清单）")
    parser.add_argument("--db", required=True, help="事件库路径（T3 生成的 sqlite）")
    parser.add_argument("--agent", required=True, help="cxo_agent_id")
    parser.add_argument("--session", default=None, help="session_id（缺省=该 agent 全部会话）")
    parser.add_argument("--export-id", default=None, help="导出 id（缺省随机）")
    parser.add_argument("--out", default=None, help="输出目录")
    parser.add_argument("--authorize-privacy", action="append", default=None,
                        help="授权隐私类（可重复，如 sensitive_content）")
    parser.add_argument("--authorize-ref", action="append", default=None,
                        help="授权外部 ref 或前缀*（可重复）")
    args = parser.parse_args(argv)

    authorization = None
    if args.authorize_privacy or args.authorize_ref:
        authorization = ExportAuthorization(
            authorization_id="cli-authorization",
            granted_by="cli",
            granted_at=_utc_now(),
            privacy_classes=tuple(args.authorize_privacy or ("research_authorized",)),
            refs=tuple(args.authorize_ref or ()),
        )
    try:
        result = export_affect(
            cxo_agent_id=args.agent,
            session_id=args.session,
            db_path=args.db,
            export_id=args.export_id,
            out_dir=args.out,
            authorization=authorization,
        )
    except ExportError as exc:
        print(f"[ERROR] {exc.code}: {exc.message}")
        return 2
    print(f"[INFO] export_id={result.export_id} lines={result.line_count} sha256={result.manifest['file']['sha256']}")
    print(f"[INFO] snapshot_hash={result.snapshot_hash} store_snapshot_hash={result.store_snapshot_hash}")
    print(f"[INFO] jsonl={result.jsonl_path}")
    return 0


if __name__ == "__main__":  # pragma: no cover - 手动执行入口
    raise SystemExit(main())
