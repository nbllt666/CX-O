"""T14 导出/回放测试：导出 schema、脱敏、隐私扫描、授权、回放零网络与哈希一致性。

| 用例 | 覆盖点 |
|---|---|
| E01 | 导出物为固定形状 JSONL + 清单字段完整（export_id/文件 sha256/条目数） |
| E02 | 导出前 schema 校验：活事件逐条过 ``motivation_v2#event``；违约信封即阻断 |
| E03 | 默认脱敏：原文/张量/内联二进制被替换为哈希标记，明文不出现在产物里 |
| E04 | 隐私扫描闸门：绕过脱敏时产物扫描命中即阻断且不落盘 |
| E05 | ``scan_records`` 对敏感键/张量/base64/data URI/长文本逐类命中 |
| E06 | 未授权的 ``sensitive_content`` 事件不可导出（fail-closed） |
| E07 | 未授权的外部 ``visual`` ref 不可导出；授权后成功且 ref 保留 |
| E08 | ``ephemeral`` 事件不导出且计数留痕，哈希只覆盖导出行 |
| E09 | JEV 候选/概率、人工修正（reason 只留哈希）投影正确 |
| E10 | ``policy_audit`` 三类（intent/a10/ack）按 ext 契约校验，非法即阻断 |
| E11 | 回放哈希与导出时一致；同一库重复导出 3 次哈希逐位相同 |
| E12 | 回放零网络：socket 被禁用下仍可完成，``network_used/models_used`` 为 False |
| E13 | 删除后导出：``redacted`` + ``deletion_epoch`` 标注，状态标记为不可完整重建 |
| E14 | 清单可校验文件完整性，篡改后 ``manifest_verified`` 变 False |
| E15 | 未知记录版本的回放被拒绝 |
| E16 | 导出只读：不推进 ``state_version``、不改库内 payload |

运行：``python -m pytest -q tests/test_affect_export.py``
"""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

import pytest

from server.autonomy.core.affect.events import EventStore
from tools import affect_export, affect_replay
from tools.affect_export import (
    RECORD_VERSION,
    SENSITIVE_KEYS,
    ExportAuthorization,
    ExportError,
    export_affect,
    scan_records,
)
from tools.affect_replay import ReplayError, load_export, replay_export

AGENT = "agent-default"
SESSION = "session-1"
TS = "2026-12-12T12:00:00Z"
LONG_TEXT = "这是用户原话，必须脱敏。" * 8
TENSOR = [round(index / 100.0, 4) for index in range(20)]


# ================================================================ 夹具与工具
def make_event(
    event_id: str,
    seq: int,
    state_version: int,
    *,
    payload: dict[str, Any] | None = None,
    type_: str = "observation.text",
    privacy_class: str = "research_authorized",
    **extra: Any,
) -> dict[str, Any]:
    """构造 schema 形状的事件（默认 observation.text / research_authorized）。"""
    event = {
        "schema_version": 1,
        "event_id": event_id,
        "cxo_agent_id": AGENT,
        "session_id": SESSION,
        "seq": seq,
        "ts": f"2026-12-12T12:00:{seq:02d}Z",
        "type": type_,
        "privacy_class": privacy_class,
        "state_version": state_version,
        "payload": payload if payload is not None else {"text": LONG_TEXT, "lang": "zh"},
    }
    event.update(extra)
    return event


def seed_events() -> list[dict[str, Any]]:
    """一组覆盖 5 类事件的最小合法序列（seq 0..4）。"""
    return [
        make_event("ev-0", 0, 0, payload={"text": LONG_TEXT, "lang": "zh"}),
        make_event(
            "ev-1", 1, 1,
            type_="action.result",
            payload={"action_id": "act-1", "outcome": "success", "tool_name": "search",
                     "latency_ms": 12.5, "state_version": 1},
        ),
        make_event(
            "ev-2", 2, 2,
            type_="appraisal.created",
            payload={
                "source": "jev",
                "question_id": "q-c01",
                "probabilities": {"curious": 0.25, "tired": 0.75},
                "probabilities_source": "model",
                "confidence": 0.8,
                "intent_created": False,
                "episode_id": "episode-1",
                "model_revision": "strata-gguf-r3",
                "head_version": "pointer-head-v2",
                "prompt_version": "t6-prompt-v1",
                "calibration_version": "calib-v1",
            },
        ),
        make_event(
            "ev-3", 3, 3,
            type_="calibration.manual",
            payload={"need_id": "curiosity", "before": 0.2, "after": 0.35, "delta": 0.15,
                     "reason": "用户手动拉升好奇心", "confirmed_by_human": True,
                     "cooldown_s": 60, "state_version": 3},
        ),
        make_event(
            "ev-4", 4, 4,
            type_="lifecycle",
            payload={"event": "started", "component": "affect-engine", "state_version": 4,
                     "ts": "2026-12-12T12:00:04Z"},
        ),
    ]


