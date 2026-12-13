"""T6b 动力学插件钩子注册表：只在声明阶段生效、异常回退默认、不阻断主循环。

对应 spec「可自定义动机动力学模型」的**插件钩子**要求与「插件可扩展」场景：

* 三个阶段：``on_event_impulse``（覆盖冲量）、``on_decay``（覆盖衰减速率）、
  ``on_emotion_map``（情绪映射，T6c 消费）；
* 钩子**只能修改自己声明的输出**：返回 ``{need_id: 数值}`` 覆盖对应键，返回 ``None``
  表示不参与；返回值不是映射、键不在本步 need 集合、数值非有限、衰减为负，一律整体丢弃；
* 钩子**不得修改 state 结构**：入参 ``values`` / ``event`` / ``default`` 以只读映射
  （``MappingProxyType``）传入，``DynamicsState`` 本身是 frozen dataclass；钩子越权修改
  会被拦下并记 ``plugin_error``，主循环拿到的是默认值而非被污染的中间态；
* **异常回退**：任一钩子抛异常、返回非法结构或越权修改时，只丢弃该钩子（回退默认）、
  记录 ``plugin_error`` 与 warning 日志，**不影响**其它钩子与主循环。

与 T6a ``dynamics.DynamicsHooks`` 的分工：底层注册/合并/逐钩子兜底由 ``DynamicsHooks`` 实现，
本模块是面向配置面的**注册入口 + 只读护栏 + 错误台账**：注册时把用户函数包一层护栏，
因此无论经 ``registry.run(...)`` 还是经 ``dynamics.step(..., hooks=registry.hooks)`` 调用，
护栏与 ``plugin_error`` 记录都同样生效。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any, Callable, Mapping

from .dynamics import (
    HOOK_DECAY,
    HOOK_EMOTION_MAP,
    HOOK_EVENT_IMPULSE,
    HOOK_STAGES,
    DynamicsConfigError,
    DynamicsHooks,
    DynamicsState,
    HookContext,
    HookOutcome,
)

logger = logging.getLogger(__name__)

#: 错误台账条目的类型标签（与任务口径 ``plugin_error`` 对齐）。
PLUGIN_ERROR_TYPE = "plugin_error"

#: 越权修改（改 state/配置结构）的错误类型标签。
PLUGIN_MISUSE_TYPE = "plugin_misuse"


class PluginRegistrationError(DynamicsConfigError):
    """钩子注册非法（阶段未知、对象不可调用、名称非法）。"""


class PluginMisuseError(RuntimeError):
    """钩子越权修改 state/配置结构（被执行护栏抛出，底层兜底后丢弃该钩子输出）。"""


@dataclass(frozen=True)
class PluginError:
    """一条插件错误记录（异常回退或越权修改），供审计与测试断言。

    Attributes:
        kind: ``plugin_error``（钩子异常/非法返回）或 ``plugin_misuse``（越权修改）。
        stage: 出错阶段。
        hook_name: 出错钩子名。
        reason: 失败原因（``异常类型: 消息`` 或越权说明）。
    """

    kind: str
    stage: str
    hook_name: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        """导出审计字典（键固定）。"""
        return {
            "type": self.kind,
            "stage": self.stage,
            "hook_name": self.hook_name,
            "reason": self.reason,
        }


class _ReadOnlyGuard:
    """把 ``HookContext`` 整体换成只读副本，并在执行后比对是否被越权修改。

    钩子拿到的是 ``values`` / ``event`` / ``default`` / ``state.needs`` / 配置矩阵的
    **副本 + 只读映射**：任何写入尝试要么抛 ``TypeError``（被底层兜底记回退），
    要么只改到副本（本类比对后整阶段丢弃并记 ``plugin_misuse``），
    调用方持有的 state / config 结构不受影响。
    """

    def __init__(self, context: HookContext) -> None:
        """复制映射字段、need 值表与配置矩阵，并给配置结构拍指纹。"""
        self._values = dict(context.values)
        self._event = dict(context.event)
        self._default = dict(context.default)
        self._state_values = dict(context.state.needs)
        config_view = replace(
            context.config,
            coupling=MappingProxyType(
                {key: MappingProxyType(dict(row)) for key, row in context.config.coupling.items()}
            ),
            impulse=MappingProxyType(
                {key: MappingProxyType(dict(row)) for key, row in context.config.impulse.items()}
            ),
        )
        self._config = _config_fingerprint(config_view)
        self.context = HookContext(
            stage=context.stage,
            state=DynamicsState.from_values(
                self._state_values,
                config_version=context.state.config_version,
                step_index=context.state.step_index,
            ),
            values=MappingProxyType(self._values),
            event=MappingProxyType(self._event),
            dt=context.dt,
            config=config_view,
            default=MappingProxyType(self._default),
        )

    @property
    def mutated(self) -> bool:
        """是否有映射字段、need 值表或配置结构在执行期间被改动。"""
        return (
            self._values != dict(self.context.values)
            or self._event != dict(self.context.event)
            or self._default != dict(self.context.default)
            or self._state_values != dict(self.context.state.needs)
            or self._config != _config_fingerprint(self.context.config)
        )


def _config_fingerprint(config: Any) -> tuple[Any, ...]:
    """配置结构指纹：矩阵与标量参数的浅拷贝快照（只用于检测越权修改）。"""
    coupling = tuple(sorted((key, tuple(sorted(row.items()))) for key, row in config.coupling.items()))
    impulse = tuple(sorted((key, tuple(sorted(row.items()))) for key, row in config.impulse.items()))
    return (
        coupling,
        impulse,
        config.coupling_mode,
        config.impulse_mode,
        config.growth_curve,
        config.coupling_scale,
        config.impulse_scale,
        config.impulse_gain,
        config.logistic_k,
        config.capacity,
        config.max_abs_delta_per_step,
        tuple((spec.need_id, spec.decay, spec.growth, spec.setpoint) for spec in config.needs),
    )


class AffectPluginRegistry:
    """按阶段注册的插件钩子注册表（实例级状态，无模块级可变全局）。"""

    def __init__(self, *, name: str = "affect") -> None:
        """建空注册表；``name`` 只用于日志区分多个注册表。"""
        self._name = name
        self._hooks = DynamicsHooks()
        self._errors: list[PluginError] = []
        self._outcomes: list[HookOutcome] = []

    # ------------------------------------------------------------ 只读视图
    @property
    def name(self) -> str:
        """注册表名（日志用）。"""
        return self._name

    @property
    def hooks(self) -> DynamicsHooks:
        """底层钩子容器（可直接传给 ``dynamics.step(hooks=...)``）。"""
        return self._hooks

    @property
    def plugin_errors(self) -> tuple[PluginError, ...]:
        """历次插件错误（只追加）。"""
        return tuple(self._errors)

    @property
    def outcomes(self) -> tuple[HookOutcome, ...]:
        """历次钩子执行结果（只追加，成功与回退都在内）。"""
        return tuple(self._outcomes)

    @property
    def last_error(self) -> PluginError | None:
        """最近一条插件错误；无错误时 ``None``。"""
        return self._errors[-1] if self._errors else None

    def drain_errors(self) -> tuple[PluginError, ...]:
        """取走并清空错误台账（主循环按轮次落审计时用）。"""
        drained = tuple(self._errors)
        self._errors.clear()
        return drained

    def names(self, stage: str) -> tuple[str, ...]:
        """返回某阶段已注册钩子名（按执行顺序）。"""
        return self._hooks.names(stage)

    def has(self, stage: str) -> bool:
        """某阶段是否注册了钩子。"""
        return self._hooks.has(stage)

    # ------------------------------------------------------------ 注册
    def register_hook(
        self,
        stage: str,
        func: Callable[[HookContext], Any],
        *,
        name: str = "",
    ) -> str:
        """注册钩子并返回生效名；同名钩子后者覆盖前者（保留原顺序位）。

        Args:
            stage: ``HOOK_STAGES`` 之一（``on_event_impulse`` / ``on_decay`` /
                ``on_emotion_map``）。
            func: ``func(context) -> Mapping[str, Any] | None``。
            name: 生效名；空串时取 ``func.__name__``。

        Raises:
            PluginRegistrationError: 阶段未知或对象不可调用。
        """
        if stage not in HOOK_STAGES:
            raise PluginRegistrationError(
                f"未知钩子阶段 {stage!r}，可选 {HOOK_STAGES}"
            )
        if not callable(func):
            raise PluginRegistrationError(
                f"钩子 {stage} 的注册对象必须可调用，收到 {type(func).__name__}"
            )
        if name and not isinstance(name, str):
            raise PluginRegistrationError(f"钩子名必须是字符串，收到 {name!r}")
        hook_name = name or getattr(func, "__name__", "") or "hook"
        self._hooks.register(stage, self._guarded(stage, hook_name, func), name=hook_name)
        logger.debug("注册动力学插件钩子 %s/%s", stage, hook_name)
        return hook_name

    def unregister(self, stage: str, name: str) -> bool:
        """按名称注销钩子；未命中返回 ``False``。"""
        return self._hooks.unregister(stage, name)

    def clear(self, stage: str | None = None) -> None:
        """清空某阶段（``stage=None`` 清空全部）的钩子与错误台账。"""
        self._hooks.clear(stage)
        if stage is None:
            self._errors.clear()
            self._outcomes.clear()

    # ------------------------------------------------------------ 执行
    def run(
        self,
        stage: str,
        context: HookContext,
        *,
        default: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """执行某阶段全部钩子，返回合并结果；任何异常/越权都回退 ``default``。

        Args:
            stage: 阶段名（``HOOK_STAGES`` 之一）。
            context: 钩子入参（注册时的护栏会另按只读副本转交）。
            default: 回退默认（通常传 ``context.default``）。

        Returns:
            合并后的 ``{need_id: 值}``；无钩子或全部回退时为 ``default`` 副本。

        Raises:
            PluginRegistrationError: 阶段未知（调用方编程错误，不静默忽略）。
        """
        if stage not in HOOK_STAGES:
            raise PluginRegistrationError(f"未知钩子阶段 {stage!r}，可选 {HOOK_STAGES}")
        fallback = dict(default if default is not None else context.default)
        if not self._hooks.has(stage):
            return fallback

        records: list[HookOutcome] = []
        recorded_before = len(self._errors)
        # 底层 DynamicsHooks 逐个钩子 try/except，异常不会冒到主循环
        merged = self._hooks.run(stage, context, records)
        self._outcomes.extend(records)
        already = {(item.stage, item.hook_name, item.reason) for item in self._errors[recorded_before:]}
        for outcome in records:
            if not outcome.fallback:
                continue
            reason = outcome.error or "钩子回退默认"
            if (outcome.stage, outcome.hook_name, reason) in already:
                continue  # 护栏已记录（异常/越权），不重复记账
            self._record_error(
                PluginError(
                    kind=PLUGIN_ERROR_TYPE,
                    stage=outcome.stage,
                    hook_name=outcome.hook_name,
                    reason=reason,
                )
            )

        result = dict(fallback)
        result.update(merged)
        return result

    def apply_emotion_map(
        self,
        context: HookContext,
        *,
        default: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """执行预留的 ``on_emotion_map`` 阶段（T6c 接线前仅返回钩子合并结果）。"""
        return self.run(HOOK_EMOTION_MAP, context, default=default)

    # ------------------------------------------------------------ 内部实现
    def _guarded(
        self,
        stage: str,
        hook_name: str,
        func: Callable[[HookContext], Any],
    ) -> Callable[[HookContext], Any]:
        """把用户钩子包成带只读护栏与错误记账的版本（注册即生效，不依赖调用路径）。"""

        def guarded(context: HookContext) -> Any:
            """交给用户函数的是只读副本；异常与越权都会被记账后原样抛出交由底层兜底。"""
            guard = _ReadOnlyGuard(context)
            try:
                result = func(guard.context)
            except Exception as exc:  # noqa: BLE001 - 插件边界必须记账，异常交给底层兜底
                self._record_error(
                    PluginError(
                        kind=PLUGIN_ERROR_TYPE,
                        stage=stage,
                        hook_name=hook_name,
                        reason=f"{type(exc).__name__}: {exc}",
                    )
                )
                raise
            if guard.mutated:
                error = PluginMisuseError(
                    "钩子越权修改 state/配置结构（只允许返回声明的输出映射）"
                )
                self._record_error(
                    PluginError(
                        kind=PLUGIN_MISUSE_TYPE,
                        stage=stage,
                        hook_name=hook_name,
                        reason=f"{type(error).__name__}: {error}",
                    )
                )
                raise error
            return result

        guarded.__name__ = hook_name
        return guarded

    def _record_error(self, error: PluginError) -> None:
        """写入错误台账并告警（不抛出，不阻断主循环）。"""
        self._errors.append(error)
        logger.warning(
            "动力学插件%s stage=%s hook=%s reason=%s",
            "越权" if error.kind == PLUGIN_MISUSE_TYPE else "错误",
            error.stage,
            error.hook_name,
            error.reason,
        )


def build_plugin_registry(
    hooks: Mapping[str, Callable[[HookContext], Any]] | None = None,
    *,
    name: str = "affect",
) -> AffectPluginRegistry:
    """由 ``{stage: 钩子}`` 或 ``{stage: [钩子, ...]}`` 快速建表（配置面装配入口）。

    Raises:
        PluginRegistrationError: 阶段未知或对象不可调用。
    """
    registry = AffectPluginRegistry(name=name)
    for stage, value in (hooks or {}).items():
        items = value if isinstance(value, (list, tuple)) else (value,)
        for func in items:
            registry.register_hook(stage, func)
    return registry


__all__ = [
    "HOOK_DECAY",
    "HOOK_EMOTION_MAP",
    "HOOK_EVENT_IMPULSE",
    "HOOK_STAGES",
    "PLUGIN_ERROR_TYPE",
    "PLUGIN_MISUSE_TYPE",
    "AffectPluginRegistry",
    "PluginError",
    "PluginMisuseError",
    "PluginRegistrationError",
    "build_plugin_registry",
]
