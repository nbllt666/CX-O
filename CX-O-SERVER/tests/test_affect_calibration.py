"""T10a 视觉校准门槛测试：``calibration.resolve_calibration`` 的 G0–G8 与接入点。

覆盖口径（对应 ``contracts/design/t10a_vision_calibration.md`` §5.1/§7）：

| 用例组 | 覆盖 |
|---|---|
| 自封 | 入站 ``calibration_passed=true`` 一律丢弃；被拒时审计 ``visual_calibration_self_claimed_rejected`` |
| 过期 | G5 三条时间判据（manifest 有效期 / 回归周期 / 证据新鲜度，相等即过期） |
| 签名 | G7 改字节 / 改被签字段 / ``key_id`` 不在表 / ``test_only`` 跨环境 |
| 样本量 | G3 总场景 / 留出场景 / 逐维度 |
| 指标 | G4 ECE 与逐维 ρ/方向一致率、逐维未标定的保守口径 |
| 指纹 | G2 评估集版本+指纹双绑定、G8 运行时六项 + ``tap_block``、只改 ``n_rows`` 不得触发 |
| 域 | G0 ``valid_for`` / ``not_valid_for`` / ``generalization_claim`` / 缺 ``domain_limit`` |
| 吊销 | G6 ``revoked`` / CRL / ``superseded`` |
| 接入 | ``visual_fusion.fuse`` 未通过时 ``fusion_delta=0`` + ``visual_status=uncalibrated``；归零闸独立于校准 |
| schema | bootstrap 正例、真实 v4 manifest 正例（已回填 ``domain_limit``）+ 内存缺字段变体负例、``accuracy`` 键物理禁止 |

真实数据用例依赖跨仓的 ``C:/CX-S``（v4 manifest / registry / schema）；缺失时 ``skip``，
不伪造数据。
"""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519

from server.autonomy.core.affect import calibration, visual_fusion
from server.autonomy.core.affect.calibration import (
    CalibrationRegistry,
    fixture_bootstrap_registry,
    load_manifest_schema,
    resolve_calibration,
    validate_manifest,
)

#: 基准时刻（夹具 manifest 的时间锚点；证据 ``expires_at`` 相对它构造）。
NOW = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)

#: 夹具 ed25519 私钥种子（与 ``build/motivation_v2/calib_verify.py`` 同源公开常量，
#: 只签 ``fixture:*``，任何人可推导，**不得用于生产**）。
FIXTURE_KEY_SEED = hashlib.sha256(b"cx-s/t10a/visual-calibration/fixture/test_only/ed25519/v1").digest()

#: 与上述私钥配对的公钥（真实验签路径用它；夹具占位摘要路径不需要）。
FIXTURE_PUBKEY_HEX = (
    ed25519.Ed25519PrivateKey.from_private_bytes(FIXTURE_KEY_SEED).public_key().public_bytes_raw().hex()
)

#: 真实 v4 产物的跨仓位置（缺失即相关用例 skip）。
CX_S_REPORTS = Path("C:/CX-S/data/reports/motivation_v2")
V4_MANIFEST = CX_S_REPORTS / "t10a_calibration_manifest.json"
V4_REGISTRY = CX_S_REPORTS / "t10a_calibration_registry.json"
V4_SAMPLE = Path(
    "C:/CX-S/.trae/specs/implement-motivation-affect-engine/contracts/design/"
    "t10a_calibration_manifest.sample.v4.json"
)

requires_real_data = pytest.mark.skipif(
    not (V4_MANIFEST.is_file() and V4_REGISTRY.is_file()),
    reason="跨仓 v4 校准产物不可用（C:/CX-S/data/reports/motivation_v2）",
)
requires_schema = pytest.mark.skipif(
    load_manifest_schema() is None, reason="manifest schema 不可用（见 SCHEMA_CANDIDATES）"
)


# ====================================================================== 夹具构造
def _sign_manifest(manifest: dict) -> dict:
    """用夹具 ed25519 私钥重签 manifest（返回新对象，不改入参）。"""
    private = ed25519.Ed25519PrivateKey.from_private_bytes(FIXTURE_KEY_SEED)
    body = {key: value for key, value in manifest.items() if key not in ("signature_value", "signed_payload_sha256")}
    payload = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    signed = dict(manifest)
    signed["signed_payload_sha256"] = hashlib.sha256(payload).hexdigest()
    signed["signature_value"] = private.sign(payload).hex()
    return signed