def seed_store(store: EventStore, events: list[dict[str, Any]] | None = None) -> None:
    """把事件序列灌进事件库（断言全部 200 语义）。"""
    for event in events if events is not None else seed_events():
        result = store.append(event)
        assert result.accepted, (event["event_id"], result.to_dict())


@pytest.fixture()
def store(tmp_path: Path) -> EventStore:
    """每个用例独立的事件库（用完关闭，避免 Windows 文件占用）。"""
    instance = EventStore(tmp_path / "affect.db")
    try:
        yield instance
    finally:
        instance.close()


def make_authorization(**overrides: Any) -> ExportAuthorization:
    """研究授权夹具（默认覆盖 sensitive_content 与 visual:// 前缀）。"""
    data: dict[str, Any] = {
        "authorization_id": "auth-1",
        "granted_by": "human-operator",
        "granted_at": TS,
        "privacy_classes": ("research_authorized", "sensitive_content"),
        "refs": ("visual://frames/*",),
        "purpose": "AC-13 30 场景研究评估",
    }
    data.update(overrides)
    return ExportAuthorization(**data)


def read_lines(path: Path) -> list[dict[str, Any]]:
    """读回 JSONL 记录。"""
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def bodies(path: Path, record_type: str) -> list[dict[str, Any]]:
    """取某类记录体。"""
    return [item["body"] for item in read_lines(path) if item["record_type"] == record_type]


# ================================================================ E01 结构
def test_e01_export_shape_and_manifest(store: EventStore, tmp_path: Path) -> None:
    """导出物是固定形状 JSONL，清单含 export_id / 文件 sha256 / 条目数。"""
    seed_store(store)
    result = export_affect(
        cxo_agent_id=AGENT, session_id=SESSION, store=store,
        export_id="exp-e01", out_dir=tmp_path / "out",
    )

    records = read_lines(result.jsonl_path)
    assert result.line_count == len(records) == result.manifest["entry_count"]
    for record in records:
        assert set(record) == {"record_version", "export_id", "record_type", "record_index", "body"}
        assert record["record_version"] == RECORD_VERSION
        assert record["export_id"] == "exp-e01"
    assert [record["record_index"] for record in records] == list(range(len(records)))
    assert [record["record_type"] for record in records] == [
        "export_header",
        "event", "event", "event", "event", "event",
        "jev_candidate", "manual_correction",
        "model_version", "state_hash",
    ]

    manifest = json.loads(result.manifest_path.read_text(encoding="utf-8"))
    assert manifest["export_id"] == "exp-e01"
    assert manifest["entry_count"] == len(records)
    assert sum(manifest["record_counts"].values()) == manifest["entry_count"]
    assert manifest["file"]["line_count"] == len(records)
    assert manifest["file"]["sha256"] == result.manifest["file"]["sha256"]
    import hashlib

    assert manifest["file"]["sha256"] == hashlib.sha256(result.jsonl_path.read_bytes()).hexdigest()
    assert manifest["privacy_scan"] == {"clean": True, "findings": 0}


# ================================================================ E02 schema 校验
def test_e02_pre_export_schema_check(store: EventStore, tmp_path: Path) -> None:
    """活事件逐条过 ``event`` 契约；违约信封在导出前即被阻断。"""
    seed_store(store)
    result = export_affect(
        cxo_agent_id=AGENT, session_id=SESSION, store=store,
        export_id="exp-e02", out_dir=tmp_path / "out",
    )
    assert result.schema_checked == len(seed_events())
    assert result.manifest["schema_check"] == {"checked": 5, "skipped_redacted": 0}

    broken = make_event("ev-bad", 0, 0)
    broken["privacy_class"] = "not_a_class"
    with pytest.raises(ExportError) as excinfo:
        affect_export._validate_event_shape(broken)
    assert excinfo.value.code == "export_schema_invalid"


