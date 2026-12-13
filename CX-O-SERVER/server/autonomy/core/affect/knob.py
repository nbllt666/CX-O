"""T6d 注入强度旋钮（CX-O 侧）：状态 + 上限 + 变化率 + 审计 + 受保护端点载荷。

口径来源（只读）：
- `.trae/specs/expand-emotion-directions-171/spec.md`「注入强度旋钮（理性 ↔ 情绪化）」：
  `emotion_intensity ∈ [0,1]`，`c = c_max × knob^γ`（γ 可配，默认 2.0），每层 `c_max`、
  全局上限、变化率限制（每分钟最大变化），旋钮状态进入 API/UI 并记录
  `knob / c / config_version` 审计，归零（一键理性）立即把有效强度置 0 且下一轮不注入，
  shadow 下只影响影子报告；
- `.trae/specs/expand-emotion-directions-171/tasks.md` T6d：旋钮值在 precheck **前**确定，
  由判定/预检链路带进 execution artifact，A10 按实际值绑定；
- `contracts/core/motivation_v2_config.schema.json#intent_max_delta_per_min`（0.5/min）与
  `contracts/design/t8_arbitration.md` 的四档（`off` / `observe` / `shadow` / `enabled`）；
- CX-S 侧对应实现 `cx_serve/affect_decision.py::resolve_knob`（同一公式与同一取值域），
  两仓独立实现、口径逐字一致。

边界（写死，实现即契约）：
1. **不接 HTTP**：本模块只产出「受保护端点载荷」（:meth:`IntensityKnob.request_payload`），
   端点装配、鉴权与重试留给 T7/T11；CX-O 不得据此直连判定模型。
2. **不在 CX-O 跑判定**（spec「判定与推理归 CX-S」）：旋钮只把数值/上限/模式交给 CX-S，
   不产生情绪词、方向或 intent。
3. **不新增错误码**：拒绝一律抛 :class:`KnobError`，其 `code` 是旋钮层内部词
   （`knob_out_of_range` / `knob_rate_limited` / `c_max_above_max` / `gamma_invalid`），
   HTTP 层映射 422，**不得**写入 `errors.md` 的 38 码表。
4. **审计只增不改**：`set` / `zero` / 被拒三态都写一行（`accepted` 区分），包含
   `knob / c / config_version`（spec 审计要求）。
5. **确定性**：时间只来自注入的 `clock` / 显式 `now`，不读 wall clock、不用随机数；
   同输入同状态逐字段相同（可回放）。
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

#: 旋钮映射规则版本（与 CX-S `affect_decision.KNOB_VERSION` 同值）
KNOB_VERSION = "emotion-intensity-knob-v1.0.0-draft"

#: 判定端点（受保护；本批不发起 HTTP，只产出载荷）
DECISION_ENDPOINT = "/v1/affect/decision"

#: 缺省强度：0 = 理性（spec Open Question 7 建议默认 0，显式开启）
DEFAULT_INTENSITY = 0.0

#: `c_max` 缺省与硬上限（spec Open Question 9 建议 0.3）
DEFAULT_C_MAX = 0.3
MAX_C_MAX = 1.0

#: 非线性指数 γ（默认 2.0：低档更理性）
DEFAULT_GAMMA = 2.0
MIN_GAMMA = 0.1
MAX_GAMMA = 10.0

#: 变化率上限缺省（与 `intent_max_delta_per_min` 同口径：每分钟 0.5）
DEFAULT_MAX_DELTA_PER_MIN = 0.5

#: 生效档位（`policy.MODES` 同值；本模块只决定"是否注入"）
MODES: tuple[str, ...] = ("enabled", "observe", "shadow", "off")


class KnobError(ValueError):
    """旋钮被拒（纯逻辑层错误，不是服务错误码）。

    Attributes:
        code: 旋钮层内部词（`knob_out_of_range` / `knob_rate_limited` /
            `c_max_above_max` / `gamma_invalid`）。
        details: 审计明细（不含原文/密钥）。
    """

    def __init__(self, code: str, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = str(code)
        self.details: dict[str, Any] = dict(details or {})


@dataclass(frozen=True)
class KnobLimits:
    """旋钮上限与变化率（全部可配置，非法即拒，不做静默纠正）。

    Attributes:
        c_max: 基础层系数上限。
        global_c_max: 全局上限（任意层都不得越过）。
        gamma: 非线性指数。
        max_delta_per_min: 每分钟允许的最大旋钮变化。
        layer_c_max: 逐层更严的 `c_max`（只收紧，不放宽）。
        rate_limit_enabled: 是否启用变化率限制（关闭仅用于离线扫描）。
    """

    c_max: float = DEFAULT_C_MAX
    global_c_max: float = MAX_C_MAX
    gamma: float = DEFAULT_GAMMA
    max_delta_per_min: float = DEFAULT_MAX_DELTA_PER_MIN
    layer_c_max: Mapping[int, float] = field(default_factory=dict)
    rate_limit_enabled: bool = True

    def __post_init__(self) -> None:
        """逐项校验（`c_max` 超硬上限即拒，不就近截断）。"""
        object.__setattr__(self, "c_max", _validate_c_max(self.c_max, "c_max"))
        object.__setattr__(self, "global_c_max", _validate_c_max(self.global_c_max, "global_c_max"))
        gamma = _require_number(self.gamma, "gamma")
        if not MIN_GAMMA <= gamma <= MAX_GAMMA:
            raise KnobError(
                "gamma_invalid",
                f"gamma 必须落在 [{MIN_GAMMA}, {MAX_GAMMA}]，收到 {gamma}",
                details={"gamma": gamma},
            )
        object.__setattr__(self, "gamma", gamma)
        delta = _require_number(self.max_delta_per_min, "max_delta_per_min")
        if delta <= 0:
            raise KnobError(
                "knob_out_of_range",
                f"max_delta_per_min 必须大于 0，收到 {delta}",
                details={"field": "max_delta_per_min"},
            )
        object.__setattr__(self, "max_delta_per_min", delta)
        table: dict[int, float] = {}
        for layer, value in dict(self.layer_c_max or {}).items():
            table[int(layer)] = _validate_c_max(value, f"layer_c_max[{layer}]")
        object.__setattr__(self, "layer_c_max", table)
        object.__setattr__(self, "rate_limit_enabled", bool(self.rate_limit_enabled))

    def c_max_for(self, layer: int | None = None) -> float:
        """该层的生效 `c_max`：`min(基础, 全局, 层专属)`（层专属只能收紧）。"""
        ceiling = min(self.c_max, self.global_c_max)
        if layer is not None:
            ceiling = min(ceiling, self.layer_c_max.get(int(layer), ceiling))
        return float(ceiling)

    def to_dict(self) -> dict[str, Any]:
        """上限快照（API/UI 与审计用）。"""
        return {
            "c_max": self.c_max,
            "global_c_max": self.global_c_max,
            "gamma": self.gamma,
            "max_delta_per_min": self.max_delta_per_min,
            "layer_c_max": {str(layer): value for layer, value in sorted(self.layer_c_max.items())},
            "rate_limit_enabled": self.rate_limit_enabled,
        }


def coefficient(
    intensity: float,
    *,
    c_max: float = DEFAULT_C_MAX,
    gamma: float = DEFAULT_GAMMA,
) -> float:
    """纯函数：`c = c_max × knob^γ`（0 档恒 0；越界即拒）。

    Raises:
        KnobError: `knob_out_of_range` / `gamma_invalid` / `c_max_above_max`。
    """
    knob = _require_number(intensity, "emotion_intensity")
    if not 0.0 <= knob <= 1.0:
        raise KnobError(
            "knob_out_of_range",
            f"emotion_intensity 必须落在 [0, 1]，收到 {knob}",
            details={"emotion_intensity": knob},
        )
    exponent = _require_number(gamma, "gamma")
    if not MIN_GAMMA <= exponent <= MAX_GAMMA:
        raise KnobError(
            "gamma_invalid", f"gamma 必须落在 [{MIN_GAMMA}, {MAX_GAMMA}]，收到 {exponent}"
        )
    ceiling = _validate_c_max(c_max, "c_max")
    if knob <= 0.0:
        return 0.0
    return ceiling * (knob**exponent)


class IntensityKnob:
    """注入强度旋钮的 CX-O 侧状态机（纯逻辑，时间只来自 `clock` / `now`）。

    生命周期与语义：
    - `set(value)`：范围 + 变化率校验，通过则推进 `version` 并写审计；
    - `zero()`：一键理性，**立即**置 0 且绕过变化率限制（"归零立即 0"）；
    - `resolve(layer, mode)`：算出本轮 `c` 与 `inject` / `shadow`（不产生判定）；
    - `request_payload(...)`：产出受保护端点载荷（本批不发起 HTTP）。

    线程模型：单进程内单线程使用（T11 编排层串行调用）；不持锁、不做 I/O 缓存。
    """

    def __init__(
        self,
        *,
        limits: KnobLimits | None = None,
        intensity: float = DEFAULT_INTENSITY,
        zeroed: bool | None = None,
        mode: str = "enabled",
        layer: int | None = None,
        clock: Callable[[], float] | None = None,
        audit_path: str | Path | None = None,
        config_version: str = "",
    ) -> None:
        self._limits = limits if limits is not None else KnobLimits()
        value = _require_number(intensity, "emotion_intensity")
        if not 0.0 <= value <= 1.0:
            raise KnobError(
                "knob_out_of_range",
                f"emotion_intensity 必须落在 [0, 1]，收到 {value}",
                details={"emotion_intensity": value},
            )
        self._mode = _validate_mode(mode)
        self._layer = None if layer is None else int(layer)
        self._clock = clock or time.time
        self._audit_path = Path(audit_path) if audit_path else None
        self.config_version = str(config_version)
        self._intensity = float(value)
        self._zeroed = bool(value <= 0.0) if zeroed is None else bool(zeroed)
        self._version = 1
        self._changes = 0
        self._last_updated_at = self._clock()
        self._audit: list[dict[str, Any]] = []

    # ---------------------------------------------------------------- 只读
    @property
    def limits(self) -> KnobLimits:
        """当前上限集合（不可变）。"""
        return self._limits

    @property
    def emotion_intensity(self) -> float:
        """用户视角的旋钮值（0 = 理性，1 = 情绪化）。"""
        return self._intensity

    @property
    def zeroed(self) -> bool:
        """是否处于"一键理性"状态（归零后为 True，`set` 非 0 值即解除）。"""
        return self._zeroed

    @property
    def version(self) -> int:
        """旋钮版本（每次被接受的变更 +1，归零也 +1）。"""
        return self._version

    @property
    def mode(self) -> str:
        """生效档位（:data:`MODES`）。"""
        return self._mode

    @property
    def audit(self) -> list[dict[str, Any]]:
        """审计副本（只增不改）。"""
        return [dict(row) for row in self._audit]

    # ---------------------------------------------------------------- 变更
    def set(
        self,
        value: float,
        *,
        now: float | None = None,
        reason: str = "manual_set",
        force: bool = False,
        mode: str | None = None,
    ) -> dict[str, Any]:
        """设置旋钮值（范围 + 变化率校验；被拒时写审计并抛 :class:`KnobError`）。

        Args:
            value: 目标 `emotion_intensity`（[0,1]）。
            now: 显式时间（缺省用 `clock`）。
            reason: 审计原因（`manual_set` / `config_reload` / `api_put` 等）。
            force: 绕过变化率限制（只允许人工显式操作使用；范围与上限仍校验）。
            mode: 同步切换档位（缺省保持当前档位）。

        Returns:
            :meth:`snapshot` 形状的旋钮快照。

        Raises:
            KnobError: `knob_out_of_range` / `knob_rate_limited`。
        """
        stamp = self._now(now)
        target = _require_number(value, "emotion_intensity")
        if mode is not None:
            self._mode = _validate_mode(mode)
        if not 0.0 <= target <= 1.0:
            row = self._record(
                "knob_rejected",
                stamp,
                target=target,
                accepted=False,
                code="knob_out_of_range",
                reason=reason,
            )
            raise KnobError(
                "knob_out_of_range",
                f"emotion_intensity 必须落在 [0, 1]，收到 {target}",
                details={"emotion_intensity": target, "audit": row},
            )
        allowed = self._allowed_delta(stamp)
        delta = abs(target - self._intensity)
        limited = self._limits.rate_limit_enabled and self._changes > 0 and not force
        if limited and delta > allowed + 1e-12:
            row = self._record(
                "knob_rejected",
                stamp,
                target=target,
                accepted=False,
                code="knob_rate_limited",
                reason=reason,
                extra={"allowed_delta": round(allowed, 6), "requested_delta": round(delta, 6)},
            )
            raise KnobError(
                "knob_rate_limited",
                f"旋钮变化 {delta:.4f} 超过 {self._elapsed(stamp):.1f}s 内允许的 {allowed:.4f}"
                f"（max_delta_per_min={self._limits.max_delta_per_min}）",
                details={
                    "previous": self._intensity,
                    "requested": target,
                    "allowed_delta": allowed,
                    "elapsed_s": self._elapsed(stamp),
                    "audit": row,
                },
            )
        previous = self._intensity
        self._intensity = target
        if target > 0.0:
            # 非 0 值即解除"一键理性"锁定（归零只能由 `zero()` 显式重入）
            self._zeroed = False
        self._version += 1
        self._changes += 1
        self._last_updated_at = stamp
        self._record(
            "knob_set",
            stamp,
            target=target,
            accepted=True,
            code=None,
            reason=reason,
            extra={
                "previous": previous,
                "force": bool(force),
                "requested_delta": round(delta, 6),
                "allowed_delta": round(allowed, 6),
            },
        )
        return self.snapshot()

    def zero(self, *, now: float | None = None, reason: str = "manual_zero") -> dict[str, Any]:
        """一键归零（"归零立即 0"）：绕过变化率限制，下一轮 `resolve` 恒 `c=0`。"""
        stamp = self._now(now)
        previous = self._intensity
        self._intensity = 0.0
        self._zeroed = True
        self._version += 1
        self._changes += 1
        self._last_updated_at = stamp
        self._record(
            "knob_zero",
            stamp,
            target=0.0,
            accepted=True,
            code=None,
            reason=reason,
            extra={"previous": previous, "force": True},
        )
        return self.snapshot()

    # ---------------------------------------------------------------- 解析
    def resolve(
        self,
        *,
        layer: int | None = None,
        mode: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """算出本轮生效系数 `c` 与是否注入（纯读，不修改状态）。

        - `zeroed` 或 `emotion_intensity == 0` → `c = 0`（0 档不注入）；
        - `mode="shadow"` → `c` 照算，但 `inject=False`（只影响影子报告）；
        - `mode="observe"` / `"off"` → 同样 `inject=False`。
        """
        target_layer = layer if layer is not None else self._layer
        active_mode = self._mode if mode is None else _validate_mode(mode)
        ceiling = self._limits.c_max_for(target_layer)
        c = 0.0 if self._zeroed else coefficient(
            self._intensity, c_max=ceiling, gamma=self._limits.gamma
        )
        shadow = active_mode == "shadow"
        return {
            "emotion_intensity": self._intensity,
            "c": c,
            "c_max": self._limits.c_max,
            "c_max_effective": ceiling,
            "gamma": self._limits.gamma,
            "layer": target_layer,
            "mode": active_mode,
            "zeroed": self._zeroed,
            "shadow": shadow,
            "inject": bool(c > 0.0 and active_mode == "enabled" and not self._zeroed),
            "elapsed_s": round(self._elapsed(self._now(now)), 3),
            "knob_version": self._version,
            "knob_rule_version": KNOB_VERSION,
            "config_version": self.config_version,
        }

    def snapshot(self, *, layer: int | None = None, mode: str | None = None) -> dict[str, Any]:
        """旋钮快照（API/UI 用；不写盘、不含时刻字段）。"""
        resolved = self.resolve(layer=layer, mode=mode)
        return {
            "emotion_intensity": self._intensity,
            "zeroed": self._zeroed,
            "version": self._version,
            "changes": self._changes,
            "mode": resolved["mode"],
            "layer": resolved["layer"],
            "c": resolved["c"],
            "c_max": resolved["c_max"],
            "c_max_effective": resolved["c_max_effective"],
            "gamma": resolved["gamma"],
            "inject": resolved["inject"],
            "shadow": resolved["shadow"],
            "knob_version": KNOB_VERSION,
            "config_version": self.config_version,
            "limits": self._limits.to_dict(),
        }

    # ---------------------------------------------------------------- 端点载荷
    def request_payload(
        self,
        *,
        layer: int | None = None,
        mode: str | None = None,
        trace_id: str | None = None,
    ) -> dict[str, Any]:
        """受保护判定端点的载荷片段（本批只产出结构，不发起 HTTP）。

        结构与 CX-S `affect_decision.resolve_knob` 的入参映射逐键对应，
        使"CX-O 定旋钮、CX-S 算判定"可以直接拼接：

        - `knob`: 可直接作为 `decide(..., knob=payload["knob"])` 的入参；
        - `expected_c`: CX-O 侧算出的 `c`，供 CX-S 结果对拍（不一致即视为漂移）；
        - `inject` / `shadow`: 调用方是否应把该方向带进 execution artifact；
        - `protected: True` + `endpoint`: 端点路径（鉴权由 T7/T11 装配）。
        """
        resolved = self.resolve(layer=layer, mode=mode)
        return {
            "endpoint": DECISION_ENDPOINT,
            "protected": True,
            "trace_id": str(trace_id or ""),
            "config_version": self.config_version,
            "knob": {
                "emotion_intensity": resolved["emotion_intensity"],
                "c_max": self._limits.c_max,
                "global_c_max": self._limits.global_c_max,
                "gamma": resolved["gamma"],
                "layer": resolved["layer"],
                "mode": resolved["mode"],
                "zeroed": resolved["zeroed"],
            },
            "expected_c": resolved["c"],
            "inject": resolved["inject"],
            "shadow": resolved["shadow"],
            "knob_version": KNOB_VERSION,
        }

    # ---------------------------------------------------------------- 配置装配
    @classmethod
    def from_config(
        cls,
        config: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> "IntensityKnob":
        """由配置快照装配（`emotion_intensity` / `knob_*` / `intent_max_delta_per_min`）。

        Args:
            config: CX-O `motivation_v2` 配置片段。
            **kwargs: 透传给 :class:`IntensityKnob`（`clock` / `audit_path` / `layer` 等）。
        """
        cfg = dict(config or {})
        limits = KnobLimits(
            c_max=cfg.get("knob_c_max", cfg.get("c_max", DEFAULT_C_MAX)),
            global_c_max=cfg.get("knob_global_c_max", MAX_C_MAX),
            gamma=cfg.get("knob_gamma", DEFAULT_GAMMA),
            max_delta_per_min=cfg.get("intent_max_delta_per_min", DEFAULT_MAX_DELTA_PER_MIN),
            layer_c_max=cfg.get("knob_layer_c_max") or {},
            rate_limit_enabled=bool(cfg.get("knob_rate_limit_enabled", True)),
        )
        return cls(
            limits=limits,
            intensity=cfg.get("emotion_intensity", DEFAULT_INTENSITY),
            zeroed=cfg.get("emotion_intensity_zeroed"),
            mode=str(cfg.get("knob_mode") or "enabled"),
            config_version=str(cfg.get("config_version") or ""),
            **kwargs,
        )

    # ---------------------------------------------------------------- 内部
    def _now(self, now: float | None) -> float:
        """统一时间源（测试可注入 ``now`` 覆盖，不读 wall clock）。"""
        return self._clock() if now is None else float(now)

    def _elapsed(self, stamp: float) -> float:
        """距上次被接受变更的秒数（负值收拢为 0）。"""
        return max(0.0, float(stamp) - float(self._last_updated_at))

    def _allowed_delta(self, stamp: float) -> float:
        """本次允许的变化量：`max_delta_per_min × elapsed / 60`。"""
        return float(self._limits.max_delta_per_min) * self._elapsed(stamp) / 60.0

    def _record(
        self,
        event: str,
        stamp: float,
        *,
        target: float,
        accepted: bool,
        code: str | None,
        reason: str,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """写一行审计（`knob / c / config_version` 三项为 spec 强制字段）。"""
        ceiling = self._limits.c_max_for(self._layer)
        try:
            effective_c = 0.0 if self._zeroed else coefficient(
                float(target), c_max=ceiling, gamma=self._limits.gamma
            )
        except KnobError:
            effective_c = None
        row: dict[str, Any] = {
            "ts": round(float(stamp), 3),
            "event": str(event),
            "accepted": bool(accepted),
            "code": code,
            "reason": str(reason),
            "emotion_intensity": float(target),
            #: spec「旋钮状态进入 API/UI，记录 knob / c / config_version 审计」
            "knob": float(target),
            "c": effective_c,
            "c_max": self._limits.c_max,
            "gamma": self._limits.gamma,
            "layer": self._layer,
            "mode": self._mode,
            "zeroed": self._zeroed,
            "knob_version": self._version,
            "config_version": self.config_version,
        }
        if extra:
            row.update({key: value for key, value in extra.items()})
        self._audit.append(row)
        if self._audit_path is not None:
            self._audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self._audit_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        return row


# ====================================================================== 工具
def _require_number(value: Any, label: str) -> float:
    """取有限实数（`bool` / 非数值 / NaN / Inf 一律拒）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise KnobError(
            "knob_out_of_range", f"{label} 必须是数值，收到 {value!r}", details={"field": label}
        )
    number = float(value)
    if not math.isfinite(number):
        raise KnobError(
            "knob_out_of_range", f"{label} 必须是有限值，收到 {value!r}", details={"field": label}
        )
    return number


