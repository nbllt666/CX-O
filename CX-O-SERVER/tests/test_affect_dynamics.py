"""T6a 动机动力学核心测试：``server/autonomy/core/affect/dynamics.py``。

覆盖口径（对应任务 2) 的九项要求）：

| 组 | 覆盖 |
|---|---|
| deterministic | 同输入逐位相同、入参不被修改、批量 == 逐条、状态序列化往返 |
| bounds | 不越 ``[lo, hi]``、不在下界锁死、衰减收敛不震荡、单步增量截断 |
| linear_vs_nonlinear | 线性增长恒速 vs logistic 承载上限、exp 随水位衰减、tanh 耦合/冲量有界且小信号平滑 |
| logistic | 承载上限不被越过、单调逼近 |
| guard | NaN / Inf 事件与 NaN 状态值不污染、dt 非法拒绝 |
| config | 二十七类非法配置拒绝、两预设通过校验、预设切换生效、未知预设不静默回落 |
| purity | 源码不含 wall clock / 随机 / I/O 依赖 |

运行：``& 'c:\\CX-O\\py311\\Scripts\\python.exe' -m pytest -q tests/test_affect_dynamics.py``
"""

from __future__ import annotations

import inspect
import math

import pytest

import server.autonomy.core.affect.dynamics as dynamics_module
from server.autonomy.core.affect.dynamics import (
    CURVE_EXP,
    CURVE_LOGISTIC,
    MODE_TANH,
    PRESET_LINEAR,
    PRESET_NONLINEAR,
    DynamicsConfig,
    DynamicsConfigError,
    DynamicsState,
    NeedSpec,
    initial_state,
    resolve_preset,
    step,
    step_sequence,
    validate_config,
)
from server.autonomy.core.affect.models import NEED_IDS

EPS = 1e-12

#: 浮点比较容差（与 reducer 测试同口径）。
TOL = 1e-9


# ====================================================================== 构造助手
def make_spec(
    need_id: str = "curiosity",
    *,
    initial: float = 0.20,
    setpoint: float = 0.20,
    lo: float = 0.02,
    hi: float = 1.0,
    growth: float = 0.0,
    decay: float = 0.0,
    curve: str = "",
) -> NeedSpec:
    """构造单个 need 目录条目（默认零增零衰，便于隔离单项行为）。"""
    return NeedSpec(
        need_id=need_id,
        initial_value=initial,
        setpoint=setpoint,
        lo=lo,
        hi=hi,
        growth=growth,
        decay=decay,
        curve=curve,
    )


def make_config(needs: tuple[NeedSpec, ...] | None = None, **overrides: object) -> DynamicsConfig:
    """构造测试配置（默认单 need、零耦合、零冲量、线性模式）。"""
    base: dict[str, object] = {
        "config_version": "test-v1",
        "needs": needs if needs is not None else (make_spec(),),
        "coupling": {},
        "impulse": {},
        "coupling_mode": "linear",
        "impulse_mode": "linear",
        "growth_curve": "linear",
        "coupling_scale": 0.25,
        "impulse_scale": 0.5,
        "impulse_gain": 1.0,
        "logistic_k": 1.0,
        "capacity": 0.95,
        "max_abs_delta_per_step": 0.5,
    }
    base.update(overrides)
    return DynamicsConfig(**base)  # type: ignore[arg-type]


def run(state: DynamicsState, event, dt: float, config: DynamicsConfig, steps: int) -> DynamicsState:
    """重复推进 ``steps`` 次（保留逐步观测能力由调用方自行循环）。"""
    working = state
    for _ in range(steps):
        working = step(working, event, dt, config)
    return working


# ====================================================================== 预设与目录
def test_presets_pass_validation_and_cover_all_needs() -> None:
    """两预设均通过校验，need 目录与契约八值枚举逐一对应。"""
    assert validate_config(PRESET_LINEAR) is PRESET_LINEAR
    assert validate_config(PRESET_NONLINEAR) is PRESET_NONLINEAR
    assert tuple(spec.need_id for spec in PRESET_LINEAR.needs) == NEED_IDS
    assert tuple(spec.need_id for spec in PRESET_NONLINEAR.needs) == NEED_IDS
    assert resolve_preset("linear") is PRESET_LINEAR
    assert resolve_preset("nonlinear") is PRESET_NONLINEAR
    with pytest.raises(DynamicsConfigError):
        resolve_preset("cubic")


