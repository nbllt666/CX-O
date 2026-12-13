"""T14 动机/情绪 v2 离线回放：只读导出 JSONL，重建状态并复核状态哈希。

约束（可被单测直接断言）：

* **不联网、不调用模型**——本模块只导入标准库与 T5 纯函数 reducer；凡是需要
  ``EventStore`` / 模型 / HTTP 的路径都不在回放链路上。
* **时间只来自导出物**：``ReducerContext.now`` 取事件自身的 ``ts``，不读 wall clock，
  因此同一导出物任意次回放结果逐位相同。
* **定序只用 ``(seq, event_id)``**（多会话导出为 ``(session_id, seq, event_id)``），
  与 ``EventStore.replay`` / ``snapshot_hash`` 同口径，绝不用 ``ts`` 定序。
* **删除感知**：``deleted=1`` 的行 payload 已脱敏，回放会把它们记为 ``redacted``
  并带上 ``deletion_epoch``，同时把整体状态标记为"不可完整重建"，不假装还能复原。

回放产物（``ReplayResult``）供研究报告直接引用：

* ``snapshot_hash``：按导出 ``event`` 记录逐行重算的存储级状态哈希；
* ``hash_match``：与导出时写入 ``state_hash`` 记录的值是否一致；
* ``state_version`` / ``needs`` / ``episode_id`` / ``intent``：reducer 折叠出的状态摘要；
* ``redacted_events`` / ``skipped_events``：删除与不可回放明细；
* ``network_used`` / ``models_used``：恒为 ``False``（离线回放的自证位）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

_SERVER_ROOT = Path(os.path.dirname(os.path.abspath(__file__))).parents[0]
if str(_SERVER_ROOT) not in sys.path:  # 允许 ``python tools/affect_replay.py`` 直跑
    sys.path.insert(0, str(_SERVER_ROOT))

from server.autonomy.core.affect.models import (  # noqa: E402
    MotivationV2Error,
    canonical_json,
    sha256_hex,
)
from server.autonomy.core.affect.reducer import (  # noqa: E402
    DEFAULT_CATALOG,
    DEFAULT_CONFIG,
    NeedsCatalog,
    ReducerConfig,
    ReducerContext,
    apply,
    compute_intent,
    initial_state,
)
from server.autonomy.core.affect.episode import parse_ts  # noqa: E402
from server.autonomy.core.affect.models import EventEnvelope  # noqa: E402
from tools.affect_export import HASH_FIELDS, RECORD_VERSION  # noqa: E402

#: 空导出物的固定时间基准（不读 wall clock，保证回放确定性）。
EPOCH_TS = parse_ts("1970-01-01T00:00:00Z")

#: 回放可消费的信封键（其余键（如 ``payload_sha256`` / ``redacted``）只用于审计）。
ENVELOPE_KEYS: tuple[str, ...] = (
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
)


class ReplayError(Exception):
    """回放无法进行（导出物缺失、记录版本不认识、格式损坏）。"""

    def __init__(self, code: str, message: str, details: Mapping[str, Any] | None = None) -> None:
        """记录错误码、说明与明细。"""
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        """导出为可写入报告的字典。"""
        return {"code": self.code, "message": self.message, "details": self.details}


# ====================================================================== 导出物加载
@dataclass(frozen=True)
class ExportBundle:
    """加载后的导出物（逐条记录 + 可选清单）。"""

    path: Path
    records: tuple[dict[str, Any], ...]
    manifest: dict[str, Any] | None = None

    @property
    def export_id(self) -> str:
        """导出 id（取首条记录，缺记录时为空串）。"""
        return str(self.records[0].get("export_id")) if self.records else ""

    def of_type(self, record_type: str) -> tuple[dict[str, Any], ...]:
        """取出某类记录体（``body``）。"""
        return tuple(
            record["body"] for record in self.records if record.get("record_type") == record_type
        )


def load_export(path: str | os.PathLike[str]) -> ExportBundle:
    """读取导出 JSONL（可传 jsonl 路径或所在目录）。

    Args:
        path: ``<export_id>.jsonl`` 路径，或其所在目录（目录下必须恰好一个 jsonl）。

    Raises:
        ReplayError: 文件缺失/格式损坏/记录版本不支持。
    """
    target = Path(path)
    if target.is_dir():
        candidates = sorted(target.glob("*.jsonl"))
        if len(candidates) != 1:
            raise ReplayError(
                "replay_export_ambiguous",
                f"目录 {target} 下必须恰好一个 jsonl，实际 {len(candidates)} 个",
            )
        target = candidates[0]
    if not target.exists():
        raise ReplayError("replay_export_missing", f"导出文件不存在：{target}")

    records: list[dict[str, Any]] = []
    for lineno, raw in enumerate(target.read_text(encoding="utf-8").splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            record = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ReplayError(
                "replay_export_corrupt", f"第 {lineno} 行不是合法 JSON：{exc.msg}", {"line": lineno}
            ) from exc
        if record.get("record_version") != RECORD_VERSION:
            raise ReplayError(
                "replay_record_version_unsupported",
                f"记录版本不支持：{record.get('record_version')!r} != {RECORD_VERSION!r}",
                {"line": lineno},
            )
        if record.get("record_type") not in {
            "export_header", "event", "jev_candidate", "manual_correction",
            "policy_audit", "authorization", "model_version", "state_hash",
        }:
            raise ReplayError(
                "replay_record_type_unknown",
                f"第 {lineno} 行 record_type 未知：{record.get('record_type')!r}",
                {"line": lineno},
            )
        records.append(record)
    if not records:
        raise ReplayError("replay_export_corrupt", f"导出文件为空：{target}")

    manifest_path = target.with_name(target.name.replace(".jsonl", ".manifest.json"))
    manifest = None
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    return ExportBundle(path=target, records=tuple(records), manifest=manifest)


# ====================================================================== 回放
@dataclass(frozen=True)
class ReplayResult:
    """离线回放结果（哈希一致性 + 状态摘要 + 删除感知）。"""

    export_id: str
    export_path: str
    line_count: int
    event_count: int
    snapshot_hash: str
    exported_snapshot_hash: str | None
    store_snapshot_hash: str | None
    hash_match: bool
    store_hash_match: bool | None
    manifest_verified: bool | None
    file_sha256: str
    state_version: int
    state_digest: str
    needs: dict[str, float]
    episode_id: str | None
    intent: dict[str, Any]
    applied_events: int
    ignored_events: int
    rejected_events: int
    redacted_events: tuple[dict[str, Any], ...] = ()
    skipped_events: tuple[dict[str, Any], ...] = ()
    notes: tuple[str, ...] = ()
    network_used: bool = False
    models_used: bool = False

    @property
    def state_complete(self) -> bool:
        """状态是否可完整重建（存在脱敏/跳过事件即不可声称完整）。"""
        return not self.redacted_events and not self.skipped_events

    def to_dict(self) -> dict[str, Any]:
        """导出为可写入报告的字典。"""
        return {
            "export_id": self.export_id,
            "export_path": self.export_path,
            "line_count": self.line_count,
            "event_count": self.event_count,
            "snapshot_hash": self.snapshot_hash,
            "exported_snapshot_hash": self.exported_snapshot_hash,
            "store_snapshot_hash": self.store_snapshot_hash,
            "hash_match": self.hash_match,
            "store_hash_match": self.store_hash_match,
            "manifest_verified": self.manifest_verified,
            "file_sha256": self.file_sha256,
            "state_version": self.state_version,
            "state_digest": self.state_digest,
            "needs": dict(self.needs),
            "episode_id": self.episode_id,
            "intent": dict(self.intent),
            "applied_events": self.applied_events,
            "ignored_events": self.ignored_events,
            "rejected_events": self.rejected_events,
            "redacted_events": [dict(item) for item in self.redacted_events],
            "skipped_events": [dict(item) for item in self.skipped_events],
            "state_complete": self.state_complete,
            "notes": list(self.notes),
            "network_used": self.network_used,
            "models_used": self.models_used,
        }


def hash_event_records(bodies: Sequence[Mapping[str, Any]]) -> str:
    """按 ``EventStore.snapshot_hash`` 同口径计算导出行的状态哈希。"""
    rows = [[body[name] for name in HASH_FIELDS] for body in bodies]
    return sha256_hex(canonical_json(rows))


def _envelope_from_body(body: Mapping[str, Any]) -> dict[str, Any]:
    """把 ``event`` 记录体还原成 reducer 可消费的信封（只取契约键）。"""
    envelope = {key: body[key] for key in ENVELOPE_KEYS if key in body and body[key] is not None}
    envelope["schema_version"] = 1
    envelope["payload"] = dict(body.get("payload") or {})
    return envelope


def replay_export(
    path: str | os.PathLike[str] | ExportBundle,
    *,
    catalog: NeedsCatalog = DEFAULT_CATALOG,
    config: ReducerConfig = DEFAULT_CONFIG,
    verify_manifest: bool = True,
) -> ReplayResult:
    """离线回放一份导出物，复核哈希并按 ``(seq, event_id)`` 重建状态。

    Args:
        path: 导出 jsonl 路径/所在目录，或已加载的 ``ExportBundle``。
        catalog: needs 目录（默认冻结目录）。
        config: reducer 配置（默认草案默认值）。
        verify_manifest: 是否用清单复核文件 sha256。

    Returns:
        ``ReplayResult``。

    Raises:
        ReplayError: 导出物不可读或版本不支持。
    """
    bundle = path if isinstance(path, ExportBundle) else load_export(path)
    events = bundle.of_type("event")
    state_hash_records = bundle.of_type("state_hash")
    exported_hash = state_hash_records[0]["snapshot_hash"] if state_hash_records else None

    snapshot_hash = hash_event_records(events)
    file_sha256 = hashlib.sha256(bundle.path.read_bytes()).hexdigest()

    manifest_verified: bool | None = None
    if verify_manifest and bundle.manifest is not None:
        manifest_verified = bundle.manifest.get("file", {}).get("sha256") == file_sha256

    notes: list[str] = []
    redacted: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    applied = ignored = rejected = 0

    ordered = sorted(events, key=_order_key_for(events))
    state = None
    for body in ordered:
        if body.get("redacted") or body.get("deleted"):
            redacted.append(
                {
                    "seq": body["seq"],
                    "event_id": body["event_id"],
                    "deletion_epoch": body.get("deletion_epoch"),
                    "type": body["type"],
                }
            )
            continue
        try:
            event_envelope = EventEnvelope.from_dict(_envelope_from_body(body))
        except MotivationV2Error as exc:
            rejected += 1
            skipped.append(
                {"seq": body.get("seq"), "event_id": body.get("event_id"), "reason": exc.error_code}
            )
            continue
        if state is None:
            state = initial_state(catalog, now=parse_ts(event_envelope.ts))
        ctx = ReducerContext(now=parse_ts(event_envelope.ts), catalog=catalog, config=config)
        try:
            result = apply(state, event_envelope, ctx)
        except MotivationV2Error as exc:
            rejected += 1
            skipped.append(
                {"seq": body.get("seq"), "event_id": body.get("event_id"), "reason": exc.error_code}
            )
            continue
        state = result.state
        if result.outcome == "applied":
            applied += 1
        elif result.outcome == "rejected":
            rejected += 1
            skipped.append(
                {
                    "seq": body.get("seq"),
                    "event_id": body.get("event_id"),
                    "reason": result.error or "rejected",
                }
            )
        else:
            ignored += 1

    if state is None:
        state = initial_state(catalog, now=EPOCH_TS)
        notes.append("no_replayable_event")
    if redacted:
        notes.append(f"redacted_events:{len(redacted)}")
    if skipped:
        notes.append(f"skipped_events:{len(skipped)}")
    if exported_hash is None:
        notes.append("export_state_hash_missing")

    intent_now = parse_ts(ordered[-1]["ts"]) if ordered else EPOCH_TS
    intent = compute_intent(state, ReducerContext(now=intent_now))
    state_digest = sha256_hex(canonical_json(state.to_dict()))
    store_hash = state_hash_records[0].get("store_snapshot_hash") if state_hash_records else None

    return ReplayResult(
        export_id=bundle.export_id,
        export_path=str(bundle.path),
        line_count=len(bundle.records),
        event_count=len(events),
        snapshot_hash=snapshot_hash,
        exported_snapshot_hash=exported_hash,
        store_snapshot_hash=store_hash,
        hash_match=exported_hash is not None and exported_hash == snapshot_hash,
        store_hash_match=None if store_hash is None else store_hash == snapshot_hash,
        manifest_verified=manifest_verified,
        file_sha256=file_sha256,
        state_version=state.state_version,
        state_digest=state_digest,
        needs={key: round(value, 9) for key, value in state.need_values.items()},
        episode_id=None if state.episode is None else state.episode.episode_id,
        intent={
            "created": intent.created,
            "reason": intent.reason,
            "steer_force_null": intent.steer_force_null,
            "notices": list(intent.notices),
        },
        applied_events=applied,
        ignored_events=ignored,
        rejected_events=rejected,
        redacted_events=tuple(redacted),
        skipped_events=tuple(skipped),
        notes=tuple(notes),
        network_used=False,
        models_used=False,
    )


def _order_key_for(events: Sequence[Mapping[str, Any]]):
    """导出排序键：多会话用 ``(session_id, seq, event_id)``，单会话用 ``(seq, event_id)``。"""
    sessions = {str(body.get("session_id")) for body in events}
    if len(sessions) <= 1:
        return lambda body: (body["seq"], body["event_id"])
    return lambda body: (body["session_id"], body["seq"], body["event_id"])


# ====================================================================== CLI
def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口：离线回放一份导出物并打印哈希一致性。"""
    parser = argparse.ArgumentParser(description="动机 v2 导出物离线回放（零网络/零模型）")
    parser.add_argument("path", help="导出 jsonl 路径或所在目录")
    args = parser.parse_args(argv)
    try:
        result = replay_export(args.path)
    except ReplayError as exc:
        print(f"[ERROR] {exc.code}: {exc.message}")
        return 2
    print(f"[INFO] export_id={result.export_id} events={result.event_count} lines={result.line_count}")
    print(f"[INFO] snapshot_hash={result.snapshot_hash}")
    print(f"[INFO] hash_match={result.hash_match} store_hash_match={result.store_hash_match}")
    print(f"[INFO] state_version={result.state_version} redacted={len(result.redacted_events)}")
    print(f"[INFO] network_used={result.network_used} models_used={result.models_used}")
    return 0 if result.hash_match else 1


if __name__ == "__main__":  # pragma: no cover - 手动执行入口
    raise SystemExit(main())