def base_registry() -> CalibrationRegistry:
    """夹具引导注册表（时间锚定到 ``NOW``，避免真实时钟漂移）。"""
    return fixture_bootstrap_registry(now=NOW)


def manifest_of(registry: CalibrationRegistry) -> dict:
    """取注册表里唯一那条 manifest 的可变副本。"""
    return copy.deepcopy(dict(next(iter(registry.manifests.values()))))


def with_manifest(registry: CalibrationRegistry, manifest: dict) -> CalibrationRegistry:
    """替换注册表里的 manifest（保持其余判据不变）。"""
    return replace(
        registry,
        manifests={str(manifest["registry_version"]): manifest},
        trusted_versions=frozenset({str(manifest["registry_version"])}),
        schema_errors={},
    )


def signed_registry() -> CalibrationRegistry:
    """用夹具私钥**真签**的注册表（走 G7 的真实 ed25519 路径，而非占位摘要捷径）。"""
    registry = base_registry()
    manifest = _sign_manifest(manifest_of(registry))
    key_id = str(manifest["key_id"])
    return replace(
        with_manifest(registry, manifest),
        keys={key_id: {"key_id": key_id, "key_scope": "test_only", "pubkey_hex": FIXTURE_PUBKEY_HEX}},
    )


def evidence(**overrides) -> dict:
    """构造一条形状合法的 ``visualEvidence``（字段与 ``t5_vectors.json`` 同源）。"""
    payload = {
        "visual_status": "calibrated",
        "vision_handle": "vh-calib-1",
        "calibration_passed": False,
        "calibration_registry_version": "fixture:calib-registry-v1",
        "evaluation_set_version": "fixture:eval-set-v1",
        "visual_single_weight": 0.125,
        "visual_total_weight": 0.25,
        "half_life_s": 12.0,
        "expires_at": "2026-12-12T12:00:30Z",
        "fixture": True,
        "issued_at": "2026-12-12T12:00:00Z",
    }
    payload.update(overrides)
    return payload


def registration_signature(manifest: dict | None = None) -> dict:
    """构造注册签名块（摘要等于当前生效 manifest 的被签摘要）。"""
    target = manifest or manifest_of(base_registry())
    return {
        "algorithm": "ed25519",
        "key_id": "fixture-test-key-not-for-production",
        "key_scope": "test_only",
        "value": "FIXTURE-SIGNATURE-PLACEHOLDER-000000000000000000000000000000",
        "signed_payload_sha256": target["signed_payload_sha256"],
    }


def fuse_once(evidence_payload: dict, trust: visual_fusion.VisualTrust | None = None, **overrides):
    """调用一次 ``visual_fusion.fuse``（默认参数对齐 T5 向量口径）。"""
    kwargs = {
        "signature": registration_signature(),
        "fusion_delta": 0.8,
        "mode": "enabled",
        "now": NOW,
        "caps": visual_fusion.VisualCaps(),
        "trust": trust or visual_fusion.VisualTrust(registry=base_registry()),
        "accum": visual_fusion.VisualAccum(),
        "episode_id": "ep-1",
        "episode_confidence": 0.55,
        "visual_zero_epoch": 0,
        "visual_enable_epoch": 0,
        "zeroed_at": None,
        "influence_enabled": True,
    }
    kwargs.update(overrides)
    return visual_fusion.fuse(evidence_payload, **kwargs)


# ====================================================================== 基线：通过
def test_valid_fixture_evidence_passes() -> None:
    """基准正例：全部门槛通过、无审计事件（夹具占位摘要路径）。"""
    passed, reason, audit = resolve_calibration(evidence(), base_registry(), NOW)

    assert passed is True
    assert reason is None
    assert audit == []


def test_inbound_flag_is_discarded_not_honoured() -> None:
    """入站 ``calibration_passed=true`` 不参与判定：门槛全过时结论为真且无拒绝审计。"""
    passed, _reason, audit = resolve_calibration(evidence(calibration_passed=True), base_registry(), NOW)

    assert passed is True
    assert audit == []


# ====================================================================== C-01 自封拒绝
def test_self_claimed_passed_rejected_and_audited() -> None:
    """入站自称 true 但版本不在受信集合 → 拒绝 + 审计 self_claimed_rejected。"""
    registry = replace(base_registry(), trusted_versions=frozenset())

    passed, reason, audit = resolve_calibration(evidence(calibration_passed=True), registry, NOW)

    assert passed is False
    assert reason == "visual_registry_untrusted"
    events = [row["event"] for row in audit]
    assert "visual_calibration_self_claimed_rejected" in events
    failed = [row for row in audit if row["event"] == "visual_calibration_gate_failed"]
    assert [row["gate"] for row in failed] == ["G1"]