def test_preset_switch_changes_modes() -> None:
    """预设切换：线性预设全 linear，非线性预设置为 logistic + tanh。"""
    assert (PRESET_LINEAR.coupling_mode, PRESET_LINEAR.impulse_mode) == ("linear", "linear")
    assert (PRESET_NONLINEAR.coupling_mode, PRESET_NONLINEAR.impulse_mode) == (MODE_TANH, MODE_TANH)
    assert PRESET_LINEAR.growth_curve == "linear"
    assert PRESET_NONLINEAR.growth_curve == CURVE_LOGISTIC
    assert PRESET_LINEAR.config_version != PRESET_NONLINEAR.config_version


def test_initial_state_uses_catalog_defaults() -> None:
    """初值取自目录，``config_version`` 被记录，步序号从 0 起。"""
    state = initial_state(PRESET_LINEAR)
    assert state.config_version == PRESET_LINEAR.config_version
    assert state.step_index == 0
    assert state.value("safety") == pytest.approx(0.80)
    assert state.value("fatigue") == pytest.approx(0.02)
    assert state.value("curiosity") == pytest.approx(0.20)


# ====================================================================== 确定性
def test_step_is_pure_and_deterministic() -> None:
    """同一 ``(state, event, dt, config)`` 逐位相同，且不改入参状态。"""
    state = initial_state(PRESET_LINEAR)
    before = dict(state.needs)

    first = step(state, {"info_ingestion": 1.0, "activity": 0.5}, 0.25, PRESET_LINEAR)
    second = step(state, {"info_ingestion": 1.0, "activity": 0.5}, 0.25, PRESET_LINEAR)

    assert first.values == second.values
    assert dict(state.needs) == before
    assert first.step_index == 1 and second.step_index == 1
    assert first.config_version == PRESET_LINEAR.config_version


def test_step_sequence_equals_repeated_step() -> None:
    """批量推进与逐条推进结果完全一致（无隐藏跨步状态）。"""
    events: list[object] = [{"activity": 1.0}, None, "rest", {"task_success": 1.0}, {}]
    state = initial_state(PRESET_NONLINEAR)

    batched = step_sequence(state, events, 0.10, PRESET_NONLINEAR)
    looped = state
    for event in events:
        looped = step(looped, event, 0.10, PRESET_NONLINEAR)

    assert batched.to_dict() == looped.to_dict()
    assert batched.step_index == len(events)


def test_state_round_trip() -> None:
    """状态 ``to_dict`` / ``from_dict`` 往返不丢字段。"""
    state = initial_state(PRESET_LINEAR)
    moved = step(state, {"activity": 1.0}, 0.5, PRESET_LINEAR)
    restored = DynamicsState.from_dict(moved.to_dict())
    assert restored.values == moved.values
    assert restored.config_version == moved.config_version
    assert restored.step_index == moved.step_index


# ====================================================================== 边界
def test_values_stay_within_lo_hi() -> None:
    """极端冲量反复注入后仍不越 ``[lo, hi]``，且全部为有限值。"""
    for config in (PRESET_LINEAR, PRESET_NONLINEAR):
        state = initial_state(config)
        state = run(state, {"activity": 100.0, "threat": -100.0}, 1.0, config, 60)
        for spec in config.needs:
            value = state.value(spec.need_id)
            assert math.isfinite(value)
            assert spec.lo - EPS <= value <= spec.hi + EPS


def test_not_locked_at_lower_bound() -> None:
    """下界不锁死：贴住 ``lo`` 的 need 收到正向冲量仍能回升。"""
    config = make_config(impulse={"curiosity": {"activity": 0.15}})
    state = initial_state(config)
    assert state.value("curiosity") == pytest.approx(0.20)

    lowered = state
    for _ in range(20):
        lowered = step(lowered, {"activity": -10.0}, 0.0, config)
    assert lowered.value("curiosity") == pytest.approx(0.02)

    raised = step(lowered, {"activity": 1.0}, 0.0, config)
    assert raised.value("curiosity") > lowered.value("curiosity")
    assert raised.value("curiosity") == pytest.approx(0.02 + 0.15)


def test_decay_converges_without_oscillation() -> None:
    """纯衰减：单调收敛到设定点，无过冲、无往复。"""
    config = make_config(needs=(make_spec(initial=1.0, setpoint=0.20, decay=0.10),))
    state = initial_state(config)

    previous = state.value("curiosity")
    history: list[float] = [previous]
    for _ in range(5000):
        state = step(state, None, 0.01, config)
        current = state.value("curiosity")
        assert current <= previous + EPS, "衰减过程出现上升"
        assert current >= 0.20 - EPS, "衰减越过设定点（过冲）"
        history.append(current)
        previous = current

    assert history[-1] < history[0]
    assert history[-1] == pytest.approx(0.20, abs=0.01)