# ================================================================ E03 脱敏
def test_e03_default_redaction(store: EventStore, tmp_path: Path) -> None:
    """默认脱敏：原文与张量替换为哈希标记，明文不出现在产物里。"""
    seed_store(
        store,
        [
            make_event("ev-0", 0, 0, payload={"text": "原话", "lang": "zh"}),
            make_event(
                "ev-1", 1, 1,
                type_="observation.visual",
                payload={
                    "visual_evidence": {
                        "visual_status": "observed",
                        "vision_handle": "visual://frames/1",
                        "content_sha256": "a" * 64,
                    },
                    "mode": "enabled",
                },
            ),
        ],
    )
    result = export_affect(
        cxo_agent_id=AGENT, session_id=SESSION, store=store,
        export_id="exp-e03", out_dir=tmp_path / "out",
    )

    raw_text = result.jsonl_path.read_text(encoding="utf-8")
    assert "原话" not in raw_text

    events = bodies(result.jsonl_path, "event")
    text_payload = events[0]["payload"]["text"]
    assert text_payload["redacted"] is True
    assert len(text_payload["value_sha256"]) == 64
    assert events[0]["redacted_fields"] == ["payload.text"]
    assert events[0]["payload"]["lang"] == "zh"  # 非敏感字段保留

    visual_payload = events[1]["payload"]["visual_evidence"]
    assert visual_payload["vision_handle"] == "visual://frames/1"  # ref 保留
    assert visual_payload["content_sha256"] == "a" * 64  # 哈希保留

    # 张量与内联二进制：即使在契约未开放的字段上也只留哈希
    tensor_payload, tensor_fields = affect_export.redact_payload(
        "observation.visual", {"visual_evidence": {"latent_shape": TENSOR}}
    )
    marker = tensor_payload["visual_evidence"]["latent_shape"]
    assert marker["redacted"] is True and marker["value_type"] == "array"
    assert marker["value_size"] == len(TENSOR)
    assert tensor_fields == ["payload.visual_evidence.latent_shape"]

    binary_payload, binary_fields = affect_export.redact_payload(
        "observation.asr", {"text": "data:audio/wav;base64,AAAA"}
    )
    assert binary_payload["text"]["redacted"] is True
    assert binary_fields == ["payload.text"]
    assert result.redacted_field_count == 1