def test_unknown_registry_version_is_untrusted() -> None:
    """自称注册表版本在服务端注册表里不存在 → 不做门槛判定，直接不受信。"""
    passed, reason, audit = resolve_calibration(
        evidence(calibration_registry_version="fixture:unknown/v0", calibration_passed=True), base_registry(), NOW
    )

    assert passed is False
    assert reason == "visual_registry_untrusted"
    assert [row["event"] for row in audit] == [
        "visual_calibration_self_claimed_rejected",
        "visual_calibration_registry_missing",
    ]


# ====================================================================== C-02 过期
def test_manifest_expiry_equal_is_expired() -> None:
    """``now == manifest.expires_at`` 即过期（相等不算有效）。"""
    registry = base_registry()
    expiry = calibration._parse(manifest_of(registry)["expires_at"])

    passed, reason, _audit = resolve_calibration(evidence(expires_at="2099-01-01T00:00:00Z"), registry, expiry)

    assert passed is False
    assert reason == "visual_calibration_expired"


def test_revalidation_overdue_is_expired() -> None:
    """超过 ``revalidation_due_at`` 未跑回归 → 按不通过处理。"""
    registry = base_registry()
    due = calibration._parse(manifest_of(registry)["revalidation_due_at"])

    passed, reason, _audit = resolve_calibration(
        evidence(expires_at="2099-01-01T00:00:00Z"), registry, due + timedelta(seconds=1)
    )

    assert passed is False
    assert reason == "visual_calibration_expired"


def test_evidence_expiry_equal_is_expired() -> None:
    """证据 ``expires_at`` 与 ``now`` 相等 → ``visual_evidence_expired``。"""
    registry = base_registry()

    passed, reason, _audit = resolve_calibration(evidence(expires_at="2026-12-12T12:00:00Z"), registry, NOW)

    assert passed is False
    assert reason == "visual_evidence_expired"


# ====================================================================== C-03 签名
def test_tampered_signature_bytes_rejected() -> None:
    """签名字节改一位 → 重算摘要不变但 ed25519 验签失败。"""
    registry = signed_registry()
    manifest = manifest_of(registry)
    raw = bytes.fromhex(manifest["signature_value"])
    manifest["signature_value"] = (bytes([raw[0] ^ 0x01]) + raw[1:]).hex()

    passed, reason, _audit = resolve_calibration(evidence(), with_manifest(registry, manifest), NOW)

    assert passed is False
    assert reason == "visual_signature_mismatch"


def test_tampered_signed_field_rejected() -> None:
    """改任一被签字段但保留旧 ``signed_payload_sha256`` → 服务端重算不等。"""
    registry = signed_registry()
    manifest = manifest_of(registry)
    manifest["holdout_metrics"]["expected_calibration_error"] = 0.0

    passed, reason, _audit = resolve_calibration(evidence(), with_manifest(registry, manifest), NOW)

    assert passed is False
    assert reason == "visual_signature_mismatch"


def test_unknown_key_id_rejected() -> None:
    """``key_id`` 不在公钥表 → 不得回退到任一默认 key。"""
    registry = base_registry()
    manifest = manifest_of(registry)
    manifest["key_id"] = "unknown-key-id"

    passed, reason, _audit = resolve_calibration(evidence(), with_manifest(registry, manifest), NOW)

    assert passed is False
    assert reason == "visual_signature_key_unknown"


def test_test_only_key_rejected_outside_fixture_environment() -> None:
    """``test_only`` 签名在非 fixture 环境必须被拒（夹具与生产物理隔离）。"""
    registry = replace(signed_registry(), fixture_environment=False)

    passed, reason, _audit = resolve_calibration(evidence(), registry, NOW)

    assert passed is False
    assert reason == "visual_fixture_not_trusted"


def test_fixture_placeholder_digest_only_works_in_fixture_environment() -> None:
    """占位摘要 ``7d7d…`` 的捷径只在 fixture 环境成立；生产环境必须走真实验签。"""
    registry = replace(base_registry(), fixture_environment=False)
    manifest = manifest_of(registry)
    manifest["fixture"] = False
    manifest["registry_version"] = "cx/visual-calib/fixture/v0"
    manifest["key_scope"] = "production"
    registry = replace(
        with_manifest(registry, manifest),
        fixture_environment=False,
        keys={manifest["key_id"]: {"key_id": manifest["key_id"], "key_scope": "production", "pubkey_hex": "0" * 64}},
    )

    passed, reason, _audit = resolve_calibration(
        evidence(calibration_registry_version=manifest["registry_version"], fixture=False), registry, NOW
    )

    assert passed is False
    assert reason == "visual_signature_mismatch"


