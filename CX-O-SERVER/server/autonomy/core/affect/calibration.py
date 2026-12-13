"""T10a 视觉校准：``calibration_passed`` 的**服务端唯一置位点**（G0–G8）。

依据 ``contracts/design/t10a_vision_calibration.md`` §4/§5 与
``contracts/design/t10a_calibration_manifest.schema.json``（draft-07）。

三条硬边界（任一被绕过即等于没做校准）：

1. **入站自封一律丢弃**：``visualEvidence.calibration_passed`` 只是请求方的自称，
   本模块从不采信它。只有 ``resolve_calibration()`` 返回 True 才允许置位；若入站自称
   True 而门槛失败，记审计事件 ``visual_calibration_self_claimed_rejected``
   （自封 = 伪造，不是"降级"，不得静默改判成"中性视觉"）。
2. **判据来自服务端，不来自证据**：注册表受信集合、公钥表、吊销/取代清单、
   运行时指纹、图像来源域（``provenance``）全部由部署注入（``CalibrationRegistry``）。
   请求方无法通过证据字段影响任何一条门槛——否则 G0 会像 ``calibration_passed``
   一样可被自封。
3. **fail-closed**：任一门槛失败即 ``False``，由调用方（``visual_fusion``）给出
   ``fusion_delta=0`` 与 ``visual_status=uncalibrated``。

门槛清单（§5.1，顺序固定）：

| 门 | 判据 | 失败 reason |
|---|---|---|
| G0 | 入站图像来源 ∈ ``domain_limit.valid_for``、不命中 ``not_valid_for``、``generalization_claim=false`` | ``visual_domain_mismatch:{source}`` |
| G1 | 版本 ∈ 受信集合 + ``status=active`` + MAJOR 已知 + manifest 过 schema | ``visual_registry_untrusted`` |
| G2 | 证据 ``evaluation_set_version`` 逐字节相等 + 评估集指纹与注册表独立记录一致 | ``visual_evaluation_set_mismatch`` |
| G3 | 总场景 / 留出场景 / 逐维度样本量达标 | ``visual_sample_insufficient:{dim}`` |
| G4 | 各 ``calibrated`` 维度的 ρ 与方向一致率、整体 ECE 达标 | ``visual_metric_below_threshold:{metric}`` |
| G5 | ``now < expires_at``、``now ≤ revalidation_due_at``、``now < 证据 expires_at`` | ``visual_calibration_expired`` / ``visual_evidence_expired`` |
| G6 | 未吊销、不在 CRL、未被取代 | ``visual_calibration_revoked`` |
| G7 | ed25519 验签 + 重算 ``signed_payload_sha256`` + ``key_id`` 在表 + ``key_scope`` 与环境匹配 | ``visual_signature_*`` / ``visual_fixture_not_trusted`` |
| G8 | 六项运行时指纹逐项相等 + ``tap_block`` 两侧同 null 或同值 | ``visual_fingerprint_mismatch:{field}`` |

G0 是**前置门槛**：不过 G0 不再进入 G1–G8（域不匹配时其余门槛全部无意义）。
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

from .episode import parse_ts

#: fixture 注册表的签名载荷占位摘要（逐字取自
#: ``contracts/mock/scenarios/vision.calibrated.json`` 与 ``t5_vectors.json`` 的合格样例）。
#: 仅对 ``fixture=true`` 且运行在 fixture 环境的 manifest 生效；生产 manifest 永远走真实验签。
FIXTURE_SIGNED_PAYLOAD_SHA256 = (
    "7d7d7d7d7d7d7d7d7d7d7d7d7d7d7d7d7d7d7d7d7d7d7d7d7d7d7d7d7d7d7d7d"
)

#: G8 参与逐项比对的运行时指纹字段（``tap_block`` 单独判"两侧同 null 或同值"）。
RUNTIME_FINGERPRINT_FIELDS: tuple[str, ...] = (
    "model_sha256",
    "mmproj_sha256",
    "encoder_build_sha256",
    "preprocessing_path",
    "sve_n_embd",
    "dtype",
)

#: 本模块名（``affect/calibration.py``）→ 仓库根（``CX-O-SERVER``）。
_SERVER_ROOT = Path(__file__).resolve().parents[3].parent

#: manifest schema 的发现顺序：环境变量 → 仓内部署目录 → 跨仓设计期路径。
#: 部署时应通过 ``CXO_AFFECT_CALIBRATION_SCHEMA`` 显式注入，跨仓路径只是开发期兜底。
SCHEMA_CANDIDATES: tuple[Path, ...] = (
    Path(os.environ.get("CXO_AFFECT_CALIBRATION_SCHEMA", "")),
    _SERVER_ROOT / "data" / "affect" / "calibration" / "t10a_calibration_manifest.schema.json",
    Path(
        "C:/CX-S/.trae/specs/implement-motivation-affect-engine/contracts/design/"
        "t10a_calibration_manifest.schema.json"
    ),
)

#: 校准数据目录的发现顺序（manifest/registry 落盘处）。
DATA_DIR_CANDIDATES: tuple[Path, ...] = (
    Path(os.environ.get("CXO_AFFECT_CALIBRATION_DIR", "")),
    _SERVER_ROOT / "data" / "affect" / "calibration",
    Path("C:/CX-S/data/reports/motivation_v2"),
)

#: fixture 夹具的运行时指纹占位值（六项 + ``tap_block``；不代表任何真机事实）。
_FIXTURE_FINGERPRINT: Mapping[str, Any] = {
    "model_sha256": "0" * 64,
    "mmproj_sha256": "0" * 64,
    "encoder_build_sha256": "0" * 64,
    "preprocessing_path": "cpp_smart_resize",
    "sve_n_embd": 2048,
    "sve_n_rows_baseline": 260,
    "dtype": "float32",
    "tap_block": None,
    "device": "cpu",
}


# ====================================================================== 注册表
@dataclass(frozen=True)
class CalibrationRegistry:
    """服务端视觉校准注册表：``calibration_passed`` 的唯一真相源。

    全部字段都由部署/夹具注入（不来自请求方）。``schema_errors`` 只记录**实际校验过**
    的 manifest：键为 ``registry_version``，值为错误描述元组；未出现在键里的 manifest
    表示本轮未做 schema 校验（例如代码内构造的夹具记录），不算"校验通过"，也不算"失败"。
    """

    manifests: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    keys: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    trusted_versions: frozenset[str] = frozenset()
    revoked: frozenset[str] = frozenset()
    superseded: Mapping[str, str] = field(default_factory=dict)
    known_manifest_majors: frozenset[str] = frozenset({"1"})
    runtime_fingerprint: Mapping[str, Any] = field(default_factory=dict)
    provenance: str | None = None
    provenance_by_handle: Mapping[str, str] = field(default_factory=dict)
    fixture_environment: bool = True
    fixture_signed_payload_sha256: str | None = FIXTURE_SIGNED_PAYLOAD_SHA256
    evaluation_set_digests: Mapping[str, str] = field(default_factory=dict)
    schema_errors: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    # ---------------------------------------------------------------- 查询
    def manifest(self, registry_version: Any) -> Mapping[str, Any] | None:
        """按 ``registry_version`` 取 manifest（未知/非字符串一律 None）。"""
        if not isinstance(registry_version, str) or not registry_version:
            return None
        found = self.manifests.get(registry_version)
        return found if isinstance(found, Mapping) else None


def _fixture_manifest(issued_at: datetime, expires_at: datetime, due_at: datetime) -> dict[str, Any]:
    """构造夹具 manifest（占位值，**不代表任何真实标定**，只用于夹具链路自洽）。"""
    digest = FIXTURE_SIGNED_PAYLOAD_SHA256
    return {
        "manifest_version": "1.0",
        "registry_id": "fixture-t5-visual-calibration",
        "registry_version": "fixture:calib-registry-v1",
        "supersedes": None,
        "fixture": True,
        "issuer_id": "fixture-bootstrap",
        "issuer_role": "project_owner",
        "key_id": "fixture-test-key-not-for-production",
        "key_scope": "test_only",
        "signature_algorithm": "ed25519",
        "signature_value": "f" * 128,
        "signed_payload_sha256": digest,
        "issued_at": _iso(issued_at),
        "expires_at": _iso(expires_at),
        "revalidation_due_at": _iso(due_at),
        "half_life_s": 12.0,
        "status": "active",
        "revoked_at": None,
        "revocation_reason": None,
        "evaluation_set_version": "fixture:eval-set-v1",
        "evaluation_set_sha256": "7e" * 32,
        "evaluation_set": {
            "scene_count": 36,
            "holdout_scene_count": 12,
            "split_mode": "group_by_scene",
            "split_seed": 20261212,
            "labeling_mode": "rule",
            "provenance_mix": ["internal_fixture"],
            "repeats_per_scene": 3,
            "license_ids": [],
            "consent_ref": None,
            "human_agreement_kappa": None,
        },
        "sample_counts": {
            "total_scenes": 36,
            "annotated_scenes": 36,
            "holdout_scenes": 12,
            "per_dimension": {"arousal": 36, "novelty": 36, "valence_direction": 36},
            "exclude_reasons": {},
        },
        "thresholds": {
            "min_total_scenes": 30,
            "min_holdout_scenes": 10,
            "min_scenes_per_dimension": 5,
            "min_spearman_rho": 0.3,
            "max_ece": 0.1,
            "min_direction_agreement": 0.6,
            "regression_tolerance": 0.05,
        },
        "holdout_metrics": {
            "scenes_evaluated": 12,
            "arousal_spearman_rho": 0.9,
            "novelty_spearman_rho": 0.9,
            "valence_direction_agreement": 1.0,
            "expected_calibration_error": 0.02,
        },
        "feature_bindings": [
            {
                "feature_id": "change_cos",
                "source": "sve_mean_pool",
                "tap_block": None,
                "statistic": "cosine_distance",
                "target_dimension": "arousal",
                "role": "delta",
                "enabled": True,
            }
        ],
        "fusion_bounds": {"visual_single_weight": 0.2, "visual_total_weight": 0.3},
        "runtime_fingerprint": dict(_FIXTURE_FINGERPRINT),
        "dimension_status": {
            "arousal": "calibrated",
            "novelty": "calibrated",
            "valence_direction": "calibrated",
        },
        "domain_limit": {
            "valid_for": ["internal_fixture"],
            "not_valid_for": ["real_photographs", "self_captured", "licensed_dataset"],
            "generalization_claim": False,
            "statement": "夹具占位域限制：只覆盖仓内 fixture 素材，不得外推。",
        },
        "claims": {
            "accuracy_claimed": False,
            "scope_note": "夹具占位记录，不代表任何真实标定，不得用于任何效果宣称。",
            "prohibited_claims": ["视觉情绪识别准确率", "真实场景覆盖"],
        },
    }


def fixture_bootstrap_registry(now: datetime | None = None) -> CalibrationRegistry:
    """夹具引导注册表：让 T5 的 ``vision.calibrated`` 夹具链路在无真机标定时仍可自洽。

    生效范围严格受限：``fixture_environment=true``、只含 ``fixture:`` 前缀的版本、
    只有 ``test_only`` 占位摘要。**生产环境必须用 ``load_registry()`` 注入真实注册表**，
    该函数返回的记录没有任何真实标定含义。
    """
    anchor = (now or datetime.now(timezone.utc)).replace(microsecond=0)
    manifest = _fixture_manifest(
        issued_at=anchor, expires_at=anchor + timedelta(days=365), due_at=anchor + timedelta(days=30)
    )
    return CalibrationRegistry(
        manifests={manifest["registry_version"]: manifest},
        keys={
            "fixture-test-key-not-for-production": {
                "key_id": "fixture-test-key-not-for-production",
                "key_scope": "test_only",
                "pubkey_hex": "0" * 64,
            }
        },
        trusted_versions=frozenset({manifest["registry_version"]}),
        runtime_fingerprint=dict(_FIXTURE_FINGERPRINT),
        provenance="internal_fixture",
        fixture_environment=True,
        evaluation_set_digests={manifest["evaluation_set_version"]: manifest["evaluation_set_sha256"]},
    )


def _iso(moment: datetime) -> str:
    """把 ``datetime`` 渲染为定宽 RFC3339 UTC 串。"""
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# ====================================================================== 加载
def load_manifest_schema(path: Path | str | None = None) -> dict[str, Any] | None:
    """加载 manifest schema（找不到返回 None，由调用方决定如何登记）。"""
    for candidate in ((Path(path),) if path else ()) + SCHEMA_CANDIDATES:
        if str(candidate) in ("", "."):
            continue
        if candidate.is_file():
            return json.loads(candidate.read_text(encoding="utf-8"))
    return None


def validate_manifest(manifest: Mapping[str, Any], schema: Mapping[str, Any] | None) -> tuple[str, ...]:
    """按 draft-07 校验单条 manifest，返回错误描述元组（空元组表示通过）。"""
    if schema is None:
        return ()
    from jsonschema import Draft7Validator, FormatChecker

    validator = Draft7Validator(schema, format_checker=FormatChecker())
    errors = sorted(validator.iter_errors(dict(manifest)), key=lambda item: list(item.path))
    return tuple(
        f"{'/'.join(str(part) for part in error.path) or '<root>'}: {error.message}" for error in errors
    )


def load_registry(
    manifest_path: Path | str,
    registry_path: Path | str,
    *,
    runtime_fingerprint: Mapping[str, Any],
    provenance: str | None,
    schema_path: Path | str | None = None,
    fixture_environment: bool | None = None,
    provenance_by_handle: Mapping[str, str] | None = None,
) -> CalibrationRegistry:
    """从落盘的 manifest + 注册表文件构造 ``CalibrationRegistry``（含 schema 校验）。

    Args:
        manifest_path: 单条 manifest（当前生效版本）。
        registry_path: ``registry_index`` + ``keys`` 的注册表文件。
        runtime_fingerprint: **当前运行期**的指纹（六项 + ``tap_block``），由调用方实测注入。
        provenance: 当前入站图像的来源域（``synthetic_rendered`` / ``internal_fixture`` /
            ``self_captured`` / ``real_photographs`` …）。必须由服务端图像链路给出，
            不得由请求方声明。
        schema_path: manifest schema 路径；None 时按 ``SCHEMA_CANDIDATES`` 发现。
        fixture_environment: 当前是否 fixture 环境；None 时取注册表的 ``fixture_environment``。
        provenance_by_handle: 按 ``vision_handle`` 覆盖来源域（混合来源批次用）。

    Returns:
        注册表视图；schema 校验失败的 manifest 仍留在 ``manifests`` 里但记入
        ``schema_errors``，由 G1 拒绝（不静默剔除，便于审计定位）。
    """
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    registry = json.loads(Path(registry_path).read_text(encoding="utf-8"))
    index = registry.get("registry_index") or {}
    schema = load_manifest_schema(schema_path)
    errors = validate_manifest(manifest, schema)
    version = str(manifest.get("registry_version") or "")
    fixture_env = bool(registry.get("fixture_environment", True)) if fixture_environment is None else bool(
        fixture_environment
    )
    return CalibrationRegistry(
        manifests={version: manifest} if version else {},
        keys={row["key_id"]: row for row in registry.get("keys") or [] if "key_id" in row},
        trusted_versions=frozenset(index.get("trusted_versions") or ()),
        revoked=frozenset(index.get("revoked") or ()),
        superseded=dict(index.get("superseded") or {}),
        known_manifest_majors=frozenset(str(item) for item in index.get("manifest_version_major_known") or ("1",)),
        runtime_fingerprint=dict(runtime_fingerprint),
        provenance=provenance,
        provenance_by_handle=dict(provenance_by_handle or {}),
        fixture_environment=fixture_env,
        evaluation_set_digests=dict(registry.get("evaluation_set_digests") or {}),
        schema_errors={version: errors} if errors else {},
    )


# ====================================================================== 工具
def _res(ok: bool, reason: str | None, detail: str) -> dict[str, Any]:
    """构造单条门槛结果。"""
    return {"ok": bool(ok), "reason": None if ok else reason, "detail": detail}


def canonical_manifest_bytes(manifest: Mapping[str, Any]) -> bytes:
    """被签名的 canonical bytes（键排序 / UTF-8 / 无空格分隔符 / 禁 NaN·Inf）。"""
    body = {key: value for key, value in manifest.items() if key not in ("signature_value", "signed_payload_sha256")}
    return json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(
        "utf-8"
    )


def manifest_signed_digest(manifest: Mapping[str, Any]) -> str:
    """重算 ``signed_payload_sha256``（服务端重算值，不采信字段自述）。"""
    return hashlib.sha256(canonical_manifest_bytes(manifest)).hexdigest()


def _parse(moment: Any) -> datetime | None:
    """宽松解析时间戳（非法/缺失返回 None）。"""
    if not isinstance(moment, str) or not moment:
        return None
    try:
        return parse_ts(moment)
    except (TypeError, ValueError):
        return None


def evidence_provenance(evidence: Mapping[str, Any], registry: CalibrationRegistry) -> str | None:
    """取**服务端记录**的图像来源域（G0 的判据）。

    优先级：``vision_handle`` 的逐图记录 → 注册表的当前来源域。证据里即使出现
    ``provenance`` 字段也不采信——否则 G0 会像 ``calibration_passed`` 一样可被自封。
    """
    handle = evidence.get("vision_handle")
    if isinstance(handle, str) and handle:
        recorded = registry.provenance_by_handle.get(handle)
        if recorded:
            return recorded
    return registry.provenance


def active_manifest(evidence: Mapping[str, Any], registry: CalibrationRegistry) -> Mapping[str, Any] | None:
    """按证据的 ``calibration_registry_version`` 取注册表中的 manifest（未见返回 None）。"""
    return registry.manifest(evidence.get("calibration_registry_version"))


def _major_of(version: Any) -> str:
    """取 manifest 结构版本 MAJOR。"""
    return str(version or "").split(".")[0]


# ====================================================================== 门槛
def gate_g0_domain(
    manifest: Mapping[str, Any], registry: CalibrationRegistry, evidence: Mapping[str, Any]
) -> dict[str, Any]:
    """G0 域匹配（前置）：图像来源必须落在 ``valid_for`` 且不命中 ``not_valid_for``。"""
    domain = manifest.get("domain_limit")
    if not isinstance(domain, Mapping):
        return _res(False, "visual_domain_mismatch:missing_domain_limit", "manifest 缺必填 domain_limit")
    if domain.get("generalization_claim") is not False:
        return _res(False, "visual_domain_mismatch:generalization_claim", "generalization_claim 必须为 false")
    source = evidence_provenance(evidence, registry)
    if not source:
        return _res(False, "visual_domain_mismatch:unknown_provenance", "服务端未记录入站图像来源域")
    valid_for = tuple(str(item) for item in domain.get("valid_for") or ())
    not_valid_for = tuple(str(item) for item in domain.get("not_valid_for") or ())
    checks = {
        "source": source,
        "in_not_valid_for": source in not_valid_for,
        "in_valid_for": source in valid_for,
    }
    ok = checks["in_valid_for"] and not checks["in_not_valid_for"]
    return _res(ok, f"visual_domain_mismatch:{source}", json.dumps(checks, ensure_ascii=False))


def gate_g1_trusted(manifest: Mapping[str, Any], registry: CalibrationRegistry) -> dict[str, Any]:
    """G1 注册表受信：受信集合 ∈ / ``status=active`` / MAJOR 已知 / manifest 过 schema。"""
    version = str(manifest.get("registry_version") or "")
    schema_errors = registry.schema_errors.get(version)
    checks = {
        "in_trusted_versions": version in registry.trusted_versions,
        "status_active": manifest.get("status") == "active",
        "major_known": _major_of(manifest.get("manifest_version")) in registry.known_manifest_majors,
        "schema_checked": schema_errors is not None,
        "schema_valid": not schema_errors,
    }
    ok = all(checks[key] for key in ("in_trusted_versions", "status_active", "major_known", "schema_valid"))
    detail = json.dumps({**checks, "schema_errors": list(schema_errors or ())[:3]}, ensure_ascii=False)
    return _res(ok, "visual_registry_untrusted", detail)


def gate_g2_evaluation_set(
    manifest: Mapping[str, Any], evidence: Mapping[str, Any], registry: CalibrationRegistry
) -> dict[str, Any]:
    """G2 评估集版本匹配 + 指纹双绑定。

    指纹比对的"服务端重算值"来自注册表独立记录的 ``evaluation_set_digests``
    （由评估集数据集独立重算后随部署注入，**不是** manifest 自述）。注册表未提供该版本
    的独立摘要时，指纹一致性由 G7 的签名覆盖（``evaluation_set_sha256`` 在被签字节内），
    此时 detail 记 ``independent_digest=false`` 以便审计区分。
    """
    version = manifest.get("evaluation_set_version")
    declared = manifest.get("evaluation_set_sha256")
    independent = registry.evaluation_set_digests.get(str(version)) if version is not None else None
    checks = {
        "evidence_version_eq": evidence.get("evaluation_set_version") == version,
        "independent_digest": independent is not None,
        "manifest_sha_eq_independent": independent is None or independent == declared,
    }
    ok = checks["evidence_version_eq"] and checks["manifest_sha_eq_independent"]
    detail = json.dumps(
        {
            **checks,
            "manifest_sha": str(declared)[:16],
            "independent_sha": str(independent)[:16] if independent else None,
        },
        ensure_ascii=False,
    )
    return _res(ok, "visual_evaluation_set_mismatch", detail)


def gate_g3_samples(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """G3 样本量达标：总场景 / 留出场景 / 逐维度，并核对与评估集口径是否自洽。"""
    thresholds = manifest.get("thresholds") or {}
    counts = manifest.get("sample_counts") or {}
    evaluation = manifest.get("evaluation_set") or {}
    problems: list[str] = []

    def need(key: str, fallback_key: str) -> int:
        """取阈值（缺省回退到评估集字段，避免缺阈值时静默放行）。"""
        value = thresholds.get(key)
        if isinstance(value, int):
            return value
        value = evaluation.get(fallback_key)
        return int(value) if isinstance(value, int) else 1

    total = int(counts.get("total_scenes") or 0)
    holdout = int(counts.get("holdout_scenes") or 0)
    if total < need("min_total_scenes", "scene_count"):
        problems.append(f"visual_sample_insufficient:total({total}<{need('min_total_scenes', 'scene_count')})")
    if holdout < need("min_holdout_scenes", "holdout_scene_count"):
        problems.append(
            f"visual_sample_insufficient:holdout({holdout}<{need('min_holdout_scenes', 'holdout_scene_count')})"
        )
    min_per_dim = need("min_scenes_per_dimension", "holdout_scene_count")
    for dimension, count in (counts.get("per_dimension") or {}).items():
        if int(count) < min_per_dim:
            problems.append(f"visual_sample_insufficient:{dimension}({count}<{min_per_dim})")
    # 跨字段自洽（schema x-invariants）：留出数必须与评估集一致、总数不得超出评估集
    declared_holdout = evaluation.get("holdout_scene_count")
    if isinstance(declared_holdout, int) and declared_holdout != holdout:
        problems.append(f"visual_sample_insufficient:holdout_mismatch({holdout}!={declared_holdout})")
    declared_total = evaluation.get("scene_count")
    if isinstance(declared_total, int) and total > declared_total:
        problems.append(f"visual_sample_insufficient:total_exceeds_eval_set({total}>{declared_total})")
    return _res(not problems, problems[0] if problems else None, json.dumps({"problems": problems}, ensure_ascii=False))


def gate_g4_metrics(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """G4 留出集指标达标：只校验自称 ``calibrated`` 的维度 + 整体 ECE。"""
    thresholds = manifest.get("thresholds") or {}
    metrics = manifest.get("holdout_metrics") or {}
    dimensions = manifest.get("dimension_status") or {}
    min_rho = float(thresholds.get("min_spearman_rho", 1.0))
    min_agreement = float(thresholds.get("min_direction_agreement", 1.0))
    max_ece = float(thresholds.get("max_ece", 0.0))
    problems: list[str] = []

    ece = metrics.get("expected_calibration_error")
    if not isinstance(ece, (int, float)):
        problems.append("visual_metric_below_threshold:expected_calibration_error(missing)")
    elif float(ece) > max_ece:
        problems.append(f"visual_metric_below_threshold:ece({ece}>{max_ece})")

    for dimension, key in (("arousal", "arousal_spearman_rho"), ("novelty", "novelty_spearman_rho")):
        if dimensions.get(dimension) != "calibrated":
            continue
        value = metrics.get(key)
        if not isinstance(value, (int, float)) or float(value) < min_rho:
            problems.append(f"visual_metric_below_threshold:{key}({value}<{min_rho})")

    if dimensions.get("valence_direction") == "calibrated":
        value = metrics.get("valence_direction_agreement")
        if not isinstance(value, (int, float)) or float(value) < min_agreement:
            problems.append(f"visual_metric_below_threshold:valence_direction_agreement({value}<{min_agreement})")
    return _res(not problems, problems[0] if problems else None, json.dumps({"problems": problems}, ensure_ascii=False))


def gate_g5_freshness(
    manifest: Mapping[str, Any], evidence: Mapping[str, Any], now: datetime
) -> dict[str, Any]:
    """G5 未过期：标定有效期 + 回归周期 + 证据新鲜度（相等即过期）。"""
    expires_at = _parse(manifest.get("expires_at"))
    due_at = _parse(manifest.get("revalidation_due_at"))
    evidence_expires_at = _parse(evidence.get("expires_at"))
    checks = {
        "before_manifest_expiry": expires_at is not None and now < expires_at,
        "before_revalidation_due": due_at is not None and now <= due_at,
        "before_evidence_expiry": evidence_expires_at is not None and now < evidence_expires_at,
    }
    ok = all(checks.values())
    calibration_ok = checks["before_manifest_expiry"] and checks["before_revalidation_due"]
    return _res(
        ok,
        "visual_calibration_expired" if not calibration_ok else "visual_evidence_expired",
        json.dumps(checks, ensure_ascii=False),
    )


def gate_g6_revocation(manifest: Mapping[str, Any], registry: CalibrationRegistry) -> dict[str, Any]:
    """G6 未吊销 / 未被取代。"""
    version = str(manifest.get("registry_version") or "")
    checks = {
        "status_not_revoked": manifest.get("status") != "revoked",
        "id_not_in_crl": str(manifest.get("registry_id") or "") not in registry.revoked,
        "version_not_superseded": version not in set(registry.superseded.values()),
    }
    return _res(all(checks.values()), "visual_calibration_revoked", json.dumps(checks, ensure_ascii=False))


def gate_g7_signature(manifest: Mapping[str, Any], registry: CalibrationRegistry) -> dict[str, Any]:
    """G7 签名有效：重算摘要 + ed25519 验签 + 公钥在表 + ``key_scope`` 与环境匹配。"""
    key_id = manifest.get("key_id")
    key = registry.keys.get(str(key_id)) if isinstance(key_id, str) else None
    if key is None:
        return _res(False, "visual_signature_key_unknown", f"key_id={key_id} 不在公钥表")

    declared = manifest.get("signed_payload_sha256")
    fixture_placeholder = (
        bool(manifest.get("fixture"))
        and registry.fixture_environment
        and isinstance(declared, str)
        and declared == registry.fixture_signed_payload_sha256
    )
    if not fixture_placeholder:
        recomputed = manifest_signed_digest(manifest)
        if recomputed != declared:
            return _res(
                False,
                "visual_signature_mismatch",
                f"signed_payload_sha256 重算不等 ({recomputed[:16]}… != {str(declared)[:16]}…)",
            )
        if manifest.get("signature_algorithm") != "ed25519":
            return _res(False, "visual_signature_mismatch", "signature_algorithm 非 ed25519")
        verified = _verify_ed25519(manifest, key)
        if verified is not None:
            return _res(False, "visual_signature_mismatch", verified)

    key_scope = key.get("key_scope")
    if key_scope != manifest.get("key_scope"):
        return _res(
            False,
            "visual_signature_key_unknown",
            f"公钥表 key_scope={key_scope} != manifest key_scope={manifest.get('key_scope')}",
        )
    if key_scope == "test_only" and not registry.fixture_environment:
        return _res(False, "visual_fixture_not_trusted", "test_only 签名在非 fixture 环境必须被拒")
    if manifest.get("fixture") and not registry.fixture_environment:
        return _res(False, "visual_fixture_not_trusted", "fixture manifest 在非 fixture 环境必须被拒")
    detail = "夹具占位摘要（fixture 环境）" if fixture_placeholder else "ed25519 验签通过"
    return _res(True, None, detail)


def _verify_ed25519(manifest: Mapping[str, Any], key: Mapping[str, Any]) -> str | None:
    """用公钥表里的 ed25519 公钥验签；返回失败描述，None 表示通过。"""
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric import ed25519
    except ImportError:  # pragma: no cover - 环境缺依赖时不得放行
        return "cryptography 不可用，无法验签（拒绝放行）"
    try:
        public = ed25519.Ed25519PublicKey.from_public_bytes(bytes.fromhex(str(key.get("pubkey_hex") or "")))
        public.verify(bytes.fromhex(str(manifest.get("signature_value") or "")), canonical_manifest_bytes(manifest))
    except (InvalidSignature, ValueError, TypeError) as exc:
        return f"ed25519 验签失败: {type(exc).__name__}"
    return None


def gate_g8_runtime(manifest: Mapping[str, Any], registry: CalibrationRegistry) -> dict[str, Any]:
    """G8 运行时指纹一致：六项逐项相等 + ``tap_block`` 两侧同 null 或同值。"""
    declared = manifest.get("runtime_fingerprint") or {}
    actual = registry.runtime_fingerprint or {}
    problems = [
        f"visual_fingerprint_mismatch:{name}"
        for name in RUNTIME_FINGERPRINT_FIELDS
        if declared.get(name) != actual.get(name)
    ]
    if declared.get("tap_block") != actual.get("tap_block"):
        problems.append("visual_fingerprint_mismatch:tap_block")
    return _res(not problems, problems[0] if problems else None, json.dumps({"problems": problems}, ensure_ascii=False))


# ====================================================================== 唯一置位点
def resolve_calibration(
    evidence: Mapping[str, Any], registry: CalibrationRegistry, now: datetime
) -> tuple[bool, str | None, list[dict[str, Any]]]:
    """**唯一**允许产生 ``calibration_passed=True`` 的地方（设计 §5.2）。

    Args:
        evidence: ``visualEvidence`` 形状的证据字典。其 ``calibration_passed`` 一律丢弃。
        registry: 服务端注册表（受信集合 / 公钥 / 吊销 / 运行时指纹 / 来源域）。
        now: 唯一时间源。

    Returns:
        ``(passed, reason, audit)``：``passed`` 只由 G0–G8 与逐维保守口径决定；
        ``reason`` 是首个失败原因（通过时为 None）；``audit`` 是审计事件列表
        （门槛失败明细 + 自封拒绝事件）。``reasons`` 只用于审计，**不得**外泄为 error_code。
    """
    audit: list[dict[str, Any]] = []
    manifest = active_manifest(evidence, registry)
    if manifest is None:
        reasons = ["visual_registry_untrusted"]
        claimed = evidence.get("calibration_passed") is True
        if claimed:
            audit.append({"event": "visual_calibration_self_claimed_rejected", "reasons": reasons})
        audit.append(
            {
                "event": "visual_calibration_registry_missing",
                "registry_version": evidence.get("calibration_registry_version"),
            }
        )
        return False, reasons[0], audit

    results: dict[str, dict[str, Any]] = {}
    # G0 是前置门槛：不过 G0 不再进入 G1–G8（域不匹配时其余门槛全部无意义）
    results["G0"] = gate_g0_domain(manifest, registry, evidence)
    if not results["G0"]["ok"]:
        audit.append({"event": "visual_calibration_gates_skipped", "after": "G0"})
    else:
        # G6（吊销/取代）先于 G1（受信）判定：已被吊销的条目再判"是否受信"没有意义，
        # 且这样 reason 会指向"已吊销"而不是含糊的"不受信"。
        results["G6"] = gate_g6_revocation(manifest, registry)
        results["G1"] = gate_g1_trusted(manifest, registry)
        results["G2"] = gate_g2_evaluation_set(manifest, evidence, registry)
        results["G3"] = gate_g3_samples(manifest)
        results["G4"] = gate_g4_metrics(manifest)
        results["G5"] = gate_g5_freshness(manifest, evidence, now)
        results["G7"] = gate_g7_signature(manifest, registry)
        results["G8"] = gate_g8_runtime(manifest, registry)

    reasons = [result["reason"] for result in results.values() if not result["ok"] and result["reason"]]
    gates_ok = not reasons
    # §5.2 规则 2（首版保守口径）：visualEvidence 只有一个 calibration_passed 字段，
    # 任一维度未标定即整体 False（宁可零增量）。G4 只校验自称 calibrated 的维度，
    # 因此这条保守规则必须在置位处显式执行，否则未标定维度会被"跳过"而不是"阻断"。
    uncalibrated = sorted(
        dimension for dimension, status in (manifest.get("dimension_status") or {}).items() if status != "calibrated"
    )
    if gates_ok and uncalibrated:
        reasons.append(f"visual_dimension_uncalibrated:{','.join(uncalibrated)}")

    passed = gates_ok and not uncalibrated
    for gate, result in results.items():
        if not result["ok"]:
            audit.append(
                {"event": "visual_calibration_gate_failed", "gate": gate, "reason": result["reason"],
                 "detail": result["detail"]}
            )
    if evidence.get("calibration_passed") is True and not passed:
        # 自封 = 伪造，不是"降级"：既不融合，也不得静默改判成"中性视觉"
        audit.append({"event": "visual_calibration_self_claimed_rejected", "reasons": reasons})
    return passed, (None if passed else (reasons[0] if reasons else "visual_not_calibrated")), audit