def _validate_c_max(value: Any, label: str) -> float:
    """`c_max` 校验：非负且不超过硬上限（超限即拒）。"""
    number = _require_number(value, label)
    if number < 0.0:
        raise KnobError(
            "knob_out_of_range", f"{label} 必须非负，收到 {number}", details={"field": label}
        )
    if number > MAX_C_MAX:
        raise KnobError(
            "c_max_above_max",
            f"{label}={number} 超过全局硬上限 {MAX_C_MAX}",
            details={"field": label, "value": number, "max": MAX_C_MAX},
        )
    return number


def _validate_mode(mode: str) -> str:
    """档位校验（非法即拒，不静默回落）。"""
    text = str(mode)
    if text not in MODES:
        raise KnobError(
            "knob_out_of_range",
            f"mode 必须是 {list(MODES)} 之一，收到 {text!r}",
            details={"mode": text},
        )
    return text


__all__ = [
    "DECISION_ENDPOINT",
    "DEFAULT_C_MAX",
    "DEFAULT_GAMMA",
    "DEFAULT_INTENSITY",
    "DEFAULT_MAX_DELTA_PER_MIN",
    "IntensityKnob",
    "KNOB_VERSION",
    "KnobError",
    "KnobLimits",
    "MAX_C_MAX",
    "MAX_GAMMA",
    "MIN_GAMMA",
    "MODES",
    "coefficient",
]