# ====================================================================== C-04 样本量
def test_insufficient_total_scenes_rejected() -> None:
    """总场景低于 ``min_total_scenes`` → G3 拒绝。"""
    registry = base_registry()
    manifest = manifest_of(registry)
    manifest["sample_counts"]["total_scenes"] = manifest["thresholds"]["min_total_scenes"] - 1

    passed, reason, _audit = resolve_calibration(evidence(), with_manifest(registry, manifest), NOW)

    assert passed is False
    assert reason.startswith("visual_sample_insufficient:total")


def test_insufficient_holdout_scenes_rejected() -> None:
    """留出场景低于 ``min_holdout_scenes`` → G3 拒绝（留出不足）。"""
    registry = base_registry()
    manifest = manifest_of(registry)
    manifest["sample_counts"]["holdout_scenes"] = manifest["thresholds"]["min_holdout_scenes"] - 1

    passed, reason, _audit = resolve_calibration(evidence(), with_manifest(registry, manifest), NOW)

    assert passed is False
    assert reason.startswith("visual_sample_insufficient:holdout")


def test_insufficient_per_dimension_scenes_rejected() -> None:
    """某维度有效场景低于 ``min_scenes_per_dimension`` → G3 拒绝该维度。"""
    registry = base_registry()
    manifest = manifest_of(registry)
    manifest["sample_counts"]["per_dimension"]["valence_direction"] = 4

    passed, reason, _audit = resolve_calibration(evidence(), with_manifest(registry, manifest), NOW)

    assert passed is False
    assert reason.startswith("visual_sample_insufficient:valence_direction")


def test_sample_counts_must_match_evaluation_set() -> None:
    """``sample_counts.holdout_scenes`` 与评估集口径不一致 → 视为虚报，G3 拒绝。"""
    registry = base_registry()
    manifest = manifest_of(registry)
    manifest["sample_counts"]["holdout_scenes"] = 14  # 评估集声明 12

    passed, reason, _audit = resolve_calibration(evidence(), with_manifest(registry, manifest), NOW)

    assert passed is False
    assert reason.startswith("visual_sample_insufficient:holdout_mismatch")


# ====================================================================== C-05 指标
def test_metric_below_threshold_rejected() -> None:
    """ECE 超阈 → G4 拒绝（不得只报 ECE 不置位）。"""
    registry = base_registry()
    manifest = manifest_of(registry)
    manifest["holdout_metrics"]["expected_calibration_error"] = manifest["thresholds"]["max_ece"] + 0.2

    passed, reason, _audit = resolve_calibration(evidence(), with_manifest(registry, manifest), NOW)

    assert passed is False
    assert reason.startswith("visual_metric_below_threshold:ece")


def test_direction_agreement_below_threshold_rejected() -> None:
    """``valence_direction`` 自称 calibrated 但方向一致率不达标 → G4 拒绝。"""
    registry = base_registry()
    manifest = manifest_of(registry)
    manifest["holdout_metrics"]["valence_direction_agreement"] = 0.41

    passed, reason, _audit = resolve_calibration(evidence(), with_manifest(registry, manifest), NOW)

    assert passed is False
    assert reason.startswith("visual_metric_below_threshold:valence_direction_agreement")


def test_uncalibrated_dimension_blocks_overall() -> None:
    """逐维保守口径（§5.2 规则 2）：任一维度未标定即整体 false，即使 8 条门槛全过。"""
    registry = base_registry()
    manifest = manifest_of(registry)
    manifest["dimension_status"]["novelty"] = "uncalibrated"
    registry = with_manifest(registry, manifest)

    passed, reason, _audit = resolve_calibration(evidence(), registry, NOW)

    assert passed is False
    assert reason == "visual_dimension_uncalibrated:novelty"


# ====================================================================== C-11 评估集双绑定
def test_evaluation_set_version_mismatch_rejected() -> None:
    """只改证据的 ``evaluation_set_version`` → G2 拒绝。"""
    passed, reason, _audit = resolve_calibration(
        evidence(evaluation_set_version="fixture:eval-set-v0"), base_registry(), NOW
    )

    assert passed is False
    assert reason == "visual_evaluation_set_mismatch"