# ================================================================ E04 隐私闸门
def test_e04_privacy_scan_blocks_output(
    store: EventStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """绕过脱敏时，产物级隐私扫描必须阻断，且一行都不落盘。"""
    seed_store(store)
    monkeypatch.setattr(
        affect_export, "redact_payload", lambda event_type, payload: (dict(payload or {}), [])
    )
    out = tmp_path / "blocked"
    with pytest.raises(ExportError) as excinfo:
        export_affect(
            cxo_agent_id=AGENT, session_id=SESSION, store=store,
            export_id="exp-e04", out_dir=out,
        )
    assert excinfo.value.code == "export_privacy_violation"
    assert excinfo.value.details["total"] >= 1
    assert not list(out.glob("*.jsonl")) if out.exists() else True
    assert not list(out.glob("*.manifest.json")) if out.exists() else True


# ================================================================ E05 扫描器
def test_e05_scan_records_categories() -> None:
    """``scan_records`` 对敏感键、张量、base64、data URI、长文本逐类命中。"""
    record = {
        "record_type": "event",
        "body": {
            "payload": {
                "text": "原话",
                "tensor_value": TENSOR,
                "blob_value": "A" * 600,
                "uri_value": "data:image/png;base64,AAAA",
                "long_value": "长" * 400,
                "safe": "ok",
                "redacted_ok": {"redacted": True, "value_sha256": "b" * 64, "value_type": "string"},
            }
        },
    }
    kinds = {finding["kind"] for finding in scan_records([record])}
    assert kinds == {"sensitive_key", "raw_tensor", "inline_base64", "inline_data_uri", "long_text"}
    assert scan_records([{"record_type": "event", "body": {"payload": {"safe": "ok"}}}]) == []
    assert "text" in SENSITIVE_KEYS


# ================================================================ E06 授权（隐私类）
def test_e06_unauthorized_sensitive_content_blocked(store: EventStore, tmp_path: Path) -> None:
    """未授权的 ``sensitive_content`` 事件不可导出（阻断且不静默丢弃）。"""
    seed_store(store, [make_event("ev-0", 0, 0, privacy_class="sensitive_content")])
    out = tmp_path / "unauth"
    with pytest.raises(ExportError) as excinfo:
        export_affect(
            cxo_agent_id=AGENT, session_id=SESSION, store=store,
            export_id="exp-e06", out_dir=out,
        )
    assert excinfo.value.code == "export_unauthorized_privacy_class"
    assert excinfo.value.details["events"][0]["event_id"] == "ev-0"
    assert not out.exists() or not list(out.iterdir())

    result = export_affect(
        cxo_agent_id=AGENT, session_id=SESSION, store=store,
        export_id="exp-e06b", out_dir=tmp_path / "auth",
        authorization=make_authorization(),
    )
    assert result.manifest["authorization_id"] == "auth-1"
    assert bodies(result.jsonl_path, "authorization")[0]["privacy_classes"] == [
        "research_authorized", "sensitive_content",
    ]


# ================================================================ E07 授权（ref）
def test_e07_unauthorized_ref_blocked_then_authorized(store: EventStore, tmp_path: Path) -> None:
    """外部 ``visual`` ref 未授权即阻断；授权后成功且 ref 原文保留（只留 ref）。"""
    event = make_event(
        "ev-0", 0, 0,
        type_="observation.visual",
        payload={"visual_evidence": {"visual_status": "observed", "vision_handle": "visual://frames/7"}},
        evidence_refs=[{"kind": "visual", "ref": "visual://frames/7", "sha256": "c" * 64}],
    )
    seed_store(store, [event])

    with pytest.raises(ExportError) as excinfo:
        export_affect(
            cxo_agent_id=AGENT, session_id=SESSION, store=store,
            export_id="exp-e07", out_dir=tmp_path / "unauth",
        )
    assert excinfo.value.code == "export_unauthorized_ref"
    assert excinfo.value.details["refs"][0]["ref"] == "visual://frames/7"

    result = export_affect(
        cxo_agent_id=AGENT, session_id=SESSION, store=store,
        export_id="exp-e07b", out_dir=tmp_path / "auth",
        authorization=make_authorization(refs=("visual://frames/*",)),
    )
    exported = bodies(result.jsonl_path, "event")[0]
    assert exported["evidence_refs"] == [
        {"kind": "visual", "ref": "visual://frames/7", "sha256": "c" * 64}
    ]


# ================================================================ E08 ephemeral
def test_e08_ephemeral_excluded_and_hash_scope(store: EventStore, tmp_path: Path) -> None:
    """``ephemeral`` 不导出且计数留痕；状态哈希只覆盖导出行（与库内哈希不同）。"""
    seed_store(
        store,
        [
            make_event("ev-0", 0, 0),
            make_event("ev-1", 1, 1, privacy_class="ephemeral"),
        ],
    )
    result = export_affect(
        cxo_agent_id=AGENT, session_id=SESSION, store=store,
        export_id="exp-e08", out_dir=tmp_path / "out",
    )

    assert result.excluded == {"privacy_class:ephemeral": 1}
    assert len(bodies(result.jsonl_path, "event")) == 1
    assert result.manifest["excluded"] == {"privacy_class:ephemeral": 1}
    assert result.snapshot_hash != result.store_snapshot_hash
    replay = replay_export(result.jsonl_path)
    assert replay.hash_match is True
    assert replay.store_hash_match is False
    assert replay.event_count == 1


# ================================================================ E09 JEV / 人工修正
def test_e09_jev_and_manual_projection(store: EventStore, tmp_path: Path) -> None:
    """JEV 候选/概率与人工修正投影正确，自由文本 reason 只留 sha256。"""
    seed_store(store)
    result = export_affect(
        cxo_agent_id=AGENT, session_id=SESSION, store=store,
        export_id="exp-e09", out_dir=tmp_path / "out",
    )

    jev = bodies(result.jsonl_path, "jev_candidate")
    assert len(jev) == 1
    assert jev[0]["question_id"] == "q-c01"
    assert jev[0]["candidates"] == [
        {"candidate": "curious", "probability": 0.25},
        {"candidate": "tired", "probability": 0.75},
    ]
    assert jev[0]["choice"] == "tired"
    assert jev[0]["model_version"] == {
        "model_revision": "strata-gguf-r3",
        "head_version": "pointer-head-v2",
        "prompt_version": "t6-prompt-v1",
        "calibration_version": "calib-v1",
    }

    manual = bodies(result.jsonl_path, "manual_correction")
    assert len(manual) == 1
    assert manual[0]["need_id"] == "curiosity"
    assert (manual[0]["before"], manual[0]["after"], manual[0]["delta"]) == (0.2, 0.35, 0.15)
    assert manual[0]["confirmed_by_human"] is True
    assert len(manual[0]["reason_sha256"]) == 64
    assert "用户手动拉升好奇心" not in result.jsonl_path.read_text(encoding="utf-8")

    model = bodies(result.jsonl_path, "model_version")[0]
    assert model["event_model_revisions"] == ["strata-gguf-r3"]
    assert model["event_head_versions"] == ["pointer-head-v2"]


# ================================================================ E10 policy_audit
def test_e10_policy_audit_contract_validation(store: EventStore, tmp_path: Path) -> None:
    """intent/a10/ack 三类按 ext 契约校验；未知 kind 或违约体即阻断。"""
    seed_store(store)
    audits = [
        {
            "kind": "intent",
            "body": {"intent_id": "intent-1", "intent_version": 1, "state_version": 3,
                     "cxo_agent_id": AGENT, "ttl_s": 30.0, "status": "active",
                     "direction_selection": {"mode": "none", "directions": []}},
        },
        {
            "kind": "a10",
            "body": {"a10_attestation_id": "a10-1", "candidate_execution_hash": "d" * 64,
                     "report_sha256": "e" * 64, "verdict": "pass", "a10_status": "passed",
                     "coverage": {"mode": "exact", "spec_count": 1, "probe_count": 6},
                     "model_tag": "strata-gguf-r3", "engine": "cx-steer"},
        },
        {
            "kind": "ack",
            "body": {"applied": True, "units": 2, "engine_request_id": "req-1",
                     "binding_id": "bind-1", "t5_ms": 3.5},
        },
    ]
    result = export_affect(
        cxo_agent_id=AGENT, session_id=SESSION, store=store,
        export_id="exp-e10", out_dir=tmp_path / "out",
        policy_audit=audits,
        model_version={"model_revision": "strata-gguf-r3", "execution_track": "online_choice"},
    )
    exported = bodies(result.jsonl_path, "policy_audit")
    assert [item["kind"] for item in exported] == ["intent", "a10", "ack"]
    assert exported[1]["record"]["a10_status"] == "passed"
    assert bodies(result.jsonl_path, "model_version")[0]["declared"]["execution_track"] == "online_choice"

    with pytest.raises(ExportError) as unknown:
        export_affect(
            cxo_agent_id=AGENT, session_id=SESSION, store=store,
            export_id="exp-e10b", out_dir=tmp_path / "bad-kind",
            policy_audit=[{"kind": "steer", "body": {}}],
        )
    assert unknown.value.code == "export_policy_audit_invalid"

    with pytest.raises(ExportError) as mismatch:
        export_affect(
            cxo_agent_id=AGENT, session_id=SESSION, store=store,
            export_id="exp-e10c", out_dir=tmp_path / "bad-a10",
            policy_audit=[{"kind": "a10", "body": {"verdict": "pass", "a10_status": "unavailable"}}],
        )
    assert mismatch.value.code == "export_policy_audit_invalid"


# ================================================================ E11 哈希一致
def test_e11_hash_match_and_repeatability(store: EventStore, tmp_path: Path) -> None:
    """回放哈希与导出时一致；同一库重复导出 3 次哈希逐位相同（可重复性）。"""
    seed_store(store)
    hashes = []
    for run in range(3):
        result = export_affect(
            cxo_agent_id=AGENT, session_id=SESSION, store=store,
            export_id=f"exp-e11-{run}", out_dir=tmp_path / f"run{run}",
        )
        assert result.snapshot_hash == result.store_snapshot_hash
        replay = replay_export(result.jsonl_path)
        assert replay.hash_match is True
        assert replay.store_hash_match is True
        assert replay.manifest_verified is True
        assert replay.state_complete is True
        hashes.append(result.snapshot_hash)

    assert len(set(hashes)) == 1
    replay = replay_export(tmp_path / "run0")
    assert replay.event_count == 5
    assert replay.applied_events >= 1
    assert replay.state_version >= 1
    assert replay.needs and all(0.0 <= value <= 1.0 for value in replay.needs.values())
    assert set(replay.intent) == {"created", "reason", "steer_force_null", "notices"}


# ================================================================ E12 零网络
def test_e12_replay_is_offline(store: EventStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """回放零网络：禁掉 socket 后仍可完成，并自证未用网络/模型。"""
    seed_store(store)
    result = export_affect(
        cxo_agent_id=AGENT, session_id=SESSION, store=store,
        export_id="exp-e12", out_dir=tmp_path / "out",
    )

    def _no_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("回放期间禁止建立网络连接")

    monkeypatch.setattr(socket, "socket", _no_network)
    monkeypatch.setattr(socket, "create_connection", _no_network)
    replay = replay_export(result.jsonl_path)
    assert replay.hash_match is True
    assert replay.network_used is False
    assert replay.models_used is False
    assert "requests" not in json.dumps(replay.to_dict())


# ================================================================ E13 删除感知
def test_e13_redacted_after_deletion(store: EventStore, tmp_path: Path) -> None:
    """删除后导出带 ``redacted``/``deletion_epoch`` 标注，哈希改变且状态不可完整重建。"""
    seed_store(store)
    before = export_affect(
        cxo_agent_id=AGENT, session_id=SESSION, store=store,
        export_id="exp-e13-before", out_dir=tmp_path / "before",
    )

    receipt = store.create_deletion(scope="session", cxo_agent_id=AGENT, session_id=SESSION)
    store.delete_by_scope(receipt.deletion_id, cx_s_delete_ok=True)

    after = export_affect(
        cxo_agent_id=AGENT, session_id=SESSION, store=store,
        export_id="exp-e13-after", out_dir=tmp_path / "after",
        authorization=make_authorization(),
    )
    events = bodies(after.jsonl_path, "event")
    assert all(item["deleted"] == 1 and item["redacted"] is True for item in events)
    assert all(item["deletion_epoch"] == receipt.deletion_epoch for item in events)
    assert all(item["payload"] is None for item in events)
    assert after.manifest["redacted_entries"] == [
        [item["seq"], receipt.deletion_epoch] for item in events
    ]
    assert after.snapshot_hash != before.snapshot_hash

    replay = replay_export(after.jsonl_path)
    assert replay.hash_match is True
    assert replay.state_complete is False
    assert {item["deletion_epoch"] for item in replay.redacted_events} == {receipt.deletion_epoch}
    assert len(replay.redacted_events) == len(events)
    assert any(note.startswith("redacted_events:") for note in replay.notes)


# ================================================================ E14 清单校验
def test_e14_manifest_verifies_and_detects_tampering(store: EventStore, tmp_path: Path) -> None:
    """清单可复核文件完整性；篡改任一字节后 ``manifest_verified`` 变 False。"""
    seed_store(store)
    result = export_affect(
        cxo_agent_id=AGENT, session_id=SESSION, store=store,
        export_id="exp-e14", out_dir=tmp_path / "out",
    )
    assert replay_export(result.jsonl_path).manifest_verified is True

    text = result.jsonl_path.read_text(encoding="utf-8")
    result.jsonl_path.write_text(text.replace('"lang":"zh"', '"lang":"en"', 1), encoding="utf-8")
    tampered = replay_export(result.jsonl_path)
    assert tampered.manifest_verified is False
    assert tampered.hash_match is True  # 哈希覆盖的字段未被改动，仍是同一份状态


# ================================================================ E15 版本闸门
def test_e15_replay_rejects_unknown_record_version(store: EventStore, tmp_path: Path) -> None:
    """未知记录版本的导出物不得回放（防止跨版本误读）。"""
    seed_store(store)
    result = export_affect(
        cxo_agent_id=AGENT, session_id=SESSION, store=store,
        export_id="exp-e15", out_dir=tmp_path / "out",
    )
    lines = result.jsonl_path.read_text(encoding="utf-8").splitlines()
    first = json.loads(lines[0])
    first["record_version"] = "motivation-export-v999.0.0"
    lines[0] = json.dumps(first, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    result.jsonl_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    with pytest.raises(ReplayError) as excinfo:
        load_export(result.jsonl_path)
    assert excinfo.value.code == "replay_record_version_unsupported"


# ================================================================ E16 只读
def test_e16_export_is_read_only(store: EventStore, tmp_path: Path) -> None:
    """导出只读：不推进 ``state_version``、不改库内 payload 与状态哈希。"""
    seed_store(store)
    version_before = store.state_version
    hash_before = store.snapshot_hash(AGENT, SESSION)
    payload_before = store.read_live_payload("ev-0")

    export_affect(
        cxo_agent_id=AGENT, session_id=SESSION, store=store,
        export_id="exp-e16", out_dir=tmp_path / "out",
    )

    assert store.state_version == version_before
    assert store.snapshot_hash(AGENT, SESSION) == hash_before
    assert store.read_live_payload("ev-0") == payload_before
    assert affect_replay is not None  # 回放模块只依赖纯函数 reducer