def test_single_step_delta_is_truncated_by_limit() -> None:
    """单步总增量被 ``max_abs_delta_per_step`` 截断（含冲量）。"""
    config = make_config(
        impulse={"curiosity": {"activity": 1.0}},
        max_abs_delta_per_step=0.10,
    )
    state = initial_state(config)
    moved = step(state, {"activity": 1.0}, 0.0, config)
    assert moved.value("curiosity") - state.value("curiosity") == pytest.approx(0.10)


def test_dt_is_in_hours() -> None:
    """``dt`` 以小时计：线性增长下 dt 翻倍则增量翻倍。"""
    config = make_config(needs=(make_spec(growth=0.05),))
    state = initial_state(config)

    one_hour = step(state, None, 1.0, config)
    two_hours = step(state, None, 2.0, config)

    assert one_hour.value("curiosity") - 0.20 == pytest.approx(0.05)
    assert two_hours.value("curiosity") - 0.20 == pytest.approx(0.10)


# ====================================================================== 线性 vs 非线性
def test_linear_growth_is_constant_and_reaches_hi() -> None:
    """线性增长恒速：持续 +0.5/h 最终撞上 ``hi``（无承载上限）。"""
    config = make_config(needs=(make_spec(growth=0.5),), max_abs_delta_per_step=1.0)
    state = initial_state(config)
    state = run(state, None, 0.01, config, 2000)
    assert state.value("curiosity") == pytest.approx(1.0)


def test_logistic_growth_respects_capacity() -> None:
    """logistic 增长：单调逼近 `capacity` 且**全程不越过**承载上限。"""
    config = make_config(
        needs=(make_spec(growth=0.5),),
        growth_curve=CURVE_LOGISTIC,
        capacity=0.60,
        max_abs_delta_per_step=1.0,
    )
    state = initial_state(config)

    previous = state.value("curiosity")
    peak = previous
    for _ in range(2000):
        state = step(state, None, 0.01, config)
        current = state.value("curiosity")
        assert current >= previous - EPS, "logistic 增长出现回落"
        assert current <= 0.60 + EPS, f"越过承载上限: {current}"
        previous = current
        peak = max(peak, current)

    assert 0.55 < peak <= 0.60 + TOL
    assert peak < 1.0


def test_exp_growth_shrinks_with_level() -> None:
    """exp 曲线：同向增长随水位抬升而衰减（与线性恒速形成对照）。"""
    needs = (make_spec(initial=0.20, growth=0.5),)
    exp_config = make_config(needs=needs, growth_curve=CURVE_EXP, capacity=0.60)
    linear_config = make_config(needs=needs)

    low = DynamicsState.from_values({"curiosity": 0.20})
    high = DynamicsState.from_values({"curiosity": 0.50})

    exp_low = step(low, None, 0.10, exp_config).value("curiosity") - 0.20
    exp_high = step(high, None, 0.10, exp_config).value("curiosity") - 0.50
    lin_low = step(low, None, 0.10, linear_config).value("curiosity") - 0.20
    lin_high = step(high, None, 0.10, linear_config).value("curiosity") - 0.50

    assert exp_high < exp_low, "exp 曲线未随水位衰减"
    assert lin_low == pytest.approx(lin_high), "线性曲线不应随水位变化"
    assert exp_low == pytest.approx(0.10 * 0.5 * math.exp(-0.20 / 0.60), abs=1e-12)


def test_per_need_curve_overrides_config_level() -> None:
    """need 级 ``curve`` 覆盖配置级 ``growth_curve``。"""
    needs = (make_spec(growth=0.5, curve=CURVE_LOGISTIC),)
    config = make_config(needs=needs, growth_curve="linear", capacity=0.40)
    state = run(initial_state(config), None, 0.01, config, 2000)
    assert state.value("curiosity") <= 0.40 + TOL


def _two_need_coupling_config(mode: str) -> DynamicsConfig:
    """构造「source 高位 → target 受激」的二 need 耦合配置。"""
    needs = (
        make_spec("curiosity", initial=0.50, setpoint=0.20),
        make_spec("social_need", initial=1.00, setpoint=0.20),
    )
    return make_config(
        needs=needs,
        coupling={"curiosity": {"social_need": 0.50}},
        coupling_mode=mode,
        coupling_scale=0.25,
        max_abs_delta_per_step=1.0,
    )


