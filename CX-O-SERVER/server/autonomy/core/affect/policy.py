"""T8 CX-O 侧仲裁与策略：启停闸门求交 + 十三条优先序 + decision/delivery 分离。

口径来源（只读）：

* ``contracts/design/t8_arbitration.md`` §2.2（启停闸门求交）、§2.3~§2.4（有效影响公式与
  28 例真值表）、§2.6（shadow 零出站的单一构造点）、§3.1~§3.4（仲裁输入/输出、P01~P13、
  四态语义）、§3.3.1（``switch_requires_enabled`` 开关级拒绝）、§9（INV-T8-*）。
* ``contracts/core/motivation_v2.pyi::AffectPolicy.arbitrate``：形参与返回信封。
* ``contracts/core/errors.md``：38 码 + 六值 ``retry``（**不新增码**）。
* ``contracts/core/motivation_v2_config.schema.json``：``mode`` 四值、四开关默认 false、
  ``intent_ttl_s`` ≤30、``intent_max_delta_per_min`` ≤0.5、``cx_agent_mapping`` 空表=禁止注入。

约束（写死，实现即契约）：

1. **纯函数**：无 I/O、无网络、不读 wall clock（时间只取入参 ``now``）、不修改入参，
   同一 ``(input, config)`` 任意次调用逐位相同。
2. **闸门单点求交**：``resolve_effective_mode`` 是本模块唯一的求交实现；``arbitrate``
   要么接收已求交的 ``effective_mode`` / ``mode_cause``，要么在入口调用一次该函数，
   **绝不二次求交**（双算会让 ``audit.mode_forced_off`` 与 ``delivery`` 分叉）。
3. **decision 与 delivery 正交**：``shadow`` 下仲裁结论可以是 ``accept``，但
   ``delivery=withheld_shadow``，于是出站恒为基线同一对象。
4. **不新增错误码**：``policy_mode_off`` / ``policy_zeroed`` / ``policy_insufficient_evidence``
   / ``policy_downscaled`` / ``policy_switch_disabled`` / ``switch_requires_enabled``
   均为 policy 层内部词，不写入 ``errors.md``，HTTP 层不得当成新码输出。
5. **排除清单是白名单**：§2.5 的 11 条非角色入口由 :func:`entry_affect_allowed` 拒绝注入，
   清单外默认纳入（fail-closed）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Sequence

from .episode import parse_ts
from .models import MotivationV2Error

#: 生效档位四值（``ext#/definitions/effectiveMode``）。
MODES: tuple[str, ...] = ("off", "observe", "shadow", "enabled")

#: 求交原因四值（与 ``effectiveMode.cause`` 逐字一致）。
MODE_CAUSES: tuple[str, ...] = ("enabled_false", "auto_start_false", "mode_off", "ok")

#: 仲裁四态（互斥，不可互相顶替）。
DECISIONS: tuple[str, ...] = ("accept", "downgrade", "reject", "expire")

#: 出站投递五态（不新增枚举：gate 强制关闭复用 ``withheld_mode_off``）。
DELIVERIES: tuple[str, ...] = (
    "sent",
    "withheld_shadow",
    "withheld_observe",
    "withheld_mode_off",
    "withheld_policy",
)

#: 四个开关（顺序写死，保证 ``switch_refusals`` 与出站通道顺序确定）。
SWITCHES: tuple[str, ...] = ("prompt_context", "tts", "steer", "visual_influence")

#: 十三条优先序编号（``audit.decision_path`` 的可复现取值域）。
DECISION_PATH: tuple[str, ...] = tuple(f"P{index:02d}" for index in range(1, 14))

#: policy 层内部词（不写入 ``errors.md``）。
SWITCH_REQUIRES_ENABLED = "switch_requires_enabled"
POLICY_MODE_OFF = "policy_mode_off"
POLICY_ZEROED = "policy_zeroed"
POLICY_INSUFFICIENT_EVIDENCE = "policy_insufficient_evidence"
POLICY_DOWNSCALED = "policy_downscaled"
POLICY_SWITCH_DISABLED = "policy_switch_disabled"

#: 证据不足门槛（与 ``t5 reducer`` 的 ``episode_start_confidence_min`` 同口径）。
EVIDENCE_CONFIDENCE_MIN = 0.30

#: 方向数量上限（``ext#/definitions/directionSelection.directions.maxItems``）。
MAX_DIRECTIONS = 16

#: 单轮变化率上限缺省值（``motivation_v2_config.schema.json#intent_max_delta_per_min``）。
DEFAULT_MAX_DELTA_PER_MIN = 0.5

#: §2.5 非角色请求排除清单（N-1~N-11）：key = 台账编号，value = 入口说明。
EXCLUDED_ENTRIES: Mapping[str, str] = {
    "N-1": "summary-agent（api/routers/chat.py:464 → _generate_chat_events）",
    "N-2": "memory-agent（api/routers/chat.py:355 → _generate_chat_events）",
    "N-3": "memory-chat（api/routers/memory_chat.py → core/memory/conversation.py generate）",
    "N-4": "记忆二级/归档/情绪/图谱（core/memory/secondary_router.py 等）",
    "N-5": "上下文/工具摘要（api/routers/context.py、core/tools/summary_tools.py）",
    "N-6": "Dream 后台生成/总结/确认（autonomy/dream/*）",
    "N-7": "打断分类（services/interrupt_llm.py）",
    "N-8": "弹幕审核（services/live_client.py → services/firewall.py，纯规则）",
    "N-9": "日记/反思（autonomy/reflection/diary/generator.py）",
    "N-10": "插件上下文 LLM（core/plugins/context.py PluginLLMContext.chat）",
    "N-11": "自主规划（autonomy/core/planner/action_planner.py）",
}


# ====================================================================== 启停闸门
def resolve_effective_mode(
    enabled: bool, auto_start: bool, configured_mode: str
) -> tuple[str, str, bool]:
    """求交启停闸门，返回 ``(effective_mode, cause, forced_off)``。

    与 ``compatibility_matrix.md`` §5 的求交表逐行一致；优先级
    ``enabled_false > auto_start_false > mode_off > ok``。

    Args:
        enabled: CX-O ``autonomy.enabled``（缺失按 ``False``，fail-closed）。
        auto_start: CX-O ``autonomy.auto_start``（缺失按 ``False``）。
        configured_mode: ``autonomy.motivation_v2.mode`` 配置原值（四值枚举）。

    Returns:
        ``(effective_mode, cause, forced_off)``：``effective_mode`` ∈ :data:`MODES`；
        ``cause`` ∈ :data:`MODE_CAUSES`；``forced_off`` 只在 gate 压平时为 ``True``
        （用户显式 ``mode=off`` 不算强制）。

    Raises:
        MotivationV2Error: ``motivation_event_invalid``（``configured_mode`` 不在四值枚举内）。
    """
    mode = str(configured_mode)
    if mode not in MODES:
        raise MotivationV2Error(
            "motivation_event_invalid",
            f"configured_mode 必须是 {MODES} 之一，实际 {configured_mode!r}",
            "no",
            {"field": "mode"},
        )
    if not enabled:
        return "off", "enabled_false", True
    if not auto_start:
        return "off", "auto_start_false", True
    if mode == "off":
        return "off", "mode_off", False
    return mode, "ok", False


def effective_mode_record(
    effective_mode: str, configured_mode: str, cause: str, forced_off: bool
) -> dict[str, Any]:
    """组装 ``ext#/definitions/effectiveMode`` 形状（供跨仓下发/审计核对）。"""
    return {
        "effective_mode": str(effective_mode),
        "configured_mode": str(configured_mode),
        "cause": str(cause),
        "forced_off": bool(forced_off),
    }