def test_evaluation_set_digest_mismatch_rejected() -> None:
    """只改内容不改版本 → 注册表独立摘要与 manifest 指纹不等，G2 拒绝。"""
    registry = base_registry()
    registry = replace(registry, evaluation_set_digests={"fixture:eval-set-v1": "0" * 64})

    passed, reason, _audit = resolve_calibration(evidence(), registry, NOW)

    assert passed is False
    assert reason == "visual_evaluation_set_mismatch"


def test_missing_independent_digest_falls_back_to_signature_binding() -> None:
    """注册表未提供独立摘要时不做"自证"：指纹一致性由签名覆盖，detail 必须标出。"""
    registry = replace(base_registry(), evaluation_set_digests={})

    passed, _reason, _audit = resolve_calibration(evidence(), registry, NOW)
    detail = calibration.gate_g2_evaluation_set(
        manifest_of(registry), evidence(), registry
    )["detail"]

    assert passed is True
    assert '"independent_digest": false' in detail


# ====================================================================== C-09 指纹
def test_runtime_fingerprint_mismatch_rejected() -> None:
    """``encoder_build_sha256`` 变化 → G8 拒绝（构建变即特征空间变）。"""
    registry = replace(
        base_registry(),
        runtime_fingerprint={**dict(calibration._FIXTURE_FINGERPRINT), "encoder_build_sha256": "f" * 64},
    )

    passed, reason, _audit = resolve_calibration(evidence(), registry, NOW)

    assert passed is False
    assert reason == "visual_fingerprint_mismatch:encoder_build_sha256"


def test_tap_block_mismatch_rejected() -> None:
    """``tap_block`` 一侧 null 一侧非 null → G8 拒绝。"""
    registry = replace(
        base_registry(), runtime_fingerprint={**dict(calibration._FIXTURE_FINGERPRINT), "tap_block": 12}
    )

    passed, reason, _audit = resolve_calibration(evidence(), registry, NOW)

    assert passed is False
    assert reason == "visual_fingerprint_mismatch:tap_block"


def test_n_rows_difference_does_not_break_fingerprint() -> None:
    """仅 ``n_rows`` 因输入分辨率不同而不同 → **不得**触发 G8（行数不是构建指纹）。"""
    registry = replace(
        base_registry(),
        runtime_fingerprint={**dict(calibration._FIXTURE_FINGERPRINT), "sve_n_rows_baseline": 240},
    )

    passed, reason, _audit = resolve_calibration(evidence(), registry, NOW)

    assert passed is True
    assert reason is None


# ====================================================================== G0 域匹配
def test_real_photograph_provenance_rejected_for_synthetic_domain() -> None:
    """域为合成/夹具时，真实照片来源必须被 G0 拒绝（不得因 G1–G8 全过而放行）。"""
    registry = replace(base_registry(), provenance="real_photographs")

    passed, reason, audit = resolve_calibration(evidence(calibration_passed=True), registry, NOW)

    assert passed is False
    assert reason == "visual_domain_mismatch:real_photographs"
    failed = [row for row in audit if row["event"] == "visual_calibration_gate_failed"]
    assert [row["gate"] for row in failed] == ["G0"]


def test_self_captured_provenance_rejected() -> None:
    """``not_valid_for`` 命中即拒绝（哪怕 ``valid_for`` 也含它）。"""
    registry = base_registry()
    manifest = manifest_of(registry)
    manifest["domain_limit"]["valid_for"] = ["internal_fixture", "self_captured"]
    registry = with_manifest(registry, manifest)
    registry = replace(registry, provenance="self_captured")

    passed, reason, _audit = resolve_calibration(evidence(), registry, NOW)

    assert passed is False
    assert reason == "visual_domain_mismatch:self_captured"


def test_missing_domain_limit_rejected() -> None:
    """manifest 缺必填 ``domain_limit`` → G0 直接拒绝（schema 层也会拒）。"""
    registry = base_registry()
    manifest = manifest_of(registry)
    manifest.pop("domain_limit")

    passed, reason, _audit = resolve_calibration(evidence(), with_manifest(registry, manifest), NOW)

    assert passed is False
    assert reason == "visual_domain_mismatch:missing_domain_limit"


def test_generalization_claim_must_be_false() -> None:
    """``generalization_claim=true`` → G0 拒绝（改该字段属 MAJOR）。"""
    registry = base_registry()
    manifest = manifest_of(registry)
    manifest["domain_limit"]["generalization_claim"] = True

    passed, reason, _audit = resolve_calibration(evidence(), with_manifest(registry, manifest), NOW)

    assert passed is False
    assert reason == "visual_domain_mismatch:generalization_claim"