def test_tanh_coupling_is_bounded() -> None:
    """tanh 耦合有界：``|C_i| ≤ scale * Σ|W_ij|``，线性对照可远超该界。"""
    linear_config = _two_need_coupling_config("linear")
    tanh_config = _two_need_coupling_config(MODE_TANH)
    state = DynamicsState.from_values({"curiosity": 0.50, "social_need": 1.00})

    linear_delta = step(state, None, 1.0, linear_config).value("curiosity") - 0.50
    tanh_delta = step(state, None, 1.0, tanh_config).value("curiosity") - 0.50

    # 线性：W * Δs = 0.5 * (1.0 - 0.2)
    assert linear_delta == pytest.approx(0.40, abs=1e-12)
    # tanh：W * scale * tanh(Δs / scale)
    expected = 0.50 * 0.25 * math.tanh((1.00 - 0.20) / 0.25)
    assert tanh_delta == pytest.approx(expected, abs=1e-12)
    assert abs(tanh_delta) <= 0.50 * 0.25 + EPS
    assert abs(tanh_delta) < abs(linear_delta)


def test_coupling_is_zero_at_source_setpoint() -> None:
    """耦合按「相对设定点的偏差」计算：源 need 停在设定点时耦合恒为 0（两模式一致）。"""
    state = DynamicsState.from_values({"curiosity": 0.50, "social_need": 0.20})
    for mode in ("linear", MODE_TANH):
        config = _two_need_coupling_config(mode)
        moved = step(state, None, 1.0, config)
        assert moved.value("curiosity") == pytest.approx(0.50, abs=1e-12)


def test_tanh_impulse_saturates_at_gain_times_scale() -> None:
    """tanh 冲量有界：``|Imp_i| ≤ impulse_gain * impulse_scale``，线性无此界。"""
    needs = (make_spec(initial=0.0, lo=0.0, hi=1.0),)
    common = {
        "needs": needs,
        "impulse": {"curiosity": {"activity": 0.50}},
        "max_abs_delta_per_step": 10.0,
        "impulse_scale": 0.50,
        "impulse_gain": 1.0,
    }
    linear_config = make_config(**common)
    tanh_config = make_config(**common, impulse_mode=MODE_TANH)
    state = DynamicsState.from_values({"curiosity": 0.0})

    small_linear = step(state, {"activity": 0.6}, 0.0, linear_config).value("curiosity")
    small_tanh = step(state, {"activity": 0.6}, 0.0, tanh_config).value("curiosity")
    assert small_linear == pytest.approx(0.30)
    assert small_tanh == pytest.approx(0.50 * math.tanh(0.30 / 0.50))
    assert small_tanh < small_linear

    huge_linear = step(state, {"activity": 8.0}, 0.0, linear_config).value("curiosity")
    huge_tanh = step(state, {"activity": 8.0}, 0.0, tanh_config).value("curiosity")
    assert huge_linear == pytest.approx(1.0)  # 线性被 hi 收拢
    assert huge_tanh <= 1.0 * 0.50 + TOL
    assert huge_tanh < huge_linear


def test_tanh_matches_linear_for_small_signals() -> None:
    """小信号平滑性：|Δ| ≪ scale 时 tanh 与线性几乎重合。"""
    needs = (
        make_spec("curiosity", initial=0.50, setpoint=0.20),
        make_spec("social_need", initial=0.20 + 1e-4, setpoint=0.20),
    )
    base: dict[str, object] = {
        "needs": needs,
        "coupling": {"curiosity": {"social_need": 0.50}},
        "coupling_scale": 0.25,
        "max_abs_delta_per_step": 1.0,
    }
    state = DynamicsState.from_values({"curiosity": 0.50, "social_need": 0.20 + 1e-4})
    linear = step(state, None, 1.0, make_config(**base))
    tanh = step(state, None, 1.0, make_config(**base, coupling_mode=MODE_TANH))
    assert abs(tanh.value("curiosity") - linear.value("curiosity")) < 1e-9


