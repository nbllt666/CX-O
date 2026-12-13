"""T5 动机/情绪 reducer：``apply(state, event, ctx) -> ApplyResult`` 纯函数。

实现依据 ``contracts/design/t5_reducer.md``（§1 状态结构、§2 签名、§3 权限矩阵、
§4 数值规则、§5 episode、§6 视觉融合、§7 归零、§8 迁移、§11 不变量）与
``contracts/core/needs_catalog.md``（draft-v1 数值口径）。

纯度契约（可被单测直接断言）：

* 无 I/O、无网络、无 wall clock、无随机、无全局可变状态；**时间只来自 ``ctx.now``**。
* 不修改入参 ``state``，返回新对象；同一 ``(state, event, ctx)`` 任意次调用结果逐位相同。
* 一个 ``apply`` 只消化**一条**信封；批量按 ``seq`` 升序 fold（见 ``fold``）。
* ``state_version`` **仅在 changes 非空时 +1**；``ignored`` / ``rejected`` 不递增（INV-3）。

旧四维是 needs 的**投影**（``state.motivations`` 只读计算属性），不存第二份（INV-1）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import episode as episode_module
from . import visual_fusion
from .episode import EpisodeRecord, format_ts, parse_ts
from .models import NEED_IDS, EvidenceRef, EventEnvelope, canonical_json

RULE_VERSION = "motivation-rules-v2.0.0-draft"
REDUCER_VERSION = "motivation-reducer-v2.0.0-draft"

#: 旧四维（v1 ``motivation_state.json`` 的四个标量）→ need_id 投影表。
LEGACY_NEEDS: tuple[str, ...] = ("curiosity", "social_need", "creative_drive", "fatigue")

#: 反馈通道（冷却 / 速率窗口的键前缀之一）。
CHANNEL_FEEDBACK = "feedback"
CHANNEL_MANUAL = "manual"
CHANNEL_TICK = "tick"

#: 行动 class → 需求贡献（``None`` 表示该通道不写 need）。
#:
#: ``start_live`` 归 ``activity``：``needs_catalog.md`` 明确「开播/下播等活动成功 +0.15」，
#: 且 ``t5_vectors.json`` 的 B04 依此断言 fatigue 变化；向量 ``defaults.action_class_map``
#: 把 ``start_live`` 写成 ``social_interaction`` 与 B04 自相矛盾，此处以 catalog + B04 为准。
DEFAULT_ACTION_CLASS_MAP: Mapping[str, str] = {
    "search": "info_ingestion",
    "read_news": "info_ingestion",
    "write_post": "social_interaction",
    "start_live": "activity",
    "stop_live": "activity",
    "fetch_asset": "material",
    "write_memory": "creation",
    "write_diary": "creation",
    "task": "competence",
    "tool": "competence",
    "sleep": "rest",
    "user_authorized_choice": "user_authorized_choice",
}

#: 行动 class → (need_id, 通道形状)；``ratio`` 为比例式消费，``delta`` 为加性反馈。
_ACTION_EFFECTS: Mapping[str, tuple[str, str]] = {
    "info_ingestion": ("curiosity", "ratio"),
    "social_interaction": ("social_need", "ratio"),
    "activity": ("fatigue", "delta"),
    "material": ("creative_drive", "material_delta"),
    "creation": ("creative_drive", "ratio"),
    "competence": ("competence", "delta"),
    "user_authorized_choice": ("autonomy", "delta"),
}

_EPISODE_ID_PATTERN = re.compile(r"^episode-(\d+)$")

#: 状态账本上限（防止长跑进程把 ledger 无限增长）。
MAX_LEDGER_ENTRIES = 500

#: 数值判定容差：比例通道会累积 IEEE754 误差（如 ``0.02000000000000002``），
#: 与边界的差异小于该值即视为"未变化"，避免把浮点噪声记成一次状态变更。
VALUE_EPSILON = 1e-12


# ====================================================================== 目录
@dataclass(frozen=True)
class NeedDescriptor:
    """``ext.needDescriptor``：单个 need 的目录条目（数值真相源，禁止业务代码硬编码）。"""

    need_id: str
    initial_value: float
    min_value: float
    max_value: float
    time_evolution_per_hour: float
    success_feedback_ratio: float | None = None
    success_feedback_delta: float | None = None
    failure_feedback_delta: float | None = None
    manual_offset_max: float = 0.20
    cooldown_s: int = 60
    max_delta_per_min: float = 0.20
    legacy_field: str | None = None
    steer_mappable: bool = True
    homeostasis_target: float | None = None
    homeostasis_rate_per_hour: float | None = None


def _default_descriptors() -> dict[str, NeedDescriptor]:
    """``needs_catalog.md`` draft-v1 的 8 项默认值（逐字对齐 ext schema ``needsCatalog.default``）。"""
    entries = (
        NeedDescriptor("curiosity", 0.20, 0.02, 1.0, 0.05, success_feedback_ratio=0.30,
                       legacy_field="curiosity"),
        NeedDescriptor("social_need", 0.20, 0.02, 1.0, 0.04, success_feedback_ratio=0.30,
                       legacy_field="social_need"),
        NeedDescriptor("creative_drive", 0.20, 0.02, 1.0, -0.02, success_feedback_ratio=0.50,
                       success_feedback_delta=0.10, legacy_field="creative_drive"),
        NeedDescriptor("fatigue", 0.02, 0.02, 1.0, -0.10, success_feedback_delta=0.15,
                       legacy_field="fatigue", steer_mappable=False),
        NeedDescriptor("belonging", 0.20, 0.02, 1.0, 0.01),
        NeedDescriptor("competence", 0.20, 0.02, 1.0, 0.0, success_feedback_delta=0.05,
                       failure_feedback_delta=-0.02, cooldown_s=30),
        NeedDescriptor("autonomy", 0.20, 0.02, 1.0, 0.0, success_feedback_delta=0.03),
        NeedDescriptor("safety", 0.80, 0.02, 1.0, 0.0, cooldown_s=30, steer_mappable=False,
                       homeostasis_target=0.80, homeostasis_rate_per_hour=0.02),
    )
    return {entry.need_id: entry for entry in entries}


@dataclass(frozen=True)
class NeedsCatalog:
    """needs 目录（初值 / 上下限 / 演化 / 冷却 / 速率）。"""

    catalog_version: str = "draft-v1"
    needs: Mapping[str, NeedDescriptor] = field(default_factory=_default_descriptors)

    def __getitem__(self, need_id: str) -> NeedDescriptor:
        """取单条目录项；未知 need_id 抛 ``KeyError``（不静默猜测）。"""
        return self.needs[need_id]

    def ordered_ids(self) -> tuple[str, ...]:
        """按 schema 枚举顺序返回目录内 need_id（保证 notices/changes 顺序确定）。"""
        return tuple(need_id for need_id in NEED_IDS if need_id in self.needs)

    def with_max_delta(self, overrides: Mapping[str, float]) -> "NeedsCatalog":
        """返回 ``max_delta_per_min`` 被覆盖后的新目录（配置驱动，不改默认常量）。"""
        if not overrides:
            return self
        updated = {
            need_id: (
                replace(entry, max_delta_per_min=float(overrides[need_id]))
                if need_id in overrides
                else entry
            )
            for need_id, entry in self.needs.items()
        }
        return replace(self, needs=updated)


DEFAULT_CATALOG = NeedsCatalog()


# ====================================================================== 配置与上下文
@dataclass(frozen=True)
class ReducerConfig:
    """``ReducerConfig``（design §4.6 草案默认值，冻结需人类确认）。"""

    min_value: float = 0.02
    max_value: float = 1.0
    max_ratio: float = 0.99
    anti_windup_after_n: int = 8
    anti_windup_factor: float = 0.5
    episode_start_confidence_min: float = 0.30
    episode_quiet_s: float = 60.0
    episode_end_s: float = 180.0
    episode_decay_half_life_s: float = 30.0
    rate_window_s: float = 60.0
    visual_single_weight_max: float = 0.20
    visual_total_weight_max: float = 0.30
    visual_half_life_s_max: float = 30.0
    mode: str = "enabled"
    visual_influence_enabled: bool = True

    @property
    def visual_caps(self) -> visual_fusion.VisualCaps:
        """视觉权重上下限视图（交给 ``visual_fusion`` 使用）。"""
        return visual_fusion.VisualCaps(
            single_weight_max=self.visual_single_weight_max,
            total_weight_max=self.visual_total_weight_max,
            half_life_s_max=self.visual_half_life_s_max,
        )


DEFAULT_CONFIG = ReducerConfig()


@dataclass(frozen=True)
class TickSpec:
    """显式时间推进（``tick`` 是唯一允许「无事件改 need」的路径）。"""

    applied: bool = False
    elapsed_minutes: float = 0.0


@dataclass(frozen=True)
class ReducerContext:
    """``ReducerContext``：reducer 的全部外部依赖（无隐式 I/O）。"""

    now: datetime
    catalog: NeedsCatalog = DEFAULT_CATALOG
    config: ReducerConfig = DEFAULT_CONFIG
    tick: TickSpec = TickSpec()
    question_registry: Mapping[str, Sequence[str]] = field(default_factory=dict)
    action_class_map: Mapping[str, str] = field(default_factory=lambda: DEFAULT_ACTION_CLASS_MAP)
    evidence_resolver: Callable[[EvidenceRef], bool] = lambda ref: True
    visual_trust: visual_fusion.VisualTrust = visual_fusion.DEFAULT_TRUST


# ====================================================================== 状态
@dataclass(frozen=True)
class NeedEntry:
    """``motivation_v2.schema.json#/definitions/need``。"""

    need_id: str
    value: float
    confidence: float
    source: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        """导出 schema 形状。"""
        return {
            "need_id": self.need_id,
            "value": self.value,
            "confidence": self.confidence,
            "source": self.source,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class FocusState:
    """焦点对象（与 v1 ``focus`` 逐字段一致，不自衰减）。"""

    topic: str = ""
    level: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """导出 ``{topic, level}``。"""
        return {"topic": self.topic, "level": self.level}


@dataclass(frozen=True)
class ControlBlock:
    """控制面：归零代次与强制空 STEER 标记（归零只撤销控制，不重置 needs）。"""

    zero_epoch: int = 0
    visual_zero_epoch: int = 0
    steer_force_null: bool = False
    zeroed_at: str | None = None
    visual_enable_epoch: int = 0

    def to_dict(self) -> dict[str, Any]:
        """导出控制面字典。"""
        return {
            "zero_epoch": self.zero_epoch,
            "visual_zero_epoch": self.visual_zero_epoch,
            "steer_force_null": self.steer_force_null,
            "zeroed_at": self.zeroed_at,
            "visual_enable_epoch": self.visual_enable_epoch,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ControlBlock":
        """从字典构造（缺字段按默认值补齐）。"""
        return cls(
            zero_epoch=int(data.get("zero_epoch") or 0),
            visual_zero_epoch=int(data.get("visual_zero_epoch") or 0),
            steer_force_null=bool(data.get("steer_force_null") or False),
            zeroed_at=data.get("zeroed_at"),
            visual_enable_epoch=int(data.get("visual_enable_epoch") or 0),
        )


@dataclass(frozen=True)
class MotivationsState:
    """动机 v2 状态（``needs`` 是唯一真相源，旧四维只做投影）。"""

    state_version: int = 0
    needs: Mapping[str, NeedEntry] = field(default_factory=dict)
    focus: FocusState = FocusState()
    episode: EpisodeRecord | None = None
    episode_history: tuple[EpisodeRecord, ...] = ()
    cooldown: Mapping[str, str] = field(default_factory=dict)
    rate_window: Mapping[str, tuple[tuple[str, float], ...]] = field(default_factory=dict)
    pulse: Mapping[str, Mapping[str, int]] = field(default_factory=dict)
    control: ControlBlock = ControlBlock()
    visual: visual_fusion.VisualAccum = visual_fusion.VisualAccum()
    migration: Mapping[str, Any] | None = None
    degraded: Mapping[str, Any] = field(
        default_factory=lambda: {"flag": False, "reason": None}
    )
    episode_id_seq: int = 0
    deletion_epoch: int = 0
    ledger: tuple["ChangeRecord", ...] = ()

    # ---------------------------------------------------------------- 投影
    @property
    def motivations(self) -> dict[str, float]:
        """旧四维**派生投影**：``motivations[x] == needs[x].value``（不存第二份，INV-1）。"""
        return {
            need_id: self.needs[need_id].value
            for need_id in LEGACY_NEEDS
            if need_id in self.needs
        }

    @property
    def need_values(self) -> dict[str, float]:
        """全部 need 的 ``value`` 只读视图。"""
        return {need_id: entry.value for need_id, entry in self.needs.items()}

    def legacy_projection(self) -> dict[str, Any]:
        """v1 ``motivation_state.json`` 兼容投影（只含四标量 + focus，可被 v1 ``load()`` 读取）。"""
        data: dict[str, Any] = dict(self.motivations)
        data["focus"] = self.focus.to_dict()
        return data

    # ---------------------------------------------------------------- 序列化
    def to_dict(self) -> dict[str, Any]:
        """导出状态持久化字典（``motivation_state_v2.json``）。"""
        return {
            "schema_version": 2,
            "state_version": self.state_version,
            "needs": {need_id: entry.to_dict() for need_id, entry in self.needs.items()},
            "focus": self.focus.to_dict(),
            "episode": self.episode.to_state_dict() if self.episode is not None else None,
            "episode_history": [item.to_state_dict() for item in self.episode_history],
            "cooldown": dict(self.cooldown),
            "rate_window": {key: [list(item) for item in value]
                            for key, value in self.rate_window.items()},
            "pulse": {key: dict(value) for key, value in self.pulse.items()},
            "control": self.control.to_dict(),
            "visual": self.visual.to_dict(),
            "migration": dict(self.migration) if self.migration is not None else None,
            "degraded": dict(self.degraded),
            "episode_id_seq": self.episode_id_seq,
            "deletion_epoch": self.deletion_epoch,
            "ledger": [item.to_dict() for item in self.ledger],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "MotivationsState":
        """从持久化字典构造（``needs`` 同时接受 ``{id: value}`` 与 ``{id: need 对象}``）。"""
        needs: dict[str, NeedEntry] = {}
        for need_id, raw in (data.get("needs") or {}).items():
            if isinstance(raw, Mapping):
                needs[need_id] = NeedEntry(
                    need_id=need_id,
                    value=float(raw.get("value") or 0.0),
                    confidence=float(raw.get("confidence") or 0.0),
                    source=str(raw.get("source") or "migration"),
                    updated_at=str(raw.get("updated_at") or ""),
                )
            else:
                needs[need_id] = NeedEntry(
                    need_id=need_id,
                    value=float(raw),
                    confidence=1.0,
                    source="migration",
                    updated_at="",
                )
        episodes = tuple(EpisodeRecord.from_dict(item) for item in (data.get("episode_history") or ()))
        episode = EpisodeRecord.from_dict(data["episode"]) if data.get("episode") else None
        seq = max(int(data.get("episode_id_seq") or 0), _episode_seq(episode), *(map(_episode_seq, episodes)))
        rate_window = {
            key: tuple((str(ts), float(delta)) for ts, delta in value)
            for key, value in (data.get("rate_window") or {}).items()
        }
        return cls(
            state_version=int(data.get("state_version") or 0),
            needs=needs,
            focus=FocusState(
                topic=str((data.get("focus") or {}).get("topic") or ""),
                level=float((data.get("focus") or {}).get("level") or 0.0),
            ),
            episode=episode,
            episode_history=episodes,
            cooldown={key: str(value) for key, value in (data.get("cooldown") or {}).items()},
            rate_window=rate_window,
            pulse={key: dict(value) for key, value in (data.get("pulse") or {}).items()},
            control=ControlBlock.from_dict(data.get("control") or {}),
            visual=visual_fusion.VisualAccum.from_dict(data.get("visual") or {}),
            migration=data.get("migration"),
            degraded=dict(data.get("degraded") or {"flag": False, "reason": None}),
            episode_id_seq=seq,
            deletion_epoch=int(data.get("deletion_epoch") or 0),
            ledger=tuple(
                ChangeRecord(**item) for item in (data.get("ledger") or ())
            ),
        )


def _episode_seq(episode: EpisodeRecord | None) -> int:
    """从 ``episode-{n}`` 反解序号（无匹配返回 0）。"""
    if episode is None:
        return 0
    matched = _EPISODE_ID_PATTERN.match(episode.episode_id or "")
    return int(matched.group(1)) if matched else 0


def initial_state(catalog: NeedsCatalog = DEFAULT_CATALOG, *, now: datetime) -> MotivationsState:
    """按目录初值构造未初始化状态（``state_version=0``）。"""
    stamp = format_ts(now)
    needs = {
        need_id: NeedEntry(
            need_id=need_id,
            value=clamp_need(desc.initial_value, desc),
            confidence=1.0,
            source="migration",
            updated_at=stamp,
        )
        for need_id, desc in catalog.needs.items()
    }
    return MotivationsState(state_version=0, needs=needs)


# ====================================================================== 结果对象
@dataclass(frozen=True)
class ChangeRecord:
    """一次实体变更（证据链最小单元，design §5.3 / TR-5.3）。"""

    kind: str
    rule_key: str
    before: float | None
    after: float | None
    need_id: str | None = None
    episode_id: str | None = None
    event_id: str | None = None
    delta: float | None = None
    confidence: float | None = None
    state_version: int = 0
    ts: str | None = None
    rule_version: str = RULE_VERSION

    def to_dict(self) -> dict[str, Any]:
        """导出为 ledger 字典。"""
        return {
            "kind": self.kind,
            "rule_key": self.rule_key,
            "need_id": self.need_id,
            "episode_id": self.episode_id,
            "before": self.before,
            "after": self.after,
            "delta": self.delta,
            "confidence": self.confidence,
            "event_id": self.event_id,
            "state_version": self.state_version,
            "ts": self.ts,
            "rule_version": self.rule_version,
        }


@dataclass(frozen=True)
class ApplyResult:
    """``apply`` 的判定结果。"""

    state: MotivationsState
    applied: bool
    outcome: str
    changes: tuple[ChangeRecord, ...] = ()
    notices: tuple[str, ...] = ()
    error: str | None = None
    visual: visual_fusion.FusionOutcome | None = None

    @property
    def last_need_delta(self) -> float | None:
        """最后一个 need 变更的实际增量（``applied_delta_recorded`` 口径）。"""
        for change in reversed(self.changes):
            if change.kind == "need":
                return change.delta
        return None


@dataclass(frozen=True)
class IntentDecision:
    """``compute_intent`` 的判定（方向仲裁在 T7/T8，本层只做归零抑制）。"""

    state: MotivationsState
    created: bool
    reason: str
    notices: tuple[str, ...] = ()
    steer_force_null: bool = False
    steer_injected: bool = False


# ====================================================================== 公共入口
def apply(
    state: MotivationsState,
    event: EventEnvelope | Mapping[str, Any],
    ctx: ReducerContext,
) -> ApplyResult:
    """消化**一条**事件信封，返回新状态与变更/审计。

    Args:
        state: 只读入参（不就地修改）。
        event: ``EventEnvelope`` 或 schema 形状 dict（含 10 个必填信封字段）。
        ctx: 全部外部依赖（时间只取 ``ctx.now``）。

    Returns:
        ``ApplyResult``；``outcome ∈ {applied, ignored, rejected}``。
    """
    envelope = event if isinstance(event, EventEnvelope) else EventEnvelope.from_dict(event)
    working = state
    notices: list[str] = []
    changes: list[ChangeRecord] = []
    error: str | None = None
    visual_outcome: visual_fusion.FusionOutcome | None = None
    outcome = "ignored"

    # ① tick 固定先于事件贡献执行（顺序写死，保证确定性）
    if ctx.tick.applied:
        working, tick_changes, tick_notices = _tick(working, ctx)
        changes.extend(tick_changes)
        notices.extend(tick_notices)

    handler = {
        "observation.text": _on_observation,
        "observation.asr": _on_observation,
        "observation.visual": _on_visual,
        "action.result": _on_action_result,
        "appraisal.created": _on_appraisal,
        "calibration.manual": _on_manual,
        "lifecycle": _on_lifecycle,
        "deletion.tombstone": _on_tombstone,
    }.get(envelope.type)

    if handler is None:  # 信封类型已在 models 层校验，这里只兜底
        notices.append(f"event_type_unhandled:{envelope.type}")
    else:
        working, event_changes, event_notices, error, visual_outcome = handler(
            working, envelope, ctx
        )
        changes.extend(event_changes)
        notices.extend(event_notices)

    # ② 迟到结果不得覆盖更新状态（AC-4）
    if error is not None:
        return ApplyResult(state=state, applied=False, outcome="rejected", changes=(), notices=tuple(notices), error=error, visual=visual_outcome)

    # ③ state_version 仅在 changes 非空时 +1
    if changes:
        new_version = state.state_version + 1
        working = replace(
            working,
            state_version=new_version,
            episode=_with_version(working.episode, new_version),
            ledger=(working.ledger + tuple(changes))[-MAX_LEDGER_ENTRIES:],
        )
        changes = [replace(change, state_version=new_version) for change in changes]
        outcome = "applied"

    return ApplyResult(
        state=working,
        applied=bool(changes),
        outcome=outcome,
        changes=tuple(changes),
        notices=tuple(notices),
        error=None,
        visual=visual_outcome,
    )


def fold(
    state: MotivationsState,
    events: Iterable[EventEnvelope | Mapping[str, Any]],
    ctx: ReducerContext,
) -> ApplyResult:
    """按 ``(seq, event_id)`` 升序 fold 多条事件（批量 = 逐条 ``apply``）。"""
    envelopes = sorted(
        (event if isinstance(event, EventEnvelope) else EventEnvelope.from_dict(event)
         for event in events),
        key=lambda item: (item.seq, item.event_id),
    )
    working = state
    applied = False
    outcome = "ignored"
    changes: list[ChangeRecord] = []
    notices: list[str] = []
    error: str | None = None
    last_visual: visual_fusion.FusionOutcome | None = None
    for envelope in envelopes:
        result = apply(working, envelope, ctx)
        working = result.state
        applied = applied or result.applied
        outcome = result.outcome if result.outcome != "ignored" else outcome
        changes.extend(result.changes)
        notices.extend(result.notices)
        error = result.error or error
        last_visual = result.visual or last_visual
    return ApplyResult(
        state=working,
        applied=applied,
        outcome=outcome,
        changes=tuple(changes),
        notices=tuple(notices),
        error=error,
        visual=last_visual,
    )


def apply_tick(state: MotivationsState, ctx: ReducerContext) -> ApplyResult:
    """只执行时间演化（当 ``ctx.tick.applied`` 时；无事件也能推进 needs）。

    与 ``apply`` 内部的 tick 分支共用同一实现：调用方二者择一，避免同一「现在」被 tick 两次。
    """
    if not ctx.tick.applied:
        return ApplyResult(state=state, applied=False, outcome="ignored")

    working, changes, notices = _tick(state, ctx)
    if not changes:
        return ApplyResult(state=working, applied=False, outcome="ignored", notices=tuple(notices))

    new_version = state.state_version + 1
    working = replace(
        working,
        state_version=new_version,
        episode=_with_version(working.episode, new_version),
        ledger=(working.ledger + tuple(changes))[-MAX_LEDGER_ENTRIES:],
    )
    changes = [replace(change, state_version=new_version) for change in changes]
    return ApplyResult(
        state=working,
        applied=True,
        outcome="applied",
        changes=tuple(changes),
        notices=tuple(notices),
    )


def advance(state: MotivationsState, ctx: ReducerContext) -> ApplyResult:
    """按 ``ctx.now`` 推进 episode 状态机（与 ``ctx.tick.applied`` 解耦）。

    没有事件也照样衰减：``active → decaying``（静置超过 ``episode_quiet_s``）、
    ``decaying → ended``（衰减窗口到期或幅度触底）。
    """
    if state.episode is None:
        return ApplyResult(state=state, applied=False, outcome="ignored")

    episode, changed, notices = episode_module.advance(
        state.episode,
        ctx.now,
        quiet_s=ctx.config.episode_quiet_s,
        end_s=ctx.config.episode_end_s,
        half_life_s=ctx.config.episode_decay_half_life_s,
    )
    if not changed or episode is None:
        return ApplyResult(state=state, applied=False, outcome="ignored", notices=notices)

    new_version = state.state_version + 1
    episode = replace(episode, state_version=new_version)
    change = ChangeRecord(
        kind="episode",
        rule_key=f"episode_{episode.status}",
        before=None,
        after=episode.confidence,
        episode_id=episode.episode_id,
        confidence=episode.confidence,
        ts=format_ts(ctx.now),
    )
    if episode.status == "ended":
        working = replace(
            state,
            state_version=new_version,
            episode=None,
            episode_history=state.episode_history + (episode,),
            ledger=(state.ledger + (change,))[-MAX_LEDGER_ENTRIES:],
        )
    else:
        working = replace(
            state,
            state_version=new_version,
            episode=episode,
            ledger=(state.ledger + (change,))[-MAX_LEDGER_ENTRIES:],
        )
    return ApplyResult(
        state=working,
        applied=True,
        outcome="applied",
        changes=(replace(change, state_version=new_version),),
        notices=notices,
    )


def zero_control(state: MotivationsState, ctx: ReducerContext) -> ApplyResult:
    """一键归零：撤销控制而不重置状态（INV-7）。

    ``zero_epoch+1``（T7/T8 据此拒绝旧 intent/binding）、``steer_force_null=true``、
    ``visual_zero_epoch+1``（视觉影响立即失效）；``needs`` / ``focus`` / ``episode`` 不变。
    """
    stamp = format_ts(ctx.now)
    control = replace(
        state.control,
        zero_epoch=state.control.zero_epoch + 1,
        visual_zero_epoch=state.control.visual_zero_epoch + 1,
        steer_force_null=True,
        zeroed_at=stamp,
    )
    new_version = state.state_version + 1
    change = ChangeRecord(
        kind="control",
        rule_key="zero_control",
        before=float(state.control.zero_epoch),
        after=float(control.zero_epoch),
        ts=stamp,
    )
    working = replace(
        state,
        state_version=new_version,
        control=control,
        visual=visual_fusion.zeroed(state.visual),
        ledger=(state.ledger + (change,))[-MAX_LEDGER_ENTRIES:],
    )
    return ApplyResult(
        state=working,
        applied=True,
        outcome="applied",
        changes=(replace(change, state_version=new_version),),
        notices=("zero_applied",),
    )


def zero_visual_influence(state: MotivationsState, ctx: ReducerContext) -> ApplyResult:
    """仅归零视觉影响：``visual_zero_epoch+1``、生效总权重清零，旧证据立即失效（§6.4）。"""
    stamp = format_ts(ctx.now)
    control = replace(
        state.control,
        visual_zero_epoch=state.control.visual_zero_epoch + 1,
        zeroed_at=stamp,
    )
    new_version = state.state_version + 1
    change = ChangeRecord(
        kind="control",
        rule_key="zero_visual_influence",
        before=float(state.control.visual_zero_epoch),
        after=float(control.visual_zero_epoch),
        ts=stamp,
    )
    working = replace(
        state,
        state_version=new_version,
        control=control,
        visual=visual_fusion.zeroed(state.visual),
        ledger=(state.ledger + (change,))[-MAX_LEDGER_ENTRIES:],
    )
    return ApplyResult(
        state=working,
        applied=True,
        outcome="applied",
        changes=(replace(change, state_version=new_version),),
        notices=("visual_zero_applied",),
    )


def enable_visual_influence(state: MotivationsState, ctx: ReducerContext) -> ApplyResult:
    """用户显式重新开启视觉影响：``visual_enable_epoch+1``，**不**复活旧证据（§6.4）。"""
    stamp = format_ts(ctx.now)
    control = replace(
        state.control, visual_enable_epoch=state.control.visual_enable_epoch + 1
    )
    new_version = state.state_version + 1
    change = ChangeRecord(
        kind="control",
        rule_key="enable_visual_influence",
        before=float(state.control.visual_enable_epoch),
        after=float(control.visual_enable_epoch),
        ts=stamp,
    )
    working = replace(
        state,
        state_version=new_version,
        control=control,
        ledger=(state.ledger + (change,))[-MAX_LEDGER_ENTRIES:],
    )
    return ApplyResult(
        state=working,
        applied=True,
        outcome="applied",
        changes=(replace(change, state_version=new_version),),
        notices=("visual_enable_applied",),
    )


def compute_intent(
    state: MotivationsState, ctx: ReducerContext, episode_id: str | None = None
) -> IntentDecision:
    """归零后的方向意图抑制（FR-8 / Z02）。

    方向映射与仲裁属 T7/T8，本层**不伪造任何 direction**：归零后一律
    ``created=False, reason="zeroed"``；未归零时同样不在本层产生 intent。
    """
    del episode_id  # 方向仲裁在 T7/T8，本层只做归零闸
    if state.control.zero_epoch > 0 or state.control.steer_force_null:
        return IntentDecision(
            state=state,
            created=False,
            reason="zeroed",
            notices=("intent_suppressed:zeroed",),
            steer_force_null=True,
        )
    return IntentDecision(
        state=state,
        created=False,
        reason="arbitration_deferred_to_t8",
        notices=(),
        steer_force_null=state.control.steer_force_null,
    )


# ====================================================================== 处理器
def _on_observation(
    state: MotivationsState, envelope: EventEnvelope, ctx: ReducerContext
) -> tuple[MotivationsState, list[ChangeRecord], list[str], str | None, Any]:
    """``observation.text`` / ``observation.asr``：对 needs **零增量**（FR-3 / INV-10）。"""
    del envelope, ctx
    return state, [], ["self_report_ignored"], None, None


def _on_visual(
    state: MotivationsState, envelope: EventEnvelope, ctx: ReducerContext
) -> tuple[MotivationsState, list[ChangeRecord], list[str], str | None, Any]:
    """``observation.visual``：合格证据有界融合，只改 ``episode.confidence``（AC-18）。"""
    payload = envelope.payload
    evidence = payload.get("visual_evidence") or {}
    episode = state.episode
    outcome = visual_fusion.fuse(
        evidence,
        signature=payload.get("registration_signature"),
        fusion_delta=payload.get("fusion_delta"),
        mode=payload.get("mode") or ctx.config.mode,
        now=ctx.now,
        caps=ctx.config.visual_caps,
        trust=ctx.visual_trust,
        accum=state.visual,
        episode_id=episode.episode_id if episode is not None else None,
        episode_confidence=episode.confidence if episode is not None else 0.0,
        visual_zero_epoch=state.control.visual_zero_epoch,
        visual_enable_epoch=state.control.visual_enable_epoch,
        zeroed_at=state.control.zeroed_at,
        influence_enabled=ctx.config.visual_influence_enabled,
    )
    working = replace(state, visual=outcome.accum)
    if not outcome.accepted or episode is None or outcome.confidence is None:
        return working, [], list(outcome.notices), None, outcome

    updated_episode = replace(
        episode,
        confidence=outcome.confidence,
        evidence_refs=episode.evidence_refs + tuple(envelope.evidence_refs),
        updated_at=format_ts(ctx.now),
        last_evidence_at=format_ts(ctx.now),
    )
    change = ChangeRecord(
        kind="visual",
        rule_key="visual_fusion",
        before=state.visual.weight_sum,
        after=outcome.accum.weight_sum,
        episode_id=episode.episode_id,
        event_id=envelope.event_id,
        delta=outcome.applied_delta,
        confidence=outcome.confidence,
        ts=format_ts(ctx.now),
    )
    working = replace(working, episode=updated_episode)
    return working, [change], [], None, outcome


def _on_action_result(
    state: MotivationsState, envelope: EventEnvelope, ctx: ReducerContext
) -> tuple[MotivationsState, list[ChangeRecord], list[str], str | None, Any]:
    """``action.result``：真实行动反馈（成功按 class 映射，失败只扣 competence）。"""
    payload = envelope.payload
    outcome = payload.get("outcome")
    notices: list[str] = []

    if outcome == "failure":
        need_id, channel, shape = "competence", CHANNEL_FEEDBACK, "failure"
    elif outcome == "success":
        action_class = ctx.action_class_map.get(str(payload.get("tool_name") or ""))
        if action_class is None:
            return state, [], ["action_class_unmapped"], None, None
        if action_class == "rest":
            # ``rest`` 的成功反馈量在 catalog 中无数值（design §12-5），只写审计
            return state, [], ["rest_feedback_audited"], None, None
        effect = _ACTION_EFFECTS.get(action_class)
        if effect is None:
            return state, [], ["action_class_unmapped"], None, None
        need_id, shape = effect
        channel = CHANNEL_FEEDBACK
    else:
        # ``rejected`` / ``unknown`` 不等于 ``failure``（INV-11）
        return state, [], [f"outcome_not_applicable:{outcome}"], None, None

    descriptor = ctx.catalog.needs[need_id]
    entry = state.needs.get(need_id)
    if entry is None:
        return state, [], ["need_not_tracked:" + need_id], None, None

    if shape == "ratio":
        ratio = descriptor.success_feedback_ratio if outcome == "success" else None
        if ratio is None:
            return state, [], [f"feedback_channel_absent:{need_id}"], None, None
        raw_delta = -entry.value * min(max(float(ratio), 0.0), ctx.config.max_ratio)
    elif shape == "material_delta":
        raw_delta = float(descriptor.success_feedback_delta or 0.0)
    elif shape == "failure":
        raw_delta = float(descriptor.failure_feedback_delta or 0.0)
    else:
        raw_delta = float(descriptor.success_feedback_delta or 0.0)

    source = "action_success" if outcome == "success" else "action_failure"
    return _apply_contribution(
        state,
        ctx,
        need_id=need_id,
        channel=channel,
        raw_delta=raw_delta,
        source=source,
        rule_key=f"action_{shape}",
        event_id=envelope.event_id,
        notices=notices,
    )


def _on_manual(
    state: MotivationsState, envelope: EventEnvelope, ctx: ReducerContext
) -> tuple[MotivationsState, list[ChangeRecord], list[str], str | None, Any]:
    """``calibration.manual``：全部 8 项可调，受 ``manual_offset_max`` 与冷却约束。"""
    payload = envelope.payload
    need_id = str(payload.get("need_id"))
    descriptor = ctx.catalog.needs.get(need_id)
    if descriptor is None:
        return state, [], [], "need_unknown", None
    if need_id == "safety" and payload.get("confirmed_by_human") is not True:
        return state, [], ["manual_safety_confirmation_required"], None, None

    before = float(payload.get("before") or 0.0)
    after = float(payload.get("after") or 0.0)
    requested = payload.get("delta")
    raw_delta = float(requested) if requested is not None else after - before
    limit = float(descriptor.manual_offset_max)
    notices: list[str] = []
    if abs(raw_delta) > limit:
        raw_delta = limit if raw_delta > 0 else -limit
        notices.append(f"manual_offset_truncated:{need_id}")

    return _apply_contribution(
        state,
        ctx,
        need_id=need_id,
        channel=CHANNEL_MANUAL,
        raw_delta=raw_delta,
        source="manual",
        rule_key="manual_calibration",
        event_id=envelope.event_id,
        notices=notices,
    )


def _on_appraisal(
    state: MotivationsState, envelope: EventEnvelope, ctx: ReducerContext
) -> tuple[MotivationsState, list[ChangeRecord], list[str], str | None, Any]:
    """``appraisal.created``：驱动 episode（不直写 needs，§3.1）。"""
    payload = envelope.payload

    # 迟到保护：信封 state_version 落后于当前状态（AC-4）
    if envelope.state_version < state.state_version:
        return state, [], ["appraisal_state_version_stale"], "appraisal_state_version_stale", None

    # 证据链必须可解析（任一不可解析即拒绝，state_version 不变）
    for ref in envelope.evidence_refs:
        if not ctx.evidence_resolver(ref):
            return (
                state,
                [],
                [f"evidence_unresolvable:{ref.ref}"],
                "evidence_unresolvable",
                None,
            )

    confidence = float(payload.get("confidence") or 0.0)
    if confidence < ctx.config.episode_start_confidence_min:
        return state, [], ["appraisal_below_episode_threshold"], None, None

    probabilities = payload.get("probabilities") or {}
    positive = float(probabilities.get("positive") or 0.0)
    negative = float(probabilities.get("negative") or 0.0)
    neutral = probabilities.get("neutral")
    valence = _clamp_signed(positive - negative)
    if neutral is not None:
        arousal = _clamp_unit(1.0 - float(neutral))
    else:
        arousal = _clamp_unit(max((float(item) for item in probabilities.values()), default=0.0))

    question_id = payload.get("question_id")
    need_ids = tuple(ctx.question_registry.get(str(question_id or ""), ()))
    if not need_ids:
        return state, [], ["appraisal_question_unmapped"], None, None

    evidence_refs = tuple(envelope.evidence_refs)
    appraisal = {
        "question_id": question_id,
        "source": payload.get("source"),
        "confidence": confidence,
        "probabilities": dict(probabilities),
        "probabilities_source": payload.get("probabilities_source"),
        "model_revision": payload.get("model_revision"),
        "head_version": payload.get("head_version"),
        "prompt_version": payload.get("prompt_version"),
        "calibration_version": payload.get("calibration_version"),
    }

    current = state.episode
    if current is not None and current.status != "ended":
        merged = episode_module.merge_evidence(
            current,
            now=ctx.now,
            valence=valence,
            arousal=arousal,
            certainty=confidence,
            confidence=confidence,
            need_ids=need_ids,
            evidence_refs=evidence_refs,
        )
        change = ChangeRecord(
            kind="episode",
            rule_key="episode_merged",
            before=current.confidence,
            after=merged.confidence,
            episode_id=merged.episode_id,
            event_id=envelope.event_id,
            confidence=merged.confidence,
            ts=format_ts(ctx.now),
        )
        return replace(state, episode=merged), [change], [], None, None

    # ended 不可复活：新建 episode_id 并记 lineage（§5 表格末行）
    previous_id = (
        current.episode_id
        if current is not None
        else (state.episode_history[-1].episode_id if state.episode_history else None)
    )
    new_seq = max(state.episode_id_seq, *(
        [_episode_seq(current)] + [_episode_seq(item) for item in state.episode_history]
    )) + 1
    created = episode_module.build_episode(
        episode_id=f"episode-{new_seq}",
        cxo_agent_id=envelope.cxo_agent_id,
        now=ctx.now,
        valence=valence,
        arousal=arousal,
        control=0.5,  # design §5.2 占位默认值；来源引用 T6（§12-4）
        certainty=confidence,
        confidence=confidence,
        need_ids=need_ids,
        evidence_refs=evidence_refs,
        prev_episode_id=previous_id,
        appraisal=appraisal,
    )
    change = ChangeRecord(
        kind="episode",
        rule_key="episode_started",
        before=None,
        after=created.confidence,
        episode_id=created.episode_id,
        event_id=envelope.event_id,
        confidence=created.confidence,
        ts=format_ts(ctx.now),
    )
    working = replace(
        state,
        episode=created,
        episode_id_seq=new_seq,
        visual=replace(state.visual, episode_id=None, base_confidence=0.0, weight_sum=0.0,
                       weighted_delta_sum=0.0, applied_total_weight=0.0,
                       applied_single_weight=0.0, applied_delta=0.0, accepted_count=0),
    )
    return working, [change], [], None, None


def _on_lifecycle(
    state: MotivationsState, envelope: EventEnvelope, ctx: ReducerContext
) -> tuple[MotivationsState, list[ChangeRecord], list[str], str | None, Any]:
    """``lifecycle``：只写审计（不改 need / episode）。"""
    del ctx
    lifecycle_state = envelope.payload.get("event")
    if lifecycle_state == "degraded":
        working = replace(
            state,
            degraded={"flag": True, "reason": envelope.payload.get("reason")},
        )
        return working, [], [f"lifecycle_degraded:{envelope.payload.get('reason')}"], None, None
    if lifecycle_state == "recovered":
        working = replace(state, degraded={"flag": False, "reason": None})
        return working, [], ["lifecycle_recovered"], None, None
    return state, [], [f"lifecycle_observed:{lifecycle_state}"], None, None


def _on_tombstone(
    state: MotivationsState, envelope: EventEnvelope, ctx: ReducerContext
) -> tuple[MotivationsState, list[ChangeRecord], list[str], str | None, Any]:
    """``deletion.tombstone``：清证据链并标 redacted，不动 needs（§3.1）。"""
    del ctx
    payload = envelope.payload
    epoch = int(payload.get("deletion_epoch") or 0)
    episode = state.episode
    stripped = state.episode_history
    changed = False
    if episode is not None and episode.evidence_refs:
        episode = replace(episode, evidence_refs=())
        changed = True
    if any(item.evidence_refs for item in state.episode_history):
        stripped = tuple(replace(item, evidence_refs=()) for item in state.episode_history)
        changed = True
    if not changed:
        return state, [], ["deletion_no_local_evidence"], None, None
    working = replace(
        state,
        episode=episode,
        episode_history=stripped,
        deletion_epoch=max(state.deletion_epoch, epoch),
    )
    change = ChangeRecord(
        kind="deletion",
        rule_key="deletion_redacted",
        before=None,
        after=float(epoch),
        episode_id=episode.episode_id if episode is not None else None,
        event_id=envelope.event_id,
    )
    return working, [change], ["deletion_redacted"], None, None


# ====================================================================== 数值流水线
def _tick(
    state: MotivationsState, ctx: ReducerContext
) -> tuple[MotivationsState, list[ChangeRecord], list[str]]:
    """时间演化（``channel=tick``）：只改 ``value``，``confidence`` 保持原值。"""
    hours = max(0.0, float(ctx.tick.elapsed_minutes)) / 60.0
    needs = dict(state.needs)
    changes: list[ChangeRecord] = []
    notices: list[str] = []
    stamp = format_ts(ctx.now)
    budget_hours = max(hours, 0.0)

    for need_id in ctx.catalog.ordered_ids():
        entry = needs.get(need_id)
        if entry is None:
            continue
        descriptor = ctx.catalog[need_id]
        if descriptor.homeostasis_target is not None:
            rate = float(descriptor.homeostasis_rate_per_hour or 0.0) * budget_hours
            diff = float(descriptor.homeostasis_target) - entry.value
            raw_delta = max(-rate, min(rate, diff))
        else:
            raw_delta = float(descriptor.time_evolution_per_hour) * budget_hours
        if raw_delta == 0.0:
            continue
        target = entry.value + raw_delta
        if target > descriptor.max_value:
            notices.append(f"saturated:{need_id}")
        elif target < descriptor.min_value:
            notices.append(f"floor_locked:{need_id}")
        new_value = clamp_need(target, descriptor)
        if abs(new_value - entry.value) <= VALUE_EPSILON:
            continue
        needs[need_id] = replace(entry, value=new_value, source="v1_time", updated_at=stamp)
        changes.append(
            ChangeRecord(
                kind="need",
                rule_key="tick_time_evolution",
                before=entry.value,
                after=new_value,
                need_id=need_id,
                delta=new_value - entry.value,
                confidence=entry.confidence,
                ts=stamp,
            )
        )
    return replace(state, needs=needs), changes, notices


def _apply_contribution(
    state: MotivationsState,
    ctx: ReducerContext,
    *,
    need_id: str,
    channel: str,
    raw_delta: float,
    source: str,
    rule_key: str,
    event_id: str | None,
    notices: list[str],
) -> tuple[MotivationsState, list[ChangeRecord], list[str], str | None, Any]:
    """单条 need 贡献的完整流水线（冷却 → 速率预算 → 防饱和 → 上下限）。"""
    descriptor = ctx.catalog[need_id]
    entry = state.needs[need_id]
    stamp = format_ts(ctx.now)
    key = f"{need_id}|{channel}"

    # 冷却：同 (need, channel) 冷却内的贡献被丢弃并计数（不改值、不递增 state_version）
    last = state.cooldown.get(key)
    if last is not None and (ctx.now - parse_ts(last)).total_seconds() < float(
        descriptor.cooldown_s
    ):
        return state, [], [f"cooldown_suppressed:{need_id}"], None, None

    delta = float(raw_delta)
    if delta == 0.0:
        return state, [], notices, None, None

    # 速率预算：滚动 60s 窗口内按绝对量累计，超出部分截断（不是整体丢弃）
    window = tuple(
        item
        for item in state.rate_window.get(key, ())
        if (ctx.now - parse_ts(item[0])).total_seconds() < float(ctx.config.rate_window_s)
    )
    used = sum(abs(item[1]) for item in window)
    remaining = float(descriptor.max_delta_per_min) - used
    if abs(delta) > remaining + 1e-12:
        if remaining <= 1e-12:
            return state, [], notices + [f"rate_limited_exhausted:{need_id}"], None, None
        delta = remaining if delta > 0 else -remaining
        notices = notices + [f"rate_limited:{need_id}"]

    # 防正反馈放大：同向正向贡献连续超过阈值后折半（负向不折半，B03 向量口径）
    pulse = dict(state.pulse.get(key) or {})
    sign = 1 if delta > 0 else -1
    streak = int(pulse.get("n_same_dir", 0)) + 1 if int(pulse.get("sign", 0)) == sign else 1
    if sign > 0 and streak > int(ctx.config.anti_windup_after_n):
        delta *= float(ctx.config.anti_windup_factor)
        notices = notices + [f"anti_windup_applied:{need_id}"]

    target = entry.value + delta
    if target > descriptor.max_value:
        notices = notices + [f"saturated:{need_id}"]
    elif target < descriptor.min_value:
        notices = notices + [f"floor_locked:{need_id}"]
    new_value = clamp_need(target, descriptor)
    if abs(new_value - entry.value) <= VALUE_EPSILON:
        return state, [], notices, None, None

    needs = dict(state.needs)
    needs[need_id] = replace(entry, value=new_value, source=source, updated_at=stamp)
    rate_window = dict(state.rate_window)
    rate_window[key] = window + ((stamp, new_value - entry.value),)
    working = replace(
        state,
        needs=needs,
        cooldown={**state.cooldown, key: stamp},
        rate_window=rate_window,
        pulse={**state.pulse, key: {"n_same_dir": streak, "sign": sign}},
    )
    change = ChangeRecord(
        kind="need",
        rule_key=rule_key,
        before=entry.value,
        after=new_value,
        need_id=need_id,
        event_id=event_id,
        delta=new_value - entry.value,
        confidence=entry.confidence,
        ts=stamp,
    )
    return working, [change], notices, None, None


def clamp_need(value: float, descriptor: NeedDescriptor) -> float:
    """统一收拢：``[min_value, max_value]``（0 在任何写入路径上不可达，INV-2）。"""
    return max(float(descriptor.min_value), min(float(descriptor.max_value), float(value)))


def _with_version(episode: EpisodeRecord | None, version: int) -> EpisodeRecord | None:
    """把 episode 的 ``state_version`` 同步到新状态版本。"""
    if episode is None:
        return None
    return replace(episode, state_version=version)


def _clamp_unit(value: float) -> float:
    """收拢到 [0,1]。"""
    return max(0.0, min(1.0, float(value)))


def _clamp_signed(value: float) -> float:
    """收拢到 [-1,1]（valence 保持符号）。"""
    return max(-1.0, min(1.0, float(value)))


def state_fingerprint(state: MotivationsState) -> str:
    """状态指纹（canonical JSON 串，供回放一致性/确定性断言）。"""
    return canonical_json(state.to_dict())