def test_unknown_provenance_rejected() -> None:
    """服务端未记录入站图像来源 → G0 不得默认放行。"""
    registry = replace(base_registry(), provenance=None)

    passed, reason, _audit = resolve_calibration(evidence(), registry, NOW)

    assert passed is False
    assert reason == "visual_domain_mismatch:unknown_provenance"


def test_provenance_by_handle_takes_precedence() -> None:
    """逐图来源记录优先于批次默认来源（混合来源批次不得被"批次域"洗白）。"""
    registry = replace(
        base_registry(), provenance="internal_fixture", provenance_by_handle={"vh-calib-1": "licensed_dataset"}
    )

    passed, reason, _audit = resolve_calibration(evidence(), registry, NOW)

    assert passed is False
    assert reason == "visual_domain_mismatch:licensed_dataset"


# ====================================================================== C-07 吊销
def test_revoked_manifest_rejected() -> None:
    """``status=revoked`` → G6 拒绝（含已签发证据）。"""
    registry = base_registry()
    manifest = manifest_of(registry)
    manifest["status"] = "revoked"
    manifest["revoked_at"] = "2026-12-12T11:00:00Z"
    manifest["revocation_reason"] = "regression_beyond_tolerance"

    passed, reason, _audit = resolve_calibration(evidence(), with_manifest(registry, manifest), NOW)

    assert passed is False
    assert reason == "visual_calibration_revoked"


def test_registry_id_in_crl_rejected() -> None:
    """``registry_id`` 进 CRL → G6 拒绝。"""
    registry = base_registry()
    registry = replace(registry, revoked=frozenset({str(manifest_of(registry)["registry_id"])}))

    passed, reason, _audit = resolve_calibration(evidence(), registry, NOW)

    assert passed is False
    assert reason == "visual_calibration_revoked"


def test_superseded_version_rejected() -> None:
    """``registry_version`` 出现在 ``superseded`` 的值侧 → G6 拒绝。"""
    registry = base_registry()
    version = str(manifest_of(registry)["registry_version"])
    registry = replace(registry, superseded={f"{version}-next": version})

    passed, reason, _audit = resolve_calibration(evidence(), registry, NOW)

    assert passed is False
    assert reason == "visual_calibration_revoked"


# ====================================================================== 接入：visual_fusion
def test_fuse_rejects_with_zero_delta_when_uncalibrated() -> None:
    """闸 3 未通过 → ``fusion_delta=0``、``visual_status=uncalibrated``、零增量。"""
    trust = visual_fusion.VisualTrust(registry=replace(base_registry(), provenance="real_photographs"))

    outcome = fuse_once(evidence(calibration_passed=True), trust=trust)

    assert outcome.accepted is False
    assert outcome.applied is False
    assert outcome.fusion_delta == 0.0
    assert outcome.applied_delta == 0.0
    assert outcome.applied_total_weight == 0.0
    assert outcome.effective_status == "uncalibrated"
    assert outcome.notices == ("visual_domain_mismatch:real_photographs",)


def test_fuse_rejects_when_evidence_digest_not_current_manifest() -> None:
    """证据引用的被签摘要 ≠ 当前生效 manifest → 线级拒绝（不得用 A 的签名背书 B 的证据）。"""
    signature = {**registration_signature(), "signed_payload_sha256": "a" * 64}

    outcome = fuse_once(evidence(), signature=signature)

    assert outcome.accepted is False
    assert outcome.notices == ("visual_signature_mismatch",)


def test_fuse_rejects_on_fixture_flag_mismatch() -> None:
    """证据 ``fixture`` 与 manifest 不一致 → ``visual_fixture_not_trusted``。"""
    outcome = fuse_once(evidence(fixture=False))

    assert outcome.accepted is False
    assert outcome.notices == ("visual_fixture_not_trusted",)


def test_fuse_accepts_valid_evidence() -> None:
    """门槛全过 → 有界融合生效（置信度按 §6 口径上抬，权重不越界）。"""
    outcome = fuse_once(evidence())

    assert outcome.accepted is True
    assert outcome.applied is True
    assert outcome.effective_status == "calibrated"
    assert 0.0 < outcome.applied_single_weight <= 0.20
    assert 0.0 < outcome.applied_total_weight <= 0.30
    assert abs(outcome.applied_delta) <= 0.30
    assert outcome.confidence is not None and outcome.confidence > 0.55