def test_impulse_gain_knob() -> None:
    """注入强度旋钮：增益 0 关闭注入，增益线性等比缩放冲量。"""
    needs = (make_spec(initial=0.50),)
    common = {
        "needs": needs,
        "impulse": {"curiosity": {"activity": 0.50}},
    }
    state = DynamicsState.from_values({"curiosity": 0.50})
    delta = lambda gain: (  # noqa: E731 - 测试内联表达式更直观
        step(state, {"activity": 0.2}, 0.0, make_config(**common, impulse_gain=gain)).value("curiosity")
        - 0.50
    )

    assert delta(0.0) == pytest.approx(0.0, abs=EPS)
    assert delta(0.5) == pytest.approx(0.05)
    assert delta(1.0) == pytest.approx(0.10)
    assert delta(0.5) < delta(1.0)


def test_preset_switch_changes_trajectory() -> None:
    """预设切换在真实轨迹上可观测：同一状态与事件序列产出不同数值。"""
    events = ({"activity": 1.0}, {"info_ingestion": 1.0}, {"creation": 0.5}, None)
    state = initial_state(PRESET_LINEAR)

    linear = step_sequence(state, events, 0.25, PRESET_LINEAR)
    nonlinear = step_sequence(state, events, 0.25, PRESET_NONLINEAR)

    differing = [
        need_id
        for need_id in NEED_IDS
        if abs(linear.value(need_id) - nonlinear.value(need_id)) > 1e-9
    ]
    assert differing, "两预设轨迹完全一致，预设切换无效"
    assert linear.config_version != nonlinear.config_version
    for need_id in NEED_IDS:
        assert math.isfinite(nonlinear.value(need_id))


# ====================================================================== 数值保护
def test_nan_event_does_not_corrupt_state() -> None:
    """NaN 事件强度被 fail-closed 处理（贡献按 0），状态不被污染。"""
    for mode in ("linear", MODE_TANH):
        config = make_config(
            needs=(make_spec(initial=0.50),),
            impulse={"curiosity": {"activity": 0.50}},
            impulse_mode=mode,
        )
        state = DynamicsState.from_values({"curiosity": 0.50})
        moved = step(state, {"activity": float("nan")}, 0.0, config)
        assert moved.value("curiosity") == pytest.approx(0.50, abs=EPS)
        assert math.isfinite(moved.value("curiosity"))


def test_infinite_event_does_not_explode() -> None:
    """Inf 事件强度不导致爆炸或越界。"""
    config = make_config(
        needs=(make_spec(initial=0.50),),
        impulse={"curiosity": {"activity": 0.50}},
        impulse_mode=MODE_TANH,
    )
    state = DynamicsState.from_values({"curiosity": 0.50})
    moved = step(state, {"activity": float("inf")}, 0.0, config)
    assert math.isfinite(moved.value("curiosity"))
    assert 0.02 - EPS <= moved.value("curiosity") <= 1.0 + EPS


def test_non_numeric_event_value_is_zero_contribution() -> None:
    """非数值事件强度按 0 处理，不抛异常也不改写状态。"""
    config = make_config(
        needs=(make_spec(initial=0.50),),
        impulse={"curiosity": {"activity": 0.50}},
    )
    state = DynamicsState.from_values({"curiosity": 0.50})
    moved = step(state, {"activity": "boom"}, 0.0, config)  # type: ignore[dict-item]
    assert moved.value("curiosity") == pytest.approx(0.50, abs=EPS)


def test_non_finite_state_value_falls_back_to_initial() -> None:
    """状态里出现 NaN 时回退目录初值（不让 NaN 传播）。"""
    config = make_config(needs=(make_spec(initial=0.30),))
    state = DynamicsState.from_values({"curiosity": float("nan")})
    moved = step(state, None, 0.0, config)
    assert moved.value("curiosity") == pytest.approx(0.30)


def test_missing_need_is_filled_from_initial() -> None:
    """状态缺项按目录初值补齐（不静默留空）。"""
    state = step(DynamicsState(), None, 0.0, PRESET_LINEAR)
    for spec in PRESET_LINEAR.needs:
        assert state.value(spec.need_id) == pytest.approx(spec.initial_value)


@pytest.mark.parametrize("dt", [-0.1, float("inf"), float("nan"), "abc", None])
def test_invalid_dt_rejected(dt: object) -> None:
    """非法时间步长显式拒绝（不静默当 0）。"""
    with pytest.raises(ValueError):
        step(initial_state(PRESET_LINEAR), None, dt, PRESET_LINEAR)  # type: ignore[arg-type]


