"""T6a 动机动力学核心：``step(state, event, dt, config) -> state`` 纯函数。

本模块只承载「动机状态如何随时间与事件演化」这一层数学，不接 ``policy`` / ``manager``
（T6c 负责接线），也不产生任何 I/O、网络、wall clock、随机数或全局可变状态。

演化方程（逐 need，``dt`` 单位为**小时**，与 ``needs_catalog.md`` 的
``time_evolution_per_hour`` 同量纲）::

    n_i ← clamp( n_i + dt * ( g_i(n) − d_i * (n_i − s_i) + C_i(Δn) ) + Imp_i(event),
                 lo_i, hi_i )

    g_i(n)  增长项（growth），按 ``growth_curve`` 选 linear / exp / logistic
    d_i     回归速率（decay），把 n_i 拉回设定点 s_i
    C_i(Δn) 耦合项，Δn_j = n_j − s_j，按 ``coupling_mode`` 选 linear / tanh
    Imp_i   冲量项（事件注入），按 ``impulse_mode`` 选 linear / tanh，并乘
            ``impulse_gain``（注入强度旋钮）

非线性口径（可被单测断言的有界性）：

* ``coupling_mode="tanh"``：``C_i = Σ_j W_ij * scale_c * tanh(Δn_j / scale_c)``，
  故 ``|C_i| ≤ scale_c * Σ_j |W_ij|``；当 ``|Δn_j| ≪ scale_c`` 时退化为线性（平滑）。
* ``impulse_mode="tanh"``：``Imp_i = gain * scale_i * tanh(raw_i / scale_i)``，
  故 ``|Imp_i| ≤ gain * scale_i``；``raw_i = Σ_k I_ik * event_k``。
* ``growth_curve="logistic"``：``g_i = growth_i * logistic_k * max(0, 1 − n_i / capacity)``，
  承载上限为 ``capacity``，n_i 从下方单调逼近且不会越过它。

数值保护（fail-closed，逐层收拢）：非有限输入回退初值、非有限中间量按 0 处理、
单步总增量按 ``max_abs_delta_per_step`` 截断、结果按 ``[lo_i, hi_i]`` 收拢。

``config_version`` 随状态一起记录（``DynamicsState.config_version``），供审计与回放比对。
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

logger = logging.getLogger(__name__)

#: 本模块的规则版本（写入审计用；与配置的 ``config_version`` 正交）。
DYNAMICS_VERSION = "motivation-dynamics-v2.0.0-draft"

#: 增长曲线枚举。
CURVE_LINEAR = "linear"
CURVE_EXP = "exp"
CURVE_LOGISTIC = "logistic"
GROWTH_CURVES: tuple[str, ...] = (CURVE_LINEAR, CURVE_EXP, CURVE_LOGISTIC)

#: need 级 ``curve`` 取该值时继承配置级 ``growth_curve``（不另立一套默认曲线）。
CURVE_INHERIT = ""

#: 耦合 / 冲量的线性和非线性模式。
MODE_LINEAR = "linear"
MODE_TANH = "tanh"
NONLINEAR_MODES: tuple[str, ...] = (MODE_LINEAR, MODE_TANH)

#: need 取值范围硬边界（与 ``needsCatalog`` 的 unitInterval 同口径）。
MIN_NEED_VALUE = 0.0
MAX_NEED_VALUE = 1.0

#: 单个耦合 / 冲量系数的绝对值上界（防止配置写出不可控增益）。
MAX_ABS_WEIGHT = 1.0

#: 单步总增量截断上界（配置只能在此以内收紧，不能放宽）。
MAX_ABS_DELTA_PER_STEP = 10.0

#: 缩放因子下界（避免 tanh(x / 0) 与 exp(±inf)）。
MIN_SCALE = 1e-6


class DynamicsConfigError(ValueError):
    """动力学配置非法（``validate_config`` 唯一抛出类型，属调用方编程错误）。"""


# ====================================================================== 目录
@dataclass(frozen=True)
class NeedSpec:
    """单个 need 的动力学目录条目（数值真相源，禁止业务代码硬编码）。

    Attributes:
        need_id: need 标识，必须是八值枚举之一。
        initial_value: 初值，须落在 ``[lo, hi]``。
        setpoint: 回归设定点 ``s_i``，须落在 ``[lo, hi]``。
        lo: 取值下界。
        hi: 取值上界。
        growth: 增长速率 ``g_i``（每小时），可为负（如 ``creative_drive`` 的 -0.02）。
        decay: 回归速率 ``d_i``（每小时），必须非负。
        curve: 该 need 的增长曲线；``CURVE_INHERIT`` 表示继承配置级 ``growth_curve``。
    """

    need_id: str
    initial_value: float
    setpoint: float
    lo: float
    hi: float
    growth: float
    decay: float
    curve: str = CURVE_INHERIT


@dataclass(frozen=True)
class DynamicsConfig:
    """动力学配置：目录 + 耦合矩阵 W + 冲量矩阵 I + 非线性开关 + 数值保护。

    Attributes:
        config_version: 配置版本号，逐次写入状态（非空字符串）。
        needs: need 目录（有序，决定累积顺序与确定性）。
        coupling: 稀疏耦合矩阵 ``{目标 need: {源 need: W}}``，缺省视为 0。
        impulse: 稀疏冲量矩阵 ``{need: {事件键: I}}``，缺省视为 0。
        coupling_mode: ``linear`` / ``tanh``。
        impulse_mode: ``linear`` / ``tanh``。
        growth_curve: 配置级默认增长曲线（need 级 ``curve`` 非空时覆盖）。
        coupling_scale: tanh 耦合的饱和尺度。
        impulse_scale: tanh 冲量的饱和尺度。
        impulse_gain: 注入强度旋钮（对所有冲量等比缩放，0 表示关闭注入）。
        logistic_k: logistic 曲线的陡度系数。
        capacity: logistic 曲线承载上限。
        max_abs_delta_per_step: 单步总增量绝对值上限（数值保护）。
    """

    config_version: str
    needs: tuple[NeedSpec, ...]
    coupling: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    impulse: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    coupling_mode: str = MODE_LINEAR
    impulse_mode: str = MODE_LINEAR
    growth_curve: str = CURVE_LINEAR
    coupling_scale: float = 0.25
    impulse_scale: float = 0.5
    impulse_gain: float = 1.0
    logistic_k: float = 1.0
    capacity: float = 0.95
    max_abs_delta_per_step: float = 0.5

    def need_specs(self) -> dict[str, NeedSpec]:
        """返回 ``{need_id: NeedSpec}`` 只读视图（供耦合项查源 need 的设定点）。"""
        return {spec.need_id: spec for spec in self.needs}


# ====================================================================== 状态
@dataclass(frozen=True)
class DynamicsState:
    """动力学状态：``needs`` 值表 + 配置版本 + 步序号（不可变，``step`` 不就地修改）。"""

    needs: Mapping[str, float] = field(default_factory=dict)
    config_version: str = ""
    step_index: int = 0

    @property
    def values(self) -> dict[str, float]:
        """全部 need 的 ``value`` 副本（外部可安全持有）。"""
        return dict(self.needs)

    def value(self, need_id: str) -> float:
        """取单个 need 的值；未知 need 抛 ``KeyError``（不静默猜测）。"""
        return float(self.needs[need_id])

    def to_dict(self) -> dict[str, Any]:
        """导出持久化字典（needs 键排序，保证同状态同字节）。"""
        return {
            "config_version": self.config_version,
            "step_index": self.step_index,
            "needs": {need_id: float(self.needs[need_id]) for need_id in sorted(self.needs)},
        }

    @classmethod
    def from_values(
        cls,
        values: Mapping[str, float],
        *,
        config_version: str = "",
        step_index: int = 0,
    ) -> "DynamicsState":
        """由 ``{need_id: value}`` 构造状态。"""
        return cls(
            needs={str(need_id): float(value) for need_id, value in values.items()},
            config_version=config_version,
            step_index=step_index,
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "DynamicsState":
        """由 ``to_dict`` 的输出构造状态。"""
        return cls.from_values(
            data.get("needs") or {},
            config_version=str(data.get("config_version") or ""),
            step_index=int(data.get("step_index") or 0),
        )


def initial_state(config: DynamicsConfig) -> DynamicsState:
    """按目录初值构造未推进状态（``config_version`` 记录配置版本）。"""
    validate_config(config)
    return DynamicsState(
        needs={spec.need_id: _clamp(spec.initial_value, spec.lo, spec.hi) for spec in config.needs},
        config_version=config.config_version,
        step_index=0,
    )


# ====================================================================== 公共入口
def step(
    state: DynamicsState,
    event: Mapping[str, float] | str | None,
    dt: float,
    config: DynamicsConfig,
    *,
    hooks: "DynamicsHooks | None" = None,
    hook_log: list["HookOutcome"] | None = None,
) -> DynamicsState:
    """推进一步，返回新状态（纯函数：入参状态不被修改）。

    Args:
        state: 当前状态（缺失的 need 按目录初值补齐）。
        event: 事件冲量 ``{事件键: 强度}``；``str`` 表示单键强度 1.0；``None`` 表示无事件。
        dt: 时间步长（**小时**），必须为有限非负值。
        config: 动力学配置（本函数内先做 ``validate_config``）。
        hooks: 可选插件钩子容器（``None`` 表示不启用，行为与无钩子完全一致）。
        hook_log: 可选列表，逐条追加 ``HookOutcome``（显式出参，不引入隐藏状态）。

    Returns:
        推进后的 ``DynamicsState``；``step_index`` +1，``config_version`` 取 ``config`` 的值。

    Raises:
        DynamicsConfigError: 配置非法。
        ValueError: ``dt`` 非有限或为负。
    """
    validate_config(config)
    return _step_validated(state, event, dt, config, hooks=hooks, hook_log=hook_log)


def step_sequence(
    state: DynamicsState,
    events: Iterable[Mapping[str, float] | str | None],
    dt: float,
    config: DynamicsConfig,
    *,
    hooks: "DynamicsHooks | None" = None,
    hook_log: list["HookOutcome"] | None = None,
) -> DynamicsState:
    """批量推进：逐条事件等价于对同一 ``dt`` 重复调用 ``step``。"""
    validate_config(config)
    working = state
    for event in events:
        working = _step_validated(working, event, dt, config, hooks=hooks, hook_log=hook_log)
    return working


# ====================================================================== 校验
def validate_config(config: DynamicsConfig) -> DynamicsConfig:
    """逐项校验配置，非法即抛 ``DynamicsConfigError``（不做静默 clamp）。

    Returns:
        入参本身（便于链式使用；不复制、不修改）。

    Raises:
        DynamicsConfigError: 任一条目不合法。
    """
    if not isinstance(config, DynamicsConfig):
        raise DynamicsConfigError("config 必须是 DynamicsConfig")

    if not isinstance(config.config_version, str) or not config.config_version.strip():
        raise DynamicsConfigError("config_version 必须是非空字符串")

    if config.coupling_mode not in NONLINEAR_MODES:
        raise DynamicsConfigError(
            f"coupling_mode 必须是 {NONLINEAR_MODES} 之一，收到 {config.coupling_mode!r}"
        )
    if config.impulse_mode not in NONLINEAR_MODES:
        raise DynamicsConfigError(
            f"impulse_mode 必须是 {NONLINEAR_MODES} 之一，收到 {config.impulse_mode!r}"
        )
    if config.growth_curve not in GROWTH_CURVES:
        raise DynamicsConfigError(
            f"growth_curve 必须是 {GROWTH_CURVES} 之一，收到 {config.growth_curve!r}"
        )

    _require_positive(config.coupling_scale, "coupling_scale")
    _require_positive(config.impulse_scale, "impulse_scale")
    _require_positive(config.logistic_k, "logistic_k")
    _require_positive(config.capacity, "capacity")
    _require_in_range(config.impulse_gain, "impulse_gain", 0.0, 10.0)
    _require_in_range(
        config.max_abs_delta_per_step,
        "max_abs_delta_per_step",
        MIN_SCALE,
        MAX_ABS_DELTA_PER_STEP,
    )

    if not config.needs:
        raise DynamicsConfigError("needs 目录不能为空")

    specs: dict[str, NeedSpec] = {}
    for index, spec in enumerate(config.needs):
        if not isinstance(spec, NeedSpec):
            raise DynamicsConfigError(f"needs[{index}] 必须是 NeedSpec")
        label = f"needs[{index}]"
        if not isinstance(spec.need_id, str) or not spec.need_id.strip():
            raise DynamicsConfigError(f"{label}.need_id 必须是非空字符串")
        if spec.need_id in specs:
            raise DynamicsConfigError(f"{label}.need_id 重复: {spec.need_id!r}")
        for name in ("initial_value", "setpoint", "lo", "hi", "growth", "decay"):
            _require_finite(getattr(spec, name), f"{label}.{name}")
        _require_in_range(spec.lo, f"{label}.lo", MIN_NEED_VALUE, MAX_NEED_VALUE)
        _require_in_range(spec.hi, f"{label}.hi", MIN_NEED_VALUE, MAX_NEED_VALUE)
        if not spec.lo < spec.hi:
            raise DynamicsConfigError(f"{label} 要求 lo < hi，收到 lo={spec.lo}, hi={spec.hi}")
        _require_in_range(spec.initial_value, f"{label}.initial_value", spec.lo, spec.hi)
        _require_in_range(spec.setpoint, f"{label}.setpoint", spec.lo, spec.hi)
        if spec.decay < 0:
            raise DynamicsConfigError(f"{label}.decay 必须非负，收到 {spec.decay}")
        _require_in_range(spec.growth, f"{label}.growth", -1.0, 1.0)
        if spec.curve and spec.curve not in GROWTH_CURVES:
            raise DynamicsConfigError(
                f"{label}.curve 必须是 {GROWTH_CURVES} 之一或空串（继承），收到 {spec.curve!r}"
            )
        if _resolved_curve(spec, config) == CURVE_LOGISTIC:
            _require_in_range(
                config.capacity,
                f"capacity(logistic need {spec.need_id})",
                spec.lo,
                spec.hi,
            )
            if not spec.lo < config.capacity:
                raise DynamicsConfigError(
                    f"logistic 承载上限必须大于 {spec.need_id} 的 lo，"
                    f"收到 capacity={config.capacity}, lo={spec.lo}"
                )
        specs[spec.need_id] = spec

    for need_id, row in config.coupling.items():
        if need_id not in specs:
            raise DynamicsConfigError(f"coupling 的目标 need 未知: {need_id!r}")
        if not isinstance(row, Mapping):
            raise DynamicsConfigError(f"coupling[{need_id}] 必须是映射")
        for source_id, weight in row.items():
            if source_id not in specs:
                raise DynamicsConfigError(
                    f"coupling[{need_id}] 的源 need 未知: {source_id!r}"
                )
            _require_finite(weight, f"coupling[{need_id}][{source_id}]")
            _require_in_range(
                weight, f"coupling[{need_id}][{source_id}]", -MAX_ABS_WEIGHT, MAX_ABS_WEIGHT
            )

    for need_id, row in config.impulse.items():
        if need_id not in specs:
            raise DynamicsConfigError(f"impulse 的目标 need 未知: {need_id!r}")
        if not isinstance(row, Mapping):
            raise DynamicsConfigError(f"impulse[{need_id}] 必须是映射")
        for event_key, weight in row.items():
            if not isinstance(event_key, str) or not event_key.strip():
                raise DynamicsConfigError(
                    f"impulse[{need_id}] 的事件键必须是非空字符串，收到 {event_key!r}"
                )
            _require_finite(weight, f"impulse[{need_id}][{event_key}]")
            _require_in_range(
                weight, f"impulse[{need_id}][{event_key}]", -MAX_ABS_WEIGHT, MAX_ABS_WEIGHT
            )

    return config


# ====================================================================== 预设
#: 八维 needs 目录参数（``needs_catalog.md`` draft-v1 的初值/上下限与时间演化速率）。
_PRESET_NEEDS: tuple[NeedSpec, ...] = (
    NeedSpec("curiosity", 0.20, 0.20, 0.02, 1.0, growth=0.05, decay=0.08),
    NeedSpec("social_need", 0.20, 0.20, 0.02, 1.0, growth=0.04, decay=0.08),
    NeedSpec("creative_drive", 0.20, 0.20, 0.02, 1.0, growth=-0.02, decay=0.08),
    NeedSpec("fatigue", 0.02, 0.02, 0.02, 1.0, growth=-0.10, decay=0.10),
    NeedSpec("belonging", 0.20, 0.20, 0.02, 1.0, growth=0.01, decay=0.06),
    NeedSpec("competence", 0.20, 0.20, 0.02, 1.0, growth=0.00, decay=0.05),
    NeedSpec("autonomy", 0.20, 0.20, 0.02, 1.0, growth=0.00, decay=0.05),
    NeedSpec("safety", 0.80, 0.80, 0.02, 1.0, growth=0.00, decay=0.04),
)

#: 稀疏耦合矩阵：行=受影响 need，列=源 need，值=W（缺省 0）。
_PRESET_COUPLING: Mapping[str, Mapping[str, float]] = {
    "curiosity": {"creative_drive": 0.12, "safety": -0.08},
    "social_need": {"belonging": 0.10, "fatigue": -0.06},
    "creative_drive": {"curiosity": 0.10, "competence": 0.05},
    "fatigue": {"social_need": 0.10, "competence": 0.04},
    "belonging": {"social_need": 0.10},
    "competence": {"autonomy": 0.06, "fatigue": -0.05},
    "autonomy": {"competence": 0.05},
    "safety": {"fatigue": -0.05, "curiosity": 0.02},
}

#: 稀疏冲量矩阵：行=need，列=事件键，值=I（缺省 0）。
_PRESET_IMPULSE: Mapping[str, Mapping[str, float]] = {
    "curiosity": {"info_ingestion": -0.30, "novelty": -0.10},
    "social_need": {"social_interaction": -0.30},
    "creative_drive": {"creation": -0.50, "material": 0.10},
    "fatigue": {"activity": 0.15, "rest": -0.15},
    "belonging": {"social_interaction": -0.20, "replied": -0.10},
    "competence": {"task_success": 0.05, "task_failure": -0.02},
    "autonomy": {"user_authorized": 0.03},
    "safety": {"threat": -0.20, "recover": 0.10},
}

#: 线性预设：全部 ``linear`` 曲线 / 耦合 / 冲量（可解析求解，便于对拍）。
PRESET_LINEAR = DynamicsConfig(
    config_version="motivation-dynamics-v2.0.0-draft-linear",
    needs=_PRESET_NEEDS,
    coupling=_PRESET_COUPLING,
    impulse=_PRESET_IMPULSE,
    coupling_mode=MODE_LINEAR,
    impulse_mode=MODE_LINEAR,
    growth_curve=CURVE_LINEAR,
    coupling_scale=0.25,
    impulse_scale=0.5,
    impulse_gain=1.0,
    logistic_k=1.0,
    capacity=0.90,
    max_abs_delta_per_step=0.5,
)

#: 非线性预设：logistic 增长（承载上限 0.90）+ tanh 耦合 + tanh 冲量。
PRESET_NONLINEAR = DynamicsConfig(
    config_version="motivation-dynamics-v2.0.0-draft-nonlinear",
    needs=_PRESET_NEEDS,
    coupling=_PRESET_COUPLING,
    impulse=_PRESET_IMPULSE,
    coupling_mode=MODE_TANH,
    impulse_mode=MODE_TANH,
    growth_curve=CURVE_LOGISTIC,
    coupling_scale=0.25,
    impulse_scale=0.5,
    impulse_gain=1.0,
    logistic_k=1.0,
    capacity=0.90,
    max_abs_delta_per_step=0.5,
)

#: 预设注册表（按名称切换，供配置面绑定）。
PRESETS: Mapping[str, DynamicsConfig] = {
    "linear": PRESET_LINEAR,
    "nonlinear": PRESET_NONLINEAR,
}


def resolve_preset(name: str) -> DynamicsConfig:
    """按名称取预设；未知名称抛 ``DynamicsConfigError``（不静默回落）。"""
    try:
        return PRESETS[name]
    except KeyError as exc:
        raise DynamicsConfigError(
            f"未知预设 {name!r}，可选 {tuple(PRESETS)}"
        ) from exc


# ====================================================================== 内部实现
def _step_validated(
    state: DynamicsState,
    event: Mapping[str, float] | str | None,
    dt: float,
    config: DynamicsConfig,
    *,
    hooks: "DynamicsHooks | None" = None,
    hook_log: list["HookOutcome"] | None = None,
) -> DynamicsState:
    """已通过配置校验后的单步推进（不重复校验配置）。"""
    _require_dt(dt)
    specs = config.need_specs()
    values = _resolve_values(state, specs)
    signals = _normalize_event(event)
    impulses = _impulse_deltas(signals, specs, config)
    decays = {spec.need_id: float(spec.decay) for spec in config.needs}
    if hooks is not None:
        impulses, decays = _apply_dynamics_hooks(
            hooks, state, values, signals, dt, config, impulses, decays, hook_log
        )
    limit = float(config.max_abs_delta_per_step)

    updated: dict[str, float] = dict(values)
    for spec in config.needs:
        current = values[spec.need_id]
        growth = _growth_term(spec, current, config)
        restoring = decays.get(spec.need_id, float(spec.decay)) * (current - spec.setpoint)
        coupling = _coupling_term(spec, values, specs, config)

        drift = dt * (growth - restoring + coupling)
        if not math.isfinite(drift):
            drift = 0.0
        delta = drift + impulses.get(spec.need_id, 0.0)
        if not math.isfinite(delta):
            delta = 0.0
        delta = _clamp(delta, -limit, limit)

        target = current + delta
        if not math.isfinite(target):
            target = current
        updated[spec.need_id] = _clamp(target, spec.lo, spec.hi)

    return DynamicsState(
        needs=updated,
        config_version=config.config_version,
        step_index=_safe_step_index(state) + 1,
    )


def _resolve_values(state: DynamicsState, specs: Mapping[str, NeedSpec]) -> dict[str, float]:
    """把入参状态收敛为目录覆盖的完整值表：缺失取初值，非有限值回退初值。"""
    source: Mapping[str, Any] = state.needs if isinstance(state, DynamicsState) else state
    values: dict[str, float] = {}
    for need_id, raw in source.items():
        try:
            candidate = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(candidate):
            values[str(need_id)] = candidate
    for need_id, spec in specs.items():
        current = values.get(need_id)
        if current is None:
            values[need_id] = _clamp(spec.initial_value, spec.lo, spec.hi)
        else:
            values[need_id] = _clamp(current, spec.lo, spec.hi)
    return values


def _growth_term(spec: NeedSpec, value: float, config: DynamicsConfig) -> float:
    """增长项 ``g_i(n)``：按（need 级覆盖或配置级的）曲线求值。"""
    curve = _resolved_curve(spec, config)
    if curve == CURVE_LINEAR:
        return float(spec.growth)
    if curve == CURVE_EXP:
        return float(spec.growth) * math.exp(-value / config.capacity)
    if curve == CURVE_LOGISTIC:
        room = 1.0 - value / config.capacity
        return float(spec.growth) * float(config.logistic_k) * max(0.0, room)
    raise DynamicsConfigError(f"未知增长曲线 {curve!r}")


def _coupling_term(
    spec: NeedSpec,
    values: Mapping[str, float],
    specs: Mapping[str, NeedSpec],
    config: DynamicsConfig,
) -> float:
    """耦合项 ``C_i(Δn)``：linear 直通偏差，tanh 按 ``coupling_scale`` 饱和。"""
    row = config.coupling.get(spec.need_id) or {}
    total = 0.0
    scale = float(config.coupling_scale)
    for source_id in sorted(row):
        weight = float(row[source_id])
        deviation = values[source_id] - specs[source_id].setpoint
        if config.coupling_mode == MODE_LINEAR:
            total += weight * deviation
        else:
            total += weight * scale * math.tanh(deviation / scale)
    return total if math.isfinite(total) else 0.0


def _impulse_deltas(
    signals: Mapping[str, float],
    specs: Mapping[str, NeedSpec],
    config: DynamicsConfig,
) -> dict[str, float]:
    """冲量项 ``Imp_i(event)``：linear 直通，tanh 按 ``impulse_scale`` 饱和后乘增益。"""
    scale = float(config.impulse_scale)
    gain = float(config.impulse_gain)
    result: dict[str, float] = {}
    for need_id in specs:
        row = config.impulse.get(need_id)
        if not row:
            continue
        raw = 0.0
        for event_key in sorted(row):
            if event_key in signals:
                raw += float(row[event_key]) * signals[event_key]
        if config.impulse_mode == MODE_LINEAR:
            value = gain * raw
        else:
            value = gain * scale * math.tanh(raw / scale)
        result[need_id] = value if math.isfinite(value) else 0.0
    return result


def _normalize_event(event: Mapping[str, float] | str | None) -> dict[str, float]:
    """把事件归一为 ``{键: 强度}``；非数值强度记为 NaN 交由上游 fail-closed 处理。"""
    if event is None:
        return {}
    if isinstance(event, str):
        return {event: 1.0}
    if not isinstance(event, Mapping):
        raise ValueError(f"event 必须是映射 / 字符串 / None，收到 {type(event).__name__}")
    signals: dict[str, float] = {}
    for key, raw in event.items():
        try:
            signals[str(key)] = float(raw)
        except (TypeError, ValueError):
            signals[str(key)] = float("nan")
    return signals


def _resolved_curve(spec: NeedSpec, config: DynamicsConfig) -> str:
    """解析 need 的生效曲线：need 级非空则覆盖，否则继承配置级。"""
    return spec.curve or config.growth_curve


def _require_dt(dt: float) -> None:
    """``dt`` 必须是有限非负值（小时）。"""
    try:
        value = float(dt)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"dt 必须是数值，收到 {dt!r}") from exc
    if not math.isfinite(value):
        raise ValueError(f"dt 必须是有限值，收到 {dt!r}")
    if value < 0:
        raise ValueError(f"dt 必须非负，收到 {dt!r}")


def _safe_step_index(state: DynamicsState) -> int:
    """取步序号；非整型/负数一律按 0 处理（数值保护）。"""
    try:
        index = int(getattr(state, "step_index", 0))
    except (TypeError, ValueError):
        return 0
    return max(0, index)


def _require_finite(value: Any, label: str) -> None:
    """要求为有限实数。"""
    try:
        candidate = float(value)
    except (TypeError, ValueError) as exc:
        raise DynamicsConfigError(f"{label} 必须是数值，收到 {value!r}") from exc
    if not math.isfinite(candidate):
        raise DynamicsConfigError(f"{label} 必须是有限值，收到 {value!r}")


def _require_positive(value: Any, label: str) -> None:
    """要求为有限正数。"""
    _require_finite(value, label)
    if float(value) <= 0:
        raise DynamicsConfigError(f"{label} 必须大于 0，收到 {value!r}")


def _require_in_range(value: Any, label: str, lo: float, hi: float) -> None:
    """要求为有限实数且落在闭区间 ``[lo, hi]``。"""
    _require_finite(value, label)
    candidate = float(value)
    if candidate < lo or candidate > hi:
        raise DynamicsConfigError(f"{label} 必须落在 [{lo}, {hi}]，收到 {candidate}")


def _clamp(value: float, lo: float, hi: float) -> float:
    """统一收拢到 ``[lo, hi]``。"""
    return max(float(lo), min(float(hi), float(value)))


# ====================================================================== 插件钩子
#: 冲量阶段钩子：返回 ``{need_id: 冲量}``，按键覆盖默认冲量。
HOOK_EVENT_IMPULSE = "on_event_impulse"
#: 衰减阶段钩子：返回 ``{need_id: 衰减速率}``（非负），按键覆盖默认衰减。
HOOK_DECAY = "on_decay"
#: 情绪映射钩子（预留，T6c 使用）：不参与 ``step``。
HOOK_EMOTION_MAP = "on_emotion_map"
#: 合法钩子阶段集合。
HOOK_STAGES: tuple[str, ...] = (HOOK_EVENT_IMPULSE, HOOK_DECAY, HOOK_EMOTION_MAP)


@dataclass(frozen=True)
class HookContext:
    """钩子入参（只读）：当前阶段、状态、事件、时间步与默认计算结果。

    Attributes:
        stage: 阶段名（``HOOK_STAGES`` 之一）。
        state: 本步入参状态。
        values: 本步收敛后的 need 值表（已按目录补齐）。
        event: 归一后的 ``{事件键: 强度}``。
        dt: 本步时间步长（小时）。
        config: 本步生效的动力学配置。
        default: 未接钩子时该项的默认结果（冲量表 / 衰减表）。
    """

    stage: str
    state: DynamicsState
    values: Mapping[str, float]
    event: Mapping[str, float]
    dt: float
    config: DynamicsConfig
    default: Mapping[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class HookOutcome:
    """单个钩子的执行结果（成功覆盖或异常回退），供审计与测试断言。"""

    stage: str
    hook_name: str
    applied: bool
    fallback: bool
    error: str = ""
    need_ids: tuple[str, ...] = ()


class DynamicsHooks:
    """按阶段注册的动力学插件钩子容器（实例级状态，无模块级可变全局）。

    阶段语义：

    * ``on_event_impulse``：返回 ``{need_id: 冲量}``，按键覆盖默认冲量；
    * ``on_decay``：返回 ``{need_id: 衰减速率}``（非负），按键覆盖默认衰减；
    * ``on_emotion_map``：预留（T6c 情绪映射），不参与 ``step``。

    约束：

    * 同名钩子重复注册时**后者覆盖前者**（保留原顺序位）；
    * 不同名钩子按注册顺序执行，同一 need 键后执行者覆盖先执行者；
    * 任一钩子抛异常或返回非法结构时，**该钩子整体丢弃**（回退默认），
      记录 ``HookOutcome(fallback=True)`` 并写 warning 日志，不阻断主循环。
    """

    def __init__(self) -> None:
        self._stage_hooks: dict[str, list[tuple[str, Callable[..., Any]]]] = {
            stage: [] for stage in HOOK_STAGES
        }

    def register(self, stage: str, func: Callable[..., Any], *, name: str = "") -> str:
        """注册钩子并返回其生效名；阶段非法 / 不可调用时抛 ``DynamicsConfigError``。"""
        if stage not in HOOK_STAGES:
            raise DynamicsConfigError(f"未知钩子阶段 {stage!r}，可选 {HOOK_STAGES}")
        if not callable(func):
            raise DynamicsConfigError(f"钩子 {stage} 的注册对象必须可调用，收到 {type(func).__name__}")
        hook_name = name or getattr(func, "__name__", "") or "hook"
        entries = self._stage_hooks[stage]
        for index, (existing, _) in enumerate(entries):
            if existing == hook_name:
                entries[index] = (hook_name, func)
                return hook_name
        entries.append((hook_name, func))
        return hook_name

    def unregister(self, stage: str, name: str) -> bool:
        """按名称注销钩子；未命中返回 ``False``（不抛异常）。"""
        entries = self._stage_hooks.get(stage) or []
        for index, (existing, _) in enumerate(entries):
            if existing == name:
                entries.pop(index)
                return True
        return False

    def clear(self, stage: str | None = None) -> None:
        """清空某阶段（``stage=None`` 清空全部）的钩子。"""
        stages = HOOK_STAGES if stage is None else (stage,)
        for item in stages:
            if item in self._stage_hooks:
                self._stage_hooks[item].clear()

    def names(self, stage: str) -> tuple[str, ...]:
        """返回某阶段已注册钩子名（按执行顺序）。"""
        return tuple(name for name, _ in self._stage_hooks.get(stage) or ())

    def has(self, stage: str) -> bool:
        """某阶段是否注册了钩子。"""
        return bool(self._stage_hooks.get(stage))

    def run(
        self,
        stage: str,
        context: HookContext,
        records: list[HookOutcome] | None = None,
    ) -> dict[str, Any]:
        """执行某阶段全部钩子并合并结果；异常 / 非法返回一律回退默认。"""
        merged: dict[str, Any] = {}
        for hook_name, func in list(self._stage_hooks.get(stage) or ()):
            try:
                result = func(context)
            except Exception as exc:  # noqa: BLE001 - 插件边界必须兜底，不阻断主循环
                self._record(
                    stage,
                    hook_name,
                    records,
                    applied=False,
                    fallback=True,
                    error=f"{type(exc).__name__}: {exc}",
                )
                continue
            if result is None:
                continue
            try:
                normalized = self._normalize_result(stage, result, context)
            except DynamicsConfigError as exc:
                self._record(
                    stage,
                    hook_name,
                    records,
                    applied=False,
                    fallback=True,
                    error=str(exc),
                )
                continue
            merged.update(normalized)
            self._record(
                stage,
                hook_name,
                records,
                applied=True,
                fallback=False,
                need_ids=tuple(sorted(normalized)),
            )
        return merged

    def apply_emotion_map(
        self,
        context: HookContext,
        records: list[HookOutcome] | None = None,
    ) -> dict[str, Any]:
        """执行预留的 ``on_emotion_map`` 阶段（T6c 接线前仅返回钩子合并结果）。"""
        return self.run(HOOK_EMOTION_MAP, context, records)

    def _normalize_result(
        self,
        stage: str,
        result: Any,
        context: HookContext,
    ) -> dict[str, Any]:
        """校验钩子返回值：阶段内只接受映射，键必须是本步已存在的 need。"""
        if not isinstance(result, Mapping):
            raise DynamicsConfigError(
                f"{stage} 钩子必须返回映射或 None，收到 {type(result).__name__}"
            )
        normalized: dict[str, Any] = {}
        for key, raw in result.items():
            need_id = str(key)
            if need_id not in context.values:
                raise DynamicsConfigError(f"{stage} 钩子返回未知 need {need_id!r}")
            if stage == HOOK_EMOTION_MAP:
                normalized[need_id] = raw
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError) as exc:
                raise DynamicsConfigError(
                    f"{stage} 钩子返回的 {need_id} 不是数值: {raw!r}"
                ) from exc
            if not math.isfinite(value):
                raise DynamicsConfigError(f"{stage} 钩子返回的 {need_id} 非有限值: {raw!r}")
            if stage == HOOK_DECAY and value < 0:
                raise DynamicsConfigError(f"{stage} 钩子返回的 {need_id} 衰减速率必须非负: {value}")
            normalized[need_id] = value
        return normalized

    def _record(
        self,
        stage: str,
        hook_name: str,
        records: list[HookOutcome] | None,
        *,
        applied: bool,
        fallback: bool,
        error: str = "",
        need_ids: tuple[str, ...] = (),
    ) -> None:
        """写入钩子结果记录；异常回退同时写 warning 日志（不抛出）。"""
        outcome = HookOutcome(
            stage=stage,
            hook_name=hook_name,
            applied=applied,
            fallback=fallback,
            error=error,
            need_ids=need_ids,
        )
        if records is not None:
            records.append(outcome)
        if fallback:
            logger.warning(
                "动力学钩子回退默认 stage=%s hook=%s error=%s", stage, hook_name, error
            )


def _apply_dynamics_hooks(
    hooks: DynamicsHooks,
    state: DynamicsState,
    values: Mapping[str, float],
    signals: Mapping[str, float],
    dt: float,
    config: DynamicsConfig,
    impulses: Mapping[str, float],
    decays: Mapping[str, float],
    hook_log: list[HookOutcome] | None,
) -> tuple[dict[str, float], dict[str, float]]:
    """按阶段套用钩子覆盖：先冲量、后衰减（各自独立回退）。"""
    merged_impulses = dict(impulses)
    merged_decays = dict(decays)
    if hooks.has(HOOK_EVENT_IMPULSE):
        context = HookContext(
            stage=HOOK_EVENT_IMPULSE,
            state=state,
            values=values,
            event=signals,
            dt=float(dt),
            config=config,
            default=dict(impulses),
        )
        merged_impulses.update(hooks.run(HOOK_EVENT_IMPULSE, context, hook_log))
    if hooks.has(HOOK_DECAY):
        context = HookContext(
            stage=HOOK_DECAY,
            state=state,
            values=values,
            event=signals,
            dt=float(dt),
            config=config,
            default=dict(decays),
        )
        merged_decays.update(hooks.run(HOOK_DECAY, context, hook_log))
    return merged_impulses, merged_decays


__all__ = [
    "CURVE_EXP",
    "CURVE_INHERIT",
    "CURVE_LINEAR",
    "CURVE_LOGISTIC",
    "DYNAMICS_VERSION",
    "DynamicsConfig",
    "DynamicsConfigError",
    "DynamicsHooks",
    "DynamicsState",
    "GROWTH_CURVES",
    "HOOK_DECAY",
    "HOOK_EMOTION_MAP",
    "HOOK_EVENT_IMPULSE",
    "HOOK_STAGES",
    "HookContext",
    "HookOutcome",
    "MODE_LINEAR",
    "MODE_TANH",
    "NONLINEAR_MODES",
    "NeedSpec",
    "PRESETS",
    "PRESET_LINEAR",
    "PRESET_NONLINEAR",
    "initial_state",
    "resolve_preset",
    "step",
    "step_sequence",
    "validate_config",
]