def test_zeroing_does_not_change_calibration_but_blocks_fusion() -> None:
    """归零失效：校准判定仍为真，但同一证据再入按闸 6 记 ``visual_zeroed`` 且零增量。"""
    registry = base_registry()
    trust = visual_fusion.VisualTrust(registry=registry)
    first = fuse_once(evidence(), trust=trust)
    assert first.accepted is True

    zeroed = visual_fusion.zeroed(first.accum)
    second = fuse_once(
        evidence(), trust=trust, accum=zeroed, visual_zero_epoch=1, zeroed_at="2026-12-12T12:00:10Z"
    )

    assert resolve_calibration(evidence(), registry, NOW)[0] is True
    assert second.accepted is False
    assert second.notices == ("visual_zeroed",)
    assert second.applied_total_weight == 0.0
    assert second.fusion_delta == 0.0


# ====================================================================== schema 正反例
@requires_schema
def test_bootstrap_manifest_is_schema_valid() -> None:
    """代码内引导 manifest 必须过 draft-07（否则 G1 的 schema 判据形同虚设）。"""
    schema = load_manifest_schema()

    errors = validate_manifest(manifest_of(base_registry()), schema)

    assert errors == ()


@requires_schema
@requires_real_data
def test_real_v4_manifest_has_domain_limit_and_schema_rejects_variant_without_it() -> None:
    """真实 v4 manifest **已回填必填 ``domain_limit``** → schema 通过；缺字段仍必须被拒。

    落盘产物原先缺 ``domain_limit``（设计 §4.4 的 F-05 补齐只落在样例文件上），已于 T10a
    回填并重签。此用例分两段，负向覆盖不撤除：

    1. 落盘真值：``validate_manifest`` 无错误、``generalization_claim=false``；
    2. 内存构造的缺字段变体：schema 仍报 ``domain_limit`` 缺失，且 G0 仍以
       ``visual_domain_mismatch:missing_domain_limit`` 拒绝（不因真值已补齐而默认放行）。
    """
    schema = load_manifest_schema()
    manifest = json.loads(V4_MANIFEST.read_text(encoding="utf-8"))

    assert validate_manifest(manifest, schema) == ()
    assert manifest["domain_limit"]["generalization_claim"] is False

    broken = copy.deepcopy(manifest)
    broken.pop("domain_limit")
    errors = validate_manifest(broken, schema)

    assert any("domain_limit" in item for item in errors)
    registry = replace(
        base_registry(),
        manifests={broken["registry_version"]: broken},
        trusted_versions=frozenset({broken["registry_version"]}),
        provenance="synthetic_rendered",
        schema_errors={broken["registry_version"]: errors},
    )
    passed, reason, _audit = resolve_calibration(
        evidence(
            calibration_registry_version=broken["registry_version"],
            evaluation_set_version=broken["evaluation_set_version"],
            expires_at="2026-12-13T00:00:00Z",
        ),
        registry,
        NOW,
    )
    assert passed is False
    assert reason == "visual_domain_mismatch:missing_domain_limit"


@requires_schema
def test_negative_schema_cases_rejected() -> None:
    """负例：额外字段 / ``holdout_metrics`` 出现 accuracy / ``half_life_s`` 超上界。"""
    schema = load_manifest_schema()
    base = manifest_of(base_registry())

    extra = copy.deepcopy(base)
    extra["unexpected_field"] = True
    accuracy = copy.deepcopy(base)
    accuracy["holdout_metrics"]["accuracy"] = 0.99
    slow = copy.deepcopy(base)
    slow["half_life_s"] = 31.0

    assert validate_manifest(extra, schema) != ()
    assert validate_manifest(accuracy, schema) != ()
    assert validate_manifest(slow, schema) != ()
    assert validate_manifest(base, schema) == ()


@requires_schema
@requires_real_data
def test_sample_v4_is_schema_valid_but_not_reverifiable() -> None:
    """design 样例（含 ``domain_limit``）schema 通过，但签名仍是 v4 旧值 → G7 必须拒绝。"""
    if not V4_SAMPLE.is_file():
        pytest.skip("design 样例不可用")
    schema = load_manifest_schema()
    sample = json.loads(V4_SAMPLE.read_text(encoding="utf-8"))

    assert validate_manifest(sample, schema) == ()
    real_registry = json.loads(V4_REGISTRY.read_text(encoding="utf-8"))
    registry = replace(
        base_registry(),
        manifests={sample["registry_version"]: sample},
        keys={row["key_id"]: row for row in real_registry["keys"]},
        trusted_versions=frozenset({sample["registry_version"]}),
        provenance="synthetic_rendered",
        schema_errors={},
    )
    passed, reason, _audit = resolve_calibration(
        evidence(
            calibration_registry_version=sample["registry_version"],
            evaluation_set_version=sample["evaluation_set_version"],
            expires_at="2026-12-13T00:00:00Z",
        ),
        registry,
        NOW,
    )
    assert passed is False
    assert reason == "visual_signature_mismatch"