def test_zero_dt_applies_only_impulse() -> None:
    """``dt=0`` 只应用冲量，不含连续项。"""
    config = make_config(
        needs=(make_spec(initial=0.50, growth=0.5, decay=0.5),),
        impulse={"curiosity": {"activity": 0.10}},
    )
    state = DynamicsState.from_values({"curiosity": 0.50})
    moved = step(state, {"activity": 1.0}, 0.0, config)
    assert moved.value("curiosity") == pytest.approx(0.60)


# ====================================================================== 配置非法拒绝
BAD_CONFIG_CASES: list[tuple[str, dict[str, object]]] = [
    ("empty_version", {"config_version": "  "}),
    ("bad_coupling_mode", {"coupling_mode": "relu"}),
    ("bad_impulse_mode", {"impulse_mode": "sigmoid"}),
    ("bad_growth_curve", {"growth_curve": "cubic"}),
    ("zero_coupling_scale", {"coupling_scale": 0.0}),
    ("zero_impulse_scale", {"impulse_scale": 0.0}),
    ("zero_logistic_k", {"logistic_k": 0.0}),
    ("zero_capacity", {"capacity": 0.0}),
    ("negative_gain", {"impulse_gain": -0.1}),
    ("gain_too_large", {"impulse_gain": 100.0}),
    ("zero_delta_limit", {"max_abs_delta_per_step": 0.0}),
    ("delta_limit_too_large", {"max_abs_delta_per_step": 100.0}),
    ("empty_needs", {"needs": ()}),
    ("nan_growth", {"needs": (make_spec(growth=float("nan")),)}),
    ("negative_decay", {"needs": (make_spec(decay=-0.1),)}),
    ("growth_too_large", {"needs": (make_spec(growth=5.0),)}),
    ("bad_need_curve", {"needs": (make_spec(curve="sigmoid"),)}),
    ("lo_equals_hi", {"needs": (make_spec(lo=0.5, hi=0.5, setpoint=0.5, initial=0.5),)}),
    ("initial_out_of_range", {"needs": (make_spec(initial=1.5),)}),
    ("setpoint_below_lo", {"needs": (make_spec(setpoint=0.0),)}),
    ("coupling_weight_too_large", {"coupling": {"curiosity": {"curiosity": 5.0}}}),
    ("coupling_unknown_target", {"coupling": {"unknown": {"curiosity": 0.1}}}),
    ("coupling_unknown_source", {"coupling": {"curiosity": {"unknown": 0.1}}}),
    ("impulse_unknown_need", {"impulse": {"unknown": {"activity": 0.1}}}),
    ("impulse_empty_key", {"impulse": {"curiosity": {"": 0.1}}}),
    ("impulse_weight_too_large", {"impulse": {"curiosity": {"activity": 2.0}}}),
    ("logistic_capacity_above_hi", {"growth_curve": CURVE_LOGISTIC, "capacity": 1.5}),
    ("logistic_capacity_at_lo", {"growth_curve": CURVE_LOGISTIC, "capacity": 0.02}),
]


@pytest.mark.parametrize("label,overrides", BAD_CONFIG_CASES, ids=[c[0] for c in BAD_CONFIG_CASES])
def test_validate_config_rejects_illegal(label: str, overrides: dict[str, object]) -> None:
    """非法参数一律显式拒绝，不做静默 clamp。"""
    config = make_config(**overrides)
    with pytest.raises(DynamicsConfigError):
        validate_config(config)


def test_duplicate_need_id_rejected() -> None:
    """重复 need_id 被拒绝（目录不允许同 id 两份）。"""
    spec = make_spec()
    with pytest.raises(DynamicsConfigError):
        validate_config(make_config(needs=(spec, spec)))


def test_step_revalidates_config() -> None:
    """``step`` 入口自带配置校验（非法配置不会被静默推进）。"""
    config = make_config(coupling_mode="relu")
    with pytest.raises(DynamicsConfigError):
        step(initial_state(PRESET_LINEAR), None, 0.1, config)


# ====================================================================== 纯度
def test_no_wall_clock_or_randomness() -> None:
    """源码不含 wall clock / 随机 / I-O 依赖（纯度可静态复核）。"""
    source = inspect.getsource(dynamics_module)
    forbidden = ("import time", "import random", "from time", "from random", "time.time",
                 "datetime", "uuid", "monotonic", "open(", "requests", "socket")
    hits = [token for token in forbidden if token in source]
    assert hits == [], f"动力学核心出现非纯依赖: {hits}"