def entry_affect_allowed(entry: str | None) -> bool:
    """该调用点是否允许注入动机（§2.5：排除是白名单，不是默认态）。

    Args:
        entry: 入口台账编号（``"N-1"``..``"N-11"``）或角色入口名；``None`` 视为未标注。

    Returns:
        ``False`` 表示该入口永不携带动机段与 ``steer``；清单外一律 ``True``（fail-closed）。
    """
    if entry is None:
        return True
    return str(entry) not in EXCLUDED_ENTRIES


# ====================================================================== 出站构造
def build_outbound(
    baseline: Mapping[str, Any], patch: Mapping[str, Any] | None
) -> Any:
    """单一出站构造点：无补丁时返回 ``baseline`` **同一对象**。

    ``delivery != sent`` 时必须传 ``patch=None``，从而 ``out is baseline``（比"内容相等"
    更强：键序、浮点格式化、时间戳都不会漂移）。
    """
    if patch is None:
        return baseline
    merged = dict(baseline)
    merged.update(patch)
    return merged


# ====================================================================== 仲裁入口
def arbitrate(
    *,
    agent_id: str = "",
    session_id: str = "",
    turn_id: str = "",
    generation_round: int = 1,
    state_version: int = 0,
    episode: Mapping[str, Any] | None = None,
    effective_mode: str | None = None,
    mode_cause: str | None = None,
    grants: Mapping[str, Any] | None = None,
    enabled: bool | None = None,
    auto_start: bool | None = None,
    configured_mode: str | None = None,
    intent: Mapping[str, Any] | None = None,
    needs: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    control: Mapping[str, Any] | None = None,
    capabilities: Mapping[str, Any] | None = None,
    breaker: Mapping[str, Any] | None = None,
    cx_agent_mapping: Mapping[str, Any] | None = None,
    authorization_revoked: bool = False,
    intent_issue_ledger: Mapping[str, Any] | None = None,
    visual_evidence: Mapping[str, Any] | None = None,
    has_image: bool = False,
    baseline: Mapping[str, Any] | None = None,
    now: datetime | str | None = None,
    entry: str | None = None,
    capability_age_ms: int | None = None,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """仲裁一轮 affect 结果与方向意图（纯函数，首个命中即返回）。

    Args:
        agent_id / session_id / turn_id / generation_round: 调用上下文（T11 编排注入）。
        state_version: T5 reducer 推进后的状态版本。
        episode: ``episode`` schema 形状的只读快照；``None`` 表示无 episode（走 P11）。
        effective_mode: §2.2 求交结果；缺省时由 ``enabled`` / ``auto_start`` /
            ``configured_mode`` 在入口调用一次 :func:`resolve_effective_mode` 得到。
        mode_cause: 求交原因；与 ``effective_mode`` 同时给出，否则一并重算。
        grants: 四开关的用户授权位（``prompt_context`` / ``tts`` / ``steer`` /
            ``visual_influence``）。
        enabled / auto_start / configured_mode: CX-O 配置快照（仅在未给求交结果时使用）。
        intent: ``ext#/definitions/intent`` 只读快照。
        needs: 8 项 need 只读快照（list 或 ``{need_id: need}``）。
        control: T5 ``ControlBlock`` 快照（``zero_epoch`` / ``steer_force_null`` 等）。
        capabilities: CX-S 能力缓存快照（``None`` 视为未命中）。
        breaker: 熔断快照 ``{"state": ..., "consecutive_failures": ...}``；缺失视为 ``closed``。
        cx_agent_mapping: ``cxo_agent_id → integer ≥1`` 显式映射；空表=禁止注入。
        authorization_revoked: 授权是否已撤回（P03）。
        intent_issue_ledger: T8 自持进程内记账 ``intent_id → 签发时 zero_epoch``（P05）。
        visual_evidence: 视觉证据只读快照（``calibration_passed`` 等）。
        has_image: 本轮请求是否含图（P08 视觉 tap 能力判定）。
        baseline: v1 老路径已构造完成的出站容器（``messages`` / ``tts`` / ``steer``）。
        now: 唯一时间源（UTC）；缺省时不判定 TTL（调用方必须注入）。
        entry: 入口台账编号；命中 §2.5 排除清单时拒绝注入。
        capability_age_ms: 能力缓存年龄（审计用）。
        config: 配置快照（``intent_max_delta_per_min`` 等）。

    Returns:
        ``PolicyDecision`` 形状的 dict：``decision`` / ``delivery`` / ``reason_code`` /
        ``retry`` / ``intent_id`` / ``intent_version`` / ``state_version`` / ``steer`` /
        ``prompt_patch`` / ``tts_instruction`` / ``shadow_report`` / ``precheck_request`` /
        ``outbound`` / ``injected`` / ``audit``。

    Raises:
        MotivationV2Error: ``motivation_state_corrupt``（``effective_mode`` / ``mode_cause``
            不在取值域内，状态不可信）；``motivation_event_invalid``（``configured_mode``
            非法）。
    """
    cfg = dict(config or {})
    configured = str(configured_mode if configured_mode is not None else cfg.get("mode") or "shadow")

    # ① 闸门单点求交：要么接收求交结果，要么在入口算一次（不得两处各算一次）
    if effective_mode is None or mode_cause is None:
        effective, cause, forced_off = resolve_effective_mode(
            False if enabled is None else bool(enabled),
            False if auto_start is None else bool(auto_start),
            configured,
        )
    else:
        effective = str(effective_mode)
        cause = str(mode_cause)
        if effective not in MODES or cause not in MODE_CAUSES:
            raise MotivationV2Error(
                "motivation_state_corrupt",
                f"求交结果非法：effective_mode={effective_mode!r} mode_cause={mode_cause!r}",
                "no",
                {"effective_mode": str(effective_mode), "mode_cause": str(mode_cause)},
            )
        forced_off = cause in ("enabled_false", "auto_start_false")

    grant_map = {name: bool((grants or {}).get(name, False)) for name in SWITCHES}
    base: Mapping[str, Any] = baseline if baseline is not None else {}
    intent_data: Mapping[str, Any] = intent or {}
    intent_id = str(intent_data.get("intent_id") or "") or None
    intent_version = intent_data.get("intent_version")
    intent_version = int(intent_version) if isinstance(intent_version, int) else None
    path: list[str] = []
    refused: list[dict[str, Any]] = []

    # ② 开关级拒绝（§3.3.1）：P01 之前不填（off 下全部惰性），此处按模式逐个求交
    effective_switches = {name: False for name in SWITCHES}
    if effective != "off":
        for name in SWITCHES:
            if not grant_map[name]:
                continue
            if effective == "enabled":
                effective_switches[name] = True
            else:
                refused.append(
                    {"switch": name, "reason": SWITCH_REQUIRES_ENABLED, "mode": effective}
                )
    entry_allowed = entry_affect_allowed(entry)
    if not entry_allowed:
        effective_switches = {name: False for name in SWITCHES}
        refused = []

    ctl = dict(control or {})
    zero_epoch = int(ctl.get("zero_epoch") or 0)
    steer_force_null = bool(ctl.get("steer_force_null") or False)
    caps = dict(capabilities or {})
    breaker_state = str((breaker or {}).get("state") or "closed")
    evidence_min = float(cfg.get("evidence_confidence_min", EVIDENCE_CONFIDENCE_MIN))
    max_delta = float(cfg.get("intent_max_delta_per_min", DEFAULT_MAX_DELTA_PER_MIN))
    moment = _as_datetime(now)
    status = str(intent_data.get("status") or "active")
    selection = dict(intent_data.get("direction_selection") or {})
    directions = [dict(item) for item in (selection.get("directions") or ()) if isinstance(item, Mapping)]

    def finish(
        *,
        decision: str,
        delivery: str,
        reason: str,
        retry: str,
        steer: Mapping[str, Any] | None = None,
        prompt_patch: Mapping[str, Any] | None = None,
        tts_instruction: Mapping[str, Any] | None = None,
        shadow_report: Mapping[str, Any] | None = None,
        precheck_request: Mapping[str, Any] | None = None,
        outbound: Any = None,
        downgrade: Mapping[str, Any] | None = None,
        extra_audit: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """组装 ``PolicyDecision``（唯一返回点，保证字段齐备）。"""
        audit: dict[str, Any] = {
            "decision_path": list(path),
            "breaker_state": breaker_state,
            "capability_age_ms": capability_age_ms,
            "downgrade": dict(downgrade) if downgrade is not None else None,
            "effective_mode": effective,
            "configured_mode": configured,
            "mode_cause": cause,
            "forced_off": forced_off,
            "mode_forced_off": (
                {"configured_mode": configured, "cause": cause} if forced_off else None
            ),
            "switch_refusals": list(refused),
            "intent_status": status,
            "entry": entry,
            "entry_allowed": entry_allowed,
        }
        if extra_audit:
            audit.update(extra_audit)
        stolen = steer if (steer is not None and delivery == "sent") else None
        return {
            "decision": decision,
            "delivery": delivery,
            "reason_code": reason,
            "retry": retry,
            "intent_id": intent_id,
            "intent_version": intent_version,
            "state_version": int(state_version),
            "generation_round": int(generation_round),
            "steer": dict(stolen) if stolen is not None else None,
            "prompt_patch": dict(prompt_patch) if (prompt_patch is not None and delivery == "sent") else None,
            "tts_instruction": (
                dict(tts_instruction) if (tts_instruction is not None and delivery == "sent") else None
            ),
            "shadow_report": dict(shadow_report) if shadow_report is not None else None,
            "precheck_request": (
                dict(precheck_request) if precheck_request is not None else None
            ),
            "outbound": outbound,
            "injected": delivery == "sent",
            "audit": audit,
        }

    withheld = _withheld_delivery(effective)

    # ------------------------------------------------------------ P01 闸门/档位
    path.append(DECISION_PATH[0])
    if effective == "off":
        return finish(
            decision="reject",
            delivery="withheld_mode_off",
            reason=POLICY_MODE_OFF,
            retry="no",
            outbound=build_outbound(base, None),
        )

    # ------------------------------------------------------------ P02 intent 有效性
    path.append(DECISION_PATH[1])
    if intent is None or status != "active":
        return finish(
            decision="expire",
            delivery=withheld,
            reason="intent_expired",
            retry="rearbitrate",
            outbound=build_outbound(base, None),
        )

    # ------------------------------------------------------------ P03 授权撤回
    path.append(DECISION_PATH[2])
    if authorization_revoked:
        return finish(
            decision="reject",
            delivery=withheld,
            reason="privacy_authorization_required",
            retry="no",
            outbound=build_outbound(base, None),
        )

    # ------------------------------------------------------------ P04 agent 映射
    path.append(DECISION_PATH[3])
    cxo_agent_id = str(intent_data.get("cxo_agent_id") or agent_id)
    mapped_agent = dict(cx_agent_mapping or {}).get(cxo_agent_id) if cxo_agent_id else None
    if (
        not cxo_agent_id
        or not isinstance(mapped_agent, int)
        or isinstance(mapped_agent, bool)
        or mapped_agent < 1
    ):
        return finish(
            decision="reject",
            delivery=withheld,
            reason="agent_mapping_missing",
            retry="after_repair",
            outbound=build_outbound(base, None),
        )

    # ------------------------------------------------------------ P05 归零
    path.append(DECISION_PATH[4])
    issued_epoch = None
    if intent_issue_ledger is not None and intent_id is not None:
        raw_epoch = intent_issue_ledger.get(intent_id)
        issued_epoch = int(raw_epoch) if isinstance(raw_epoch, int) else None
    if steer_force_null or (issued_epoch is not None and issued_epoch < zero_epoch):
        return finish(
            decision="reject",
            delivery=withheld,
            reason=POLICY_ZEROED,
            retry="rearbitrate",
            outbound=build_outbound(base, None),
        )

    # ------------------------------------------------------------ P06 TTL
    path.append(DECISION_PATH[5])
    expires_at = _as_datetime(intent_data.get("expires_at"))
    if moment is not None and expires_at is not None and moment >= expires_at:
        return finish(
            decision="expire",
            delivery=withheld,
            reason="intent_expired",
            retry="rearbitrate",
            outbound=build_outbound(base, None),
        )

    # ------------------------------------------------------------ P07 version 前进
    path.append(DECISION_PATH[6])
    intent_state_version = intent_data.get("state_version")
    episode_version = (episode or {}).get("state_version")
    if (
        isinstance(intent_state_version, int)
        and intent_state_version < int(state_version)
    ) or (isinstance(episode_version, int) and episode_version > int(state_version)):
        return finish(
            decision="expire",
            delivery=withheld,
            reason="intent_state_version_stale",
            retry="rearbitrate",
            outbound=build_outbound(base, None),
        )

    # ------------------------------------------------------------ P08 模型/视觉能力
    path.append(DECISION_PATH[7])
    if caps.get("unsupported_model_for_affect"):
        return finish(
            decision="reject",
            delivery=withheld,
            reason="unsupported_model_for_affect",
            retry="no",
            outbound=build_outbound(base, None),
        )
    tap = dict(caps.get("tap") or {})
    if has_image and tap and not bool(tap.get("supported", True)):
        return finish(
            decision="reject",
            delivery=withheld,
            reason="visual_tap_unsupported",
            retry="no",
            outbound=build_outbound(base, None),
        )

    # ------------------------------------------------------------ P09 A10
    path.append(DECISION_PATH[8])
    a10_status = caps.get("a10_status") or dict(caps.get("a10") or {}).get("status")
    if a10_status in ("unavailable", "coverage_mismatch"):
        return finish(
            decision="reject",
            delivery=withheld,
            reason=("a10_unavailable" if a10_status == "unavailable" else "a10_coverage_mismatch"),
            retry="after_repair",
            outbound=build_outbound(base, None),
        )

    # ------------------------------------------------------------ P10 熔断
    path.append(DECISION_PATH[9])
    if breaker_state == "open":
        return finish(
            decision="reject",
            delivery="withheld_policy" if effective == "enabled" else withheld,
            reason="cx_s_unavailable",
            retry="same_request_limited",
            outbound=build_outbound(base, None),
        )

    # ------------------------------------------------------------ P11 证据不足
    path.append(DECISION_PATH[10])
    requested_any = any(grant_map.values())
    confidence = float((episode or {}).get("confidence") or 0.0)
    episode_status = str((episode or {}).get("status") or "active")
    insufficient = False
    if requested_any:
        if episode is None or episode_status in ("decaying", "ended") or confidence < evidence_min:
            insufficient = True
    if grant_map["steer"] and (str(selection.get("mode") or "none") == "none" or not directions):
        insufficient = True
    if insufficient:
        return finish(
            decision="downgrade",
            delivery=withheld,
            reason=POLICY_INSUFFICIENT_EVIDENCE,
            retry="rearbitrate",
            downgrade={
                "from": "accept",
                "to": "downgrade",
                "why": (
                    "episode_missing" if episode is None
                    else f"episode_{episode_status}" if episode_status in ("decaying", "ended")
                    else "confidence_below_min" if confidence < evidence_min
                    else "direction_selection_none"
                ),
            },
            outbound=build_outbound(base, None),
            extra_audit={"evidence": {"confidence": confidence, "episode_status": episode_status}},
        )

    # ------------------------------------------------------------ P12 越界裁切
    path.append(DECISION_PATH[11])
    steer_candidate = None
    downgrade = None
    if requested_any and grant_map["steer"]:
        steer_candidate, downgrade = _clamp_steer(
            intent_data, directions, max_delta=max_delta, state_version=int(state_version)
        )

    # ------------------------------------------------------------ P13 其余
    if downgrade is None:
        # 命中 P12（可裁到界内）时不再追加 P13：``decision_path`` 末位即唯一命中编号
        path.append(DECISION_PATH[12])
    decision = "downgrade" if downgrade is not None else "accept"
    reason = POLICY_DOWNSCALED if downgrade is not None else "ok"

    prompt_candidate = (
        _prompt_patch(episode, needs, intent_data) if grant_map["prompt_context"] else None
    )
    tts_candidate = _tts_instruction(episode) if grant_map["tts"] else None
    visual_report = _visual_report(visual_evidence) if grant_map["visual_influence"] else None
    visual_applied = bool(
        effective == "enabled"
        and effective_switches["visual_influence"]
        and dict(visual_evidence or {}).get("calibration_passed") is True
        and episode_status == "active"
    )

    precheck_request = None
    if (
        effective == "enabled"
        and entry_allowed
        and decision in ("accept", "downgrade")
        and effective_switches["steer"]
        and steer_candidate is not None
    ):
        precheck_request = _precheck_request(
            intent_data=intent_data,
            episode=episode,
            needs=needs,
            state_version=int(state_version),
            context={
                "agent_id": agent_id,
                "session_id": session_id,
                "turn_id": turn_id,
                "generation_round": int(generation_round),
            },
        )

    patch: dict[str, Any] = {}
    if effective == "enabled" and entry_allowed:
        if effective_switches["prompt_context"] and prompt_candidate is not None:
            patch["messages"] = _apply_prompt_patch(base.get("messages"), prompt_candidate)
        if effective_switches["tts"] and tts_candidate is not None:
            patch["tts"] = _apply_tts_patch(base.get("tts"), tts_candidate)
        if effective_switches["steer"] and steer_candidate is not None:
            patch["steer"] = steer_candidate

    if effective == "enabled":
        # 视觉通道没有独立的出站容器：`visual_applied` 为真时同样算"已投递"（融合侧生效），
        # 但出站 messages/TTS/steer 仍是基线同一对象（INV-T8-1 只约束未投递方向）。
        delivery = "sent" if (patch or visual_applied) else "withheld_policy"
    else:
        delivery = withheld
    outbound = build_outbound(base, patch or None)

    if reason == "ok":
        if not requested_any:
            if effective == "enabled":
                reason = POLICY_SWITCH_DISABLED
                delivery = "withheld_policy"
                outbound = build_outbound(base, None)
        elif refused:
            reason = SWITCH_REQUIRES_ENABLED

    shadow_report = None
    if effective == "shadow":
        shadow_report = {
            "prompt_candidate": prompt_candidate,
            "tts_candidate": tts_candidate,
            "intent_candidate": (
                _intent_candidate(steer_candidate, capabilities=caps) if grant_map["steer"] else None
            ),
            "diff": {
                "applied": False,
                "prompt_context": prompt_candidate is not None,
                "tts": tts_candidate is not None,
                "steer": steer_candidate is not None,
                "visual": visual_report is not None,
            },
            "visual": visual_report,
        }

    return finish(
        decision=decision,
        delivery=delivery,
        reason=reason,
        retry="no",
        steer=steer_candidate,
        prompt_patch=prompt_candidate,
        tts_instruction=tts_candidate,
        shadow_report=shadow_report,
        precheck_request=precheck_request,
        outbound=outbound,
        downgrade=downgrade,
        extra_audit={
            "effective_switches": dict(effective_switches),
            "visual_applied": visual_applied,
            "requested_switches": {name: grant_map[name] for name in SWITCHES},
        },
    )


class AffectPolicy:
    """``core/motivation_v2.pyi::AffectPolicy`` 的实现（薄委托，保持契约签名）。

    ``arbitrate`` 的关键字签名与存根逐字一致；§3.1 的其余仲裁输入（``intent`` /
    ``needs`` / ``control`` / ``capabilities`` / ``breaker`` 等）以 ``**context`` 透传，
    这样存根不变、实现可承载完整优先序。
    """

    def arbitrate(
        self,
        *,
        agent_id: str,
        session_id: str,
        turn_id: str,
        generation_round: int,
        state_version: int,
        episode: Mapping[str, Any] | None,
        effective_mode: str,
        mode_cause: str,
        grants: Mapping[str, bool],
        **context: Any,
    ) -> dict[str, Any]:
        """按存根签名仲裁一轮（语义同模块级 :func:`arbitrate`）。"""
        return arbitrate(
            agent_id=agent_id,
            session_id=session_id,
            turn_id=turn_id,
            generation_round=generation_round,
            state_version=state_version,
            episode=episode,
            effective_mode=effective_mode,
            mode_cause=mode_cause,
            grants=grants,
            **context,
        )


# ====================================================================== 内部工具
def _withheld_delivery(effective: str) -> str:
    """非 ``sent`` 的投递维度取值（§2.3 判定表）。"""
    if effective == "shadow":
        return "withheld_shadow"
    if effective == "observe":
        return "withheld_observe"
    if effective == "off":
        return "withheld_mode_off"
    return "withheld_policy"


def _as_datetime(value: Any) -> datetime | None:
    """把 ``datetime`` / RFC3339 串统一为 UTC ``datetime``（``None`` 原样返回）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else parse_ts(value.isoformat())
    return parse_ts(str(value))


def _clamp_steer(
    intent: Mapping[str, Any],
    directions: Sequence[Mapping[str, Any]],
    *,
    max_delta: float,
    state_version: int,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """把候选方向裁到界内，返回 ``(合法 spec, downgrade 记录或 None)``。

    三条越界（可裁则裁并留证，不可裁由调用方 ``reject``）：

    1. 方向数 > :data:`MAX_DIRECTIONS`（schema ``maxItems``）；
    2. 正反极同时出现（``bipolar_both_sides`` 的仲裁侧口径）；
    3. 单个方向 ``weight`` > ``intent_max_delta_per_min``（单轮变化率上限）。
    """
    kept = [dict(item) for item in directions]
    downgrade: dict[str, Any] | None = None

    if len(kept) > MAX_DIRECTIONS:
        downgrade = {
            "from": f"directions={len(kept)}",
            "to": f"directions={MAX_DIRECTIONS}",
            "why": "directions_exceeded",
        }
        kept = kept[:MAX_DIRECTIONS]

    polarities = {str(item.get("polarity") or "none") for item in kept}
    if downgrade is None and {"positive", "negative"} <= polarities:
        positive = [item for item in kept if str(item.get("polarity")) == "positive"]
        negative = [item for item in kept if str(item.get("polarity")) == "negative"]
        winner = "positive" if _weight_of(positive) >= _weight_of(negative) else "negative"
        dropped = [item for item in kept if str(item.get("polarity")) not in (winner, "none")]
        kept = [item for item in kept if str(item.get("polarity")) in (winner, "none")]
        downgrade = {
            "from": sorted(polarities),
            "to": winner,
            "why": "polarity_conflict",
        }
        del dropped

    if downgrade is None:
        for item in kept:
            weight = item.get("weight")
            if isinstance(weight, (int, float)) and float(weight) > max_delta:
                downgrade = {
                    "from": float(weight),
                    "to": max_delta,
                    "why": "delta_per_min_exceeded",
                }
                item["weight"] = max_delta
                break

    spec = {
        "intent_id": intent.get("intent_id"),
        "intent_version": intent.get("intent_version"),
        "state_version": int(state_version),
        "selection_mode": str((intent.get("direction_selection") or {}).get("mode") or "affect"),
        "directions": kept,
        "units": len(kept),
    }
    return spec, downgrade


def _weight_of(directions: Sequence[Mapping[str, Any]]) -> float:
    """方向集合的权重和（缺 ``weight`` 时按 1.0 计）。"""
    total = 0.0
    for item in directions:
        weight = item.get("weight")
        total += float(weight) if isinstance(weight, (int, float)) else 1.0
    return total


def _emotion_label(valence: float, arousal: float) -> str:
    """把 ``(valence, arousal)`` 压成稳定标签（仅用于提示词/TTS 提示，不作为状态真相）。"""
    if abs(valence) < 0.15:
        return "calm_high" if arousal >= 0.5 else "neutral"
    if valence > 0:
        return "positive_high" if arousal >= 0.5 else "positive_low"
    return "negative_high" if arousal >= 0.5 else "negative_low"


def _affect_block(episode: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """episode → ``{valence, arousal, control, certainty, confidence, label}`` 只读视图。"""
    if not episode:
        return None
    valence = float(episode.get("valence") or 0.0)
    arousal = float(episode.get("arousal") or 0.0)
    return {
        "episode_id": episode.get("episode_id"),
        "valence": valence,
        "arousal": arousal,
        "control": float(episode.get("control") or 0.0),
        "certainty": float(episode.get("certainty") or 0.0),
        "confidence": float(episode.get("confidence") or 0.0),
        "label": _emotion_label(valence, arousal),
    }


def _prompt_patch(
    episode: Mapping[str, Any] | None,
    needs: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None,
    intent: Mapping[str, Any],
) -> dict[str, Any] | None:
    """构造提示词候选（只读派生，不写回 episode/needs）。"""
    block = _affect_block(episode)
    if block is None:
        return None
    return {
        "source": "motivation_v2",
        "intent_id": intent.get("intent_id"),
        "intent_version": intent.get("intent_version"),
        "affect": block,
        "needs": _needs_snapshot(needs),
    }


def _needs_snapshot(
    needs: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """need 快照归一为 ``[{need_id, value}]``（顺序稳定，未知形状返回空表）。"""
    items: list[Mapping[str, Any]] = []
    if isinstance(needs, Mapping):
        for need_id, raw in needs.items():
            if isinstance(raw, Mapping):
                items.append({"need_id": raw.get("need_id", need_id), "value": raw.get("value")})
            else:
                items.append({"need_id": need_id, "value": raw})
    elif isinstance(needs, Sequence) and not isinstance(needs, (str, bytes)):
        items = [item for item in needs if isinstance(item, Mapping)]
    snapshot = [
        {"need_id": str(item.get("need_id")), "value": float(item.get("value") or 0.0)}
        for item in items
        if item.get("need_id")
    ]
    return sorted(snapshot, key=lambda row: row["need_id"])


def _tts_instruction(episode: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """构造 TTS 情绪参数候选（**不改变**"是否发声"，见 D-2 临时口径）。"""
    block = _affect_block(episode)
    if block is None:
        return None
    return {
        "source": "motivation_v2",
        "episode_id": block["episode_id"],
        "emotion": block["label"],
        "energy": block["arousal"],
        "steadiness": block["control"],
    }


def _visual_report(evidence: Mapping[str, Any] | None) -> dict[str, Any]:
    """视觉证据只进报告：``applied_delta`` 恒 0，只记 ``reported_weight``（INV-T8-12）。"""
    data = dict(evidence or {})
    return {
        "visual_status": str(data.get("visual_status") or "missing"),
        "calibration_passed": bool(data.get("calibration_passed") or False),
        "reported_weight": float(data.get("weight") or 0.0),
        "applied_delta": 0.0,
    }


def _intent_candidate(
    steer_candidate: Mapping[str, Any] | None, *, capabilities: Mapping[str, Any]
) -> dict[str, Any]:
    """``shadow_report.intent_candidate``：能力缓存未命中时记 ``unmapped``（§2.6 第 6 条）。"""
    if not capabilities:
        return {"status": "unmapped", "directions": [], "units": 0}
    if steer_candidate is None:
        return {"status": "empty", "directions": [], "units": 0}
    return {
        "status": "candidate",
        "intent_id": steer_candidate.get("intent_id"),
        "intent_version": steer_candidate.get("intent_version"),
        "directions": [dict(item) for item in steer_candidate.get("directions") or ()],
        "units": int(steer_candidate.get("units") or 0),
    }


def _precheck_request(
    *,
    intent_data: Mapping[str, Any],
    episode: Mapping[str, Any] | None,
    needs: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None,
    state_version: int,
    context: Mapping[str, Any],
) -> dict[str, Any]:
    """组装预检请求体（由编排层在仲裁返回后发出；**不含** ``steer_request_id``）。"""
    intent_out = {
        key: intent_data[key]
        for key in (
            "intent_id",
            "intent_version",
            "state_version",
            "cxo_agent_id",
            "episode_id",
            "direction_selection",
            "confidence",
            "ttl_s",
            "expires_at",
        )
        if key in intent_data
    }
    return {
        "intent": intent_out,
        "episode": dict(episode or {}),
        "needs": _needs_snapshot(needs),
        "state_version": int(state_version),
        "context": dict(context),
    }


def _apply_prompt_patch(messages: Any, patch: Mapping[str, Any]) -> Any:
    """把提示词候选并入基线 messages（不改基线对象，返回新列表）。

    基线为空时退化为单元素列表：动机段永不出现在 ``shadow`` 的出站容器里
    （``shadow`` 走 ``patch=None`` 分支，恒返回基线同一对象）。
    """
    block = dict(patch.get("affect") or {})
    content = (
        f"[affect] label={block.get('label')} valence={block.get('valence')} "
        f"arousal={block.get('arousal')} certainty={block.get('certainty')}"
    )
    entry = {"role": "system", "content": content, "source": "motivation_v2"}
    if isinstance(messages, Sequence) and not isinstance(messages, (str, bytes)):
        return [*messages, entry]
    if messages is None:
        return [entry]
    return [messages, entry]


def _apply_tts_patch(tts: Any, instruction: Mapping[str, Any]) -> Any:
    """把情绪参数并入基线 TTS payload（不改基线对象）；缺基线时退化为参数本身。"""
    if isinstance(tts, Mapping):
        merged = dict(tts)
        merged.update(
            {
                "emotion": instruction.get("emotion"),
                "energy": instruction.get("energy"),
                "steadiness": instruction.get("steadiness"),
                "affect_source": instruction.get("source"),
            }
        )
        return merged
    return dict(instruction)


__all__ = [
    "AffectPolicy",
    "DECISIONS",
    "DECISION_PATH",
    "DELIVERIES",
    "DEFAULT_MAX_DELTA_PER_MIN",
    "EVIDENCE_CONFIDENCE_MIN",
    "EXCLUDED_ENTRIES",
    "MAX_DIRECTIONS",
    "MODES",
    "MODE_CAUSES",
    "POLICY_DOWNSCALED",
    "POLICY_INSUFFICIENT_EVIDENCE",
    "POLICY_MODE_OFF",
    "POLICY_SWITCH_DISABLED",
    "POLICY_ZEROED",
    "SWITCHES",
    "SWITCH_REQUIRES_ENABLED",
    "arbitrate",
    "build_outbound",
    "effective_mode_record",
    "entry_affect_allowed",
    "resolve_effective_mode",
]
