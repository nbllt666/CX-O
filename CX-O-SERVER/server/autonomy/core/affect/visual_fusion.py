"""T5 合格视觉证据的**有界晚融合**（只改 appraisal 置信度，不写 needs/STEER/intent）。

实现依据 ``contracts/design/t5_reducer.md`` §6 与 ``t5_vectors.json`` 的 ``visual`` 组（V01–V10）：

七道闸（顺序固定，任一失败即该条证据不生效，fail-closed）：

1. 模式闸：``visual_influence_enabled=false`` → ``visual_influence_disabled``；
   ``mode ∈ {shadow, observe}`` 只算 ``reported_*``、``applied=0``（AC-6 出站零改变）；
   ``mode=off`` → ``mode_forced_off``。
2. 状态闸：``missing`` / ``unknown`` / ``uncalibrated`` 一律**零增量**且不产生 appraisal
   （``visual_evidence_absent:{reason}`` / ``visual_not_calibrated``），与"有证据且评价为中性"可区分。
3. 校准闸：**判据由 ``calibration.resolve_calibration()`` 给出**（T10a 的 G0–G8，服务端唯一
   置位点）。本模块只做三道**线级前置**——注册签名必须存在且算法为 ed25519、证据引用的
   ``signed_payload_sha256`` 必须等于当前生效 manifest 的被签摘要、``fixture`` 标记必须与
   manifest 一致——然后把决定权交给 ``resolve_calibration()``。入站
   ``calibration_passed`` **一律丢弃**（自封被拒由 calibration 记审计事件）。
4. 过期闸（本层独立复核，与 T10a 的 G5 **刻意重复**：设计 §4.5 要求两侧各跑一遍做双实现
   交叉验证，闸 3 通过后此闸几乎不可能失败，但删掉它就等于把过期判定单点化）。
   ``now < expires_at``（相等即过期）。
5. 权重闸：``0 < single ≤ 0.20``、``0 < total ≤ 0.30``、``0 < half_life_s ≤ 30``；
   **超限即拒绝整条证据，不静默截断**。
6. 归零闸：归零代次未被显式重新开启、且证据签发时间晚于归零时刻，否则 ``visual_zeroed``。
7. 预算闸：``Σ accepted single ≤ 0.30``，超出预算的那条及之后全部丢弃（``visual_total_weight_exceeded``）。

融合口径（使 V01 与 V06 同时成立）：

* 预算按**逐条 ``visual_single_weight``** 累加（V06 三条 0.125 → 只收两条 0.25）。
* 报告/生效的**总权重**取已接受证据声明的 ``visual_total_weight`` 最小值（证据自述的融合包络），
  再按上限 0.30 收拢；V01 单条证据声明 0.25 → 生效总权重 0.25。
* ``applied_delta = weighted_mean(fusion_delta · decay) · applied_total_weight``，
  由构造恒落在 ``[-0.30, 0.30]``。
* 置信度合成：``confidence = base + applied_delta · (1 − base)``，``base`` 是**首次融合前**的
  置信度快照 —— 同一 episode 的多次证据从同一基线重算，不会逐次复利放大。
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Mapping

from . import calibration
from .episode import decay_factor, parse_ts

#: fixture 注册表的签名载荷占位摘要（逐字取自
#: ``contracts/mock/scenarios/vision.calibrated.json`` 与 ``t5_vectors.json`` 的合格样例）。
#: 生产者是 ``calibration``（G7 的夹具分支）；此处保留同名常量供既有引用。
FIXTURE_SIGNED_PAYLOAD_SHA256 = calibration.FIXTURE_SIGNED_PAYLOAD_SHA256

#: 缺失原因的受控词表（``visualEvidence.missing_reason``）之外的默认值。
DEFAULT_MISSING_REASON = "image_decode_failed"


@dataclass(frozen=True)
class VisualTrust:
    """视觉信任域：**服务端校准注册表**（T10a G0–G8 的唯一真相源）。

    ``registry`` 携带受信版本集合、公钥表、吊销/取代清单、运行时指纹与入站图像来源域；
    它由部署注入，不来自请求方。默认值是夹具引导注册表（``fixture:`` 前缀 + ``test_only``
    占位摘要），只让 ``mock/scenarios/vision.calibrated.json`` 同源的夹具链路自洽，
    **不代表任何真实标定**。
    """

    registry: calibration.CalibrationRegistry = field(
        default_factory=calibration.fixture_bootstrap_registry
    )


DEFAULT_TRUST = VisualTrust()


@dataclass(frozen=True)
class VisualCaps:
    """权重上下限（来自 ``ReducerConfig``，禁止在此硬编码生效值）。"""

    single_weight_max: float = 0.20
    total_weight_max: float = 0.30
    half_life_s_max: float = 30.0


@dataclass(frozen=True)
class VisualAccum:
    """视觉融合累加器（按 episode 归属；episode 更换或归零即重置）。"""

    episode_id: str | None = None
    base_confidence: float = 0.0
    applied_total_weight: float = 0.0
    applied_single_weight: float = 0.0
    applied_delta: float = 0.0
    weight_sum: float = 0.0
    weighted_delta_sum: float = 0.0
    accepted_count: int = 0
    rejected_count: int = 0
    reported_total_weight: float = 0.0
    reported_delta: float = 0.0
    fusion_delta: float = 0.0
    effective_status: str = "uncalibrated"
    reported_status: str = "unknown"
    confidence_label: str = "unknown"
    outbound_change: int = 0

    def to_dict(self) -> dict[str, Any]:
        """导出为可持久化字典。"""
        return {
            "episode_id": self.episode_id,
            "base_confidence": self.base_confidence,
            "applied_total_weight": self.applied_total_weight,
            "applied_single_weight": self.applied_single_weight,
            "applied_delta": self.applied_delta,
            "weight_sum": self.weight_sum,
            "weighted_delta_sum": self.weighted_delta_sum,
            "accepted_count": self.accepted_count,
            "rejected_count": self.rejected_count,
            "reported_total_weight": self.reported_total_weight,
            "reported_delta": self.reported_delta,
            "fusion_delta": self.fusion_delta,
            "effective_status": self.effective_status,
            "reported_status": self.reported_status,
            "confidence_label": self.confidence_label,
            "outbound_change": self.outbound_change,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "VisualAccum":
        """从持久化字典构造（缺字段按默认值补齐）。"""
        known = {name for name in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{key: value for key, value in data.items() if key in known})


@dataclass(frozen=True)
class FusionOutcome:
    """单条视觉证据的融合判定结果（供 ``ApplyResult.visual`` 回传审计）。"""

    accepted: bool
    applied: bool
    notices: tuple[str, ...]
    accum: VisualAccum
    confidence: float | None
    applied_single_weight: float = 0.0
    applied_total_weight: float = 0.0
    applied_delta: float = 0.0
    reported_total_weight: float = 0.0
    reported_delta: float = 0.0
    fusion_delta: float = 0.0
    effective_status: str = "uncalibrated"
    reported_status: str = "unknown"


def canonical_evidence_sha256(evidence: Mapping[str, Any]) -> str:
    """证据归一化摘要：键排序 + 紧凑分隔符 + UTF-8 + ``-0.0→0.0`` + 禁 NaN/Inf。

    仅作诊断/对拍用途。生产路径的签名判据已收归 :mod:`calibration`（被签对象是
    manifest 的 canonical bytes，不是证据本身），本函数不再参与任何门槛判定。
    """
    normalized = _normalize(evidence)
    payload = json.dumps(
        normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _normalize(value: Any) -> Any:
    """递归归一：浮点规整（``-0.0→0.0``、NaN/Inf 抛错）、去签名块自身。"""
    if isinstance(value, Mapping):
        return {key: _normalize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize(item) for item in value]
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("视觉证据归一化禁止 NaN/Inf")
        return 0.0 if value == 0.0 else value
    if isinstance(value, int):
        return value
    return value


def fuse(
    evidence: Mapping[str, Any],
    *,
    signature: Mapping[str, Any] | None,
    fusion_delta: Any,
    mode: str | None,
    now: datetime,
    caps: VisualCaps,
    trust: VisualTrust,
    accum: VisualAccum,
    episode_id: str | None,
    episode_confidence: float,
    visual_zero_epoch: int,
    visual_enable_epoch: int,
    zeroed_at: str | None,
    influence_enabled: bool,
) -> FusionOutcome:
    """对单条视觉证据执行七道闸与有界融合。

    Args:
        evidence: ``visualEvidence`` 形状的字典。
        signature: ``payload.registration_signature``（注册签名；与视觉证据同级传递）。
        fusion_delta: ``observation.visual.payload.fusion_delta``（未加权归一化信号）。
        mode: 生效模式（``observe`` / ``shadow`` / ``enabled`` / ``off``）。
        now: 唯一时间源。
        caps: 权重上下限。
        trust: 视觉信任域。
        accum: 当前 episode 的累加器（evidence 归属不同 episode 时内部重置）。
        episode_id: 当前 episode id（None 表示无 episode，融合无效）。
        episode_confidence: 当前 episode 置信度（基线）。
        visual_zero_epoch: 视觉归零代次。
        visual_enable_epoch: 视觉显式重新开启代次。
        zeroed_at: 最近一次归零时刻。
        influence_enabled: 用户是否显式开启视觉影响。

    Returns:
        ``FusionOutcome``；``accepted=True`` 表示该条证据进入累加器，``applied=True``
        表示置信度已被改写。任何闸失败都只拒绝**该条证据**（fail-closed），不影响先前已接受的。
    """
    status = str(evidence.get("visual_status") or "unknown")
    declared_total = _positive_or_zero(evidence.get("visual_total_weight"))
    declared_single = _positive_or_zero(evidence.get("visual_single_weight"))
    delta_signal = _clamp_signed(_as_float(fusion_delta, 0.0), 1.0)
    decay = _evidence_decay(evidence, now)
    reported_total = min(declared_total, float(caps.total_weight_max))
    reported_delta = delta_signal * reported_total * decay

    # 归属判定：证据换了 episode 即重置累加器，并把置信度基线快照为当前 episode 置信度
    fresh = accum.episode_id != episode_id
    base = replace(
        accum,
        episode_id=episode_id,
        reported_status=status,
        reported_total_weight=reported_total,
        reported_delta=reported_delta,
        fusion_delta=delta_signal,
    )
    if fresh:
        base = replace(
            base,
            base_confidence=float(episode_confidence),
            applied_total_weight=0.0,
            applied_single_weight=0.0,
            applied_delta=0.0,
            weight_sum=0.0,
            weighted_delta_sum=0.0,
            accepted_count=0,
            rejected_count=0,
        )

    def _reject(reason: str, *, effective: str | None = None) -> FusionOutcome:
        """构造拒绝结果：不改置信度、不递增权重，只记 reason 与拒绝计数。

        未通过时 ``fusion_delta`` 必须归零（design §5.3：未校准的
        ``observationVisualPayload.fusion_delta`` 由 schema 强制为 0），
        入站信号只在 ``reported_delta`` 里留痕供审计。
        """
        rejected = replace(
            base,
            rejected_count=base.rejected_count + 1,
            effective_status=effective or base.effective_status,
            fusion_delta=0.0,
        )
        return FusionOutcome(
            accepted=False,
            applied=False,
            notices=(reason,),
            accum=rejected,
            confidence=None,
            reported_total_weight=reported_total,
            reported_delta=reported_delta,
            fusion_delta=0.0,
            effective_status=rejected.effective_status,
            reported_status=status,
        )

    # ---- 闸 1：模式
    if not influence_enabled:
        return _reject("visual_influence_disabled", effective="uncalibrated")
    if episode_id is None:
        return _reject("visual_no_episode", effective="uncalibrated")
    effective_mode = str(mode or "enabled")
    if effective_mode == "off":
        return _reject("mode_forced_off", effective="uncalibrated")
    if effective_mode in ("shadow", "observe"):
        return _reject("visual_influence_shadowed", effective="uncalibrated")

    # ---- 闸 2：视觉状态
    if status in ("missing", "unknown"):
        reason = evidence.get("missing_reason") or (
            DEFAULT_MISSING_REASON if status == "missing" else "unknown"
        )
        return _reject(f"visual_evidence_absent:{reason}", effective=status)
    if status == "uncalibrated":
        return _reject("visual_not_calibrated", effective="uncalibrated")
    if status != "calibrated":
        return _reject(f"visual_evidence_absent:{status}", effective="uncalibrated")

    # ---- 闸 3：校准（判据由 T10a 的 resolve_calibration 给出）
    failure = _calibration_failure(evidence, signature, trust, now)
    if failure is not None:
        return _reject(failure, effective="uncalibrated")

    # ---- 闸 4：有效期
    expires_at = evidence.get("expires_at")
    if not isinstance(expires_at, str) or not expires_at:
        return _reject("visual_not_calibrated", effective="uncalibrated")
    if now >= parse_ts(expires_at):
        return _reject("visual_evidence_expired", effective=base.effective_status)

    # ---- 闸 5：权重上下限（超限即拒绝，不截断）
    if not 0.0 < declared_single <= float(caps.single_weight_max):
        return _reject("visual_weight_out_of_range:visual_single_weight")
    if not 0.0 < declared_total <= float(caps.total_weight_max):
        return _reject("visual_weight_out_of_range:visual_total_weight")
    half_life = evidence.get("half_life_s")
    if half_life is None or not 0.0 < float(half_life) <= float(caps.half_life_s_max):
        return _reject("visual_weight_out_of_range:half_life_s")

    # ---- 闸 6：归零
    if visual_zero_epoch > visual_enable_epoch:
        return _reject("visual_zeroed", effective=base.effective_status)
    issued_at = evidence.get("issued_at")
    if zeroed_at and isinstance(issued_at, str) and issued_at:
        if parse_ts(issued_at) <= parse_ts(zeroed_at):
            return _reject("visual_zeroed", effective=base.effective_status)

    # ---- 闸 7：总权重预算（预算按逐条 single 累加）
    if base.weight_sum + declared_single > float(caps.total_weight_max) + 1e-12:
        return _reject("visual_total_weight_exceeded", effective="calibrated")

    # ---- 接受：累加权重、从基线重算置信度
    weight_sum = base.weight_sum + declared_single
    weighted_delta_sum = base.weighted_delta_sum + declared_single * delta_signal * decay
    # 生效总权重取已接受证据声明的融合包络最小值（首条即其自述 total），再按上限收拢
    envelope = (
        min(declared_total, base.applied_total_weight)
        if base.applied_total_weight
        else declared_total
    )
    applied_total = min(envelope, float(caps.total_weight_max))
    applied_delta = (weighted_delta_sum / weight_sum) * applied_total
    base_confidence = base.base_confidence
    new_confidence = _clamp_unit(base_confidence + applied_delta * (1.0 - base_confidence))
    updated = replace(
        base,
        applied_total_weight=applied_total,
        applied_single_weight=max(base.applied_single_weight, declared_single),
        applied_delta=applied_delta,
        weight_sum=weight_sum,
        weighted_delta_sum=weighted_delta_sum,
        accepted_count=base.accepted_count + 1,
        effective_status="calibrated",
        confidence_label="numeric",
    )
    return FusionOutcome(
        accepted=True,
        applied=True,
        notices=(),
        accum=updated,
        confidence=new_confidence,
        applied_single_weight=updated.applied_single_weight,
        applied_total_weight=updated.applied_total_weight,
        applied_delta=applied_delta,
        reported_total_weight=reported_total,
        reported_delta=reported_delta,
        fusion_delta=delta_signal,
        effective_status="calibrated",
        reported_status=status,
    )


def _calibration_failure(
    evidence: Mapping[str, Any],
    signature: Mapping[str, Any] | None,
    trust: VisualTrust,
    now: datetime,
) -> str | None:
    """闸 3 的细分判定：返回稳定 reason，None 表示通过。

    分两层：**线级前置**（签名存在性/算法/被签摘要归属/fixture 标记一致性）在本模块判定，
    因为它们是"这条证据引用了哪条签名"的传输层事实；**门槛判定**（G0–G8）交给
    :func:`calibration.resolve_calibration`，本模块不重复实现任何一条门槛。
    """
    if not isinstance(signature, Mapping):
        return "visual_signature_missing"
    signed = signature.get("signed_payload_sha256")
    if not isinstance(signed, str) or not signed or not signature.get("value"):
        return "visual_signature_missing"
    if signature.get("algorithm") != "ed25519":
        return "visual_signature_mismatch"

    manifest = calibration.active_manifest(evidence, trust.registry)
    if manifest is None:
        return "visual_registry_untrusted"
    # 证据必须引用**当前生效 manifest** 的被签摘要，否则等于用 A 的签名给 B 的证据背书
    if signed != manifest.get("signed_payload_sha256"):
        return "visual_signature_mismatch"
    if bool(evidence.get("fixture")) != bool(manifest.get("fixture")):
        return "visual_fixture_not_trusted"

    passed, reason, _audit = calibration.resolve_calibration(evidence, trust.registry, now)
    if not passed:
        return reason or "visual_not_calibrated"
    return None


def _evidence_decay(evidence: Mapping[str, Any], now: datetime) -> float:
    """单条证据的新鲜度因子 ``0.5 ** (age / half_life)``（缺 ``issued_at`` 视为不衰减）。"""
    issued_at = evidence.get("issued_at")
    half_life = evidence.get("half_life_s")
    if not isinstance(issued_at, str) or not issued_at or half_life is None:
        return 1.0
    age = (now - parse_ts(issued_at)).total_seconds()
    return decay_factor(age, float(half_life))


def _as_float(value: Any, fallback: float) -> float:
    """宽松取浮点（缺失/非法回退默认值）。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback


def _positive_or_zero(value: Any) -> float:
    """取非负浮点（缺失/负值归零）。"""
    return max(0.0, _as_float(value, 0.0))


def _clamp_signed(value: float, limit: float) -> float:
    """收拢到 [-limit, limit]。"""
    return max(-limit, min(limit, float(value)))


def _clamp_unit(value: float) -> float:
    """收拢到 [0,1]。"""
    return max(0.0, min(1.0, float(value)))


def zeroed(accum: VisualAccum) -> VisualAccum:
    """归零：生效总权重清零（此后同一证据再来按闸 6 拒绝，§6.4）。"""
    return replace(
        accum,
        applied_total_weight=0.0,
        applied_single_weight=0.0,
        applied_delta=0.0,
        weight_sum=0.0,
        weighted_delta_sum=0.0,
        reported_total_weight=0.0,
        reported_delta=0.0,
        effective_status="uncalibrated",
        confidence_label=accum.confidence_label,
        outbound_change=0,
    )