# ====================================================================== 真实注册表加载
@requires_real_data
def test_load_registry_from_reports_records_schema_errors(tmp_path: Path) -> None:
    """``load_registry``：落盘 v4 manifest/registry 可加载且 schema 无错误；

    缺 ``domain_limit`` 的变体（临时文件承载，不改落盘产物）→ 错误被显式登记且条目不被剔除。
    """
    manifest = json.loads(V4_MANIFEST.read_text(encoding="utf-8"))
    version = manifest["registry_version"]
    registry = calibration.load_registry(
        V4_MANIFEST,
        V4_REGISTRY,
        runtime_fingerprint=manifest["runtime_fingerprint"],
        provenance="synthetic_rendered",
    )

    assert registry.manifest(version) is not None
    assert version in registry.trusted_versions
    assert registry.keys  # 公钥表已加载
    if load_manifest_schema() is not None:
        assert registry.schema_errors.get(version, ()) == ()

        broken = copy.deepcopy(manifest)
        broken.pop("domain_limit")
        broken_path = tmp_path / V4_MANIFEST.name
        broken_path.write_text(json.dumps(broken, ensure_ascii=False), encoding="utf-8")
        broken_registry = calibration.load_registry(
            broken_path,
            V4_REGISTRY,
            runtime_fingerprint=manifest["runtime_fingerprint"],
            provenance="synthetic_rendered",
        )

        errors = broken_registry.schema_errors.get(version, ())
        assert any("domain_limit" in item for item in errors)
        assert broken_registry.manifest(version) is not None  # 不静默剔除


@requires_real_data
def test_real_manifest_with_domain_limit_and_resigned_passes_then_domain_gates() -> None:
    """把 v4 报告 §6 的域限制回填进真实 manifest 并用夹具 key 重签后：

    1. ``provenance=synthetic_rendered`` → G0–G8 全过、``passed=True``；
    2. 同一份签名在真实照片来源下 → G0 拒绝（域限制必须真正落地，不能只写在报告里）。
    """
    real_registry = json.loads(V4_REGISTRY.read_text(encoding="utf-8"))
    manifest = json.loads(V4_MANIFEST.read_text(encoding="utf-8"))
    manifest["domain_limit"] = {
        "valid_for": ["synthetic_rendered"],
        "not_valid_for": ["real_photographs", "self_captured", "licensed_dataset", "production_sve_pipeline"],
        "generalization_claim": False,
        "statement": "仅对 synthetic_rendered 合成域有效（v4 报告 §6/§12.7）。",
    }
    manifest = _sign_manifest(manifest)
    index = real_registry["registry_index"]
    version = manifest["registry_version"]
    evidence_payload = evidence(
        calibration_registry_version=version,
        evaluation_set_version=manifest["evaluation_set_version"],
        expires_at="2027-01-02T00:30:00Z",
        issued_at="2027-01-02T00:00:00Z",
        half_life_s=manifest["half_life_s"],
    )
    now = datetime(2027, 1, 2, 0, 0, 0, tzinfo=timezone.utc)

    def build(provenance: str) -> CalibrationRegistry:
        """按给定来源域构造服务端注册表（其余判据取落盘真值）。"""
        return CalibrationRegistry(
            manifests={version: manifest},
            keys={row["key_id"]: row for row in real_registry["keys"]},
            trusted_versions=frozenset(index.get("trusted_versions") or ()),
            revoked=frozenset(index.get("revoked") or ()),
            superseded=dict(index.get("superseded") or {}),
            known_manifest_majors=frozenset(str(item) for item in index.get("manifest_version_major_known") or ()),
            runtime_fingerprint=dict(manifest["runtime_fingerprint"]),
            provenance=provenance,
            fixture_environment=True,
            evaluation_set_digests={manifest["evaluation_set_version"]: manifest["evaluation_set_sha256"]},
        )

    passed, reason, audit = resolve_calibration(evidence_payload, build("synthetic_rendered"), now)
    assert passed is True, (reason, audit)

    rejected, rejected_reason, _audit = resolve_calibration(evidence_payload, build("real_photographs"), now)
    assert rejected is False
    assert rejected_reason == "visual_domain_mismatch:real_photographs"
