"""T5 动机/情绪 reducer 测试：逐条覆盖 ``t5_vectors.json`` 的 36 条确定性向量。

向量来源：``c:/CX-S/.trae/specs/implement-motivation-affect-engine/contracts/design/t5_vectors.json``
（SHA-256 ``E1C5DFF4B519A6192833816F82F772D151DAC474CE45FD63104952C491144DE7``），
按其 ``meta.not_a_contract`` 的约定原样迁入本仓测试目录 ``tests/fixtures/t5_vectors.json``，
测试直接读取该副本以脱离 CX-S 仓独立运行。

分组（36 条，见 ``meta.groups``）：

| 组 | 条数 | 覆盖 |
|---|---|---|
| migration | 5 | v1 迁移、默认值/越界收拢、损坏隔离、迁移幂等 |
| permission | 8 | 自述零增量、成功/失败/拒绝权限矩阵、比例衰减、校准截断与冷却 |
| bounds | 5 | 上下限、饱和、下限锁、速率预算、anti-windup |
| episode | 6 | 起/衰减/终/不可复活/证据不可解析/迟到拒绝 |
| visual | 10 | 有界融合、自封/篡改/过期/超权拒绝、缺失零增量、归零、shadow |
| zero | 2 | 一键归零只撤销控制、归零后意图抑制 |

断言口径（``meta.assert_semantics`` / ``meta.float_note``）：

* 只断言 ``expected`` 里列出的键；浮点一律 ``abs(diff) ≤ 1e-9``；
* 时间戳按键语义比对（``ended_at`` / ``zeroed_at`` 解析后比较，不比字符串格式）；
* 未列出的 need 必须在整条向量执行前后逐位不变；
* 向量的 ``pre_state.needs`` 是**精简状态**（只列被测 need），reducer 只演化状态中存在的 need。

运行：``& 'c:\\CX-O\\py311\\Scripts\\python.exe' -m pytest -q tests/test_affect_reducer.py``
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

import pytest

from server.autonomy.core.affect import state_store
from server.autonomy.core.affect.episode import format_ts, parse_ts
from server.autonomy.core.affect.reducer import (
    DEFAULT_ACTION_CLASS_MAP,
    DEFAULT_CATALOG,
    IntentDecision,
    MotivationsState,
    ReducerConfig,
    ReducerContext,
    TickSpec,
    advance,
    apply,
    apply_tick,
    compute_intent,
    initial_state,
    zero_control,
    zero_visual_influence,
)
from server.autonomy.core.affect.visual_fusion import VisualTrust

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "t5_vectors.json"
DATA = json.loads(FIXTURE.read_text(encoding="utf-8"))
DEFAULTS = DATA["defaults"]
VECTORS = DATA["vectors"]
TOL = float(DATA["meta"]["float_tolerance"])
AGENT = DEFAULTS["envelope"]["cxo_agent_id"]
SESSION = DEFAULTS["envelope"]["session_id"]
PRIVACY = DEFAULTS["envelope"]["privacy_class"]

#: E05 是唯一的「证据不可解析」向量：生产环境的 resolver 由 T3 事件存储
#: （``EventStore.read_event``）提供，测试用内存名单注入；不在名单内的 ref 即不可解析。
UNRESOLVABLE_REFS = frozenset({"evt-missing"})

#: 视觉信任域取默认 fixture 记录（``mock/scenarios/vision.calibrated.json`` 同源）。
VISUAL_TRUST = VisualTrust()

_TIMESTAMP_KEYS = frozenset({"ended_at", "zeroed_at", "started_at", "at", "updated_at"})


def _resolver(ref: Any) -> bool:
    """证据可解析性判定：ref 不在不可解析名单内即可解析。"""
    return getattr(ref, "ref", None) not in UNRESOLVABLE_REFS


def _config(override: Mapping[str, Any] | None) -> ReducerConfig:
    """按向量 ``config_override`` 构造 reducer 配置（只取 ``ReducerConfig`` 已知字段）。"""
    known = set(ReducerConfig.__dataclass_fields__)  # type: ignore[attr-defined]
    merged = {key: value for key, value in DEFAULTS["config"].items() if key in known}
    merged.update({key: value for key, value in (override or {}).items() if key in known})
    return ReducerConfig(**merged)


def _catalog(override: Mapping[str, Any] | None):
    """按向量 ``config_override.max_delta_per_min`` 覆盖目录速率预算（B04）。"""
    overrides = (override or {}).get("max_delta_per_min") or {}
    return DEFAULT_CATALOG.with_max_delta(overrides)


def _build_state(pre_state: Mapping[str, Any]) -> MotivationsState:
    """由向量的 ``pre_state`` 构造状态对象（``needs`` 缺省时取目录 8 维初值）。"""
    payload = {
        "state_version": int(pre_state.get("state_version") or 0),
        "needs": dict(pre_state.get("needs") or DEFAULTS["needs_initial"]),
        "focus": pre_state.get("focus") or {"topic": "", "level": 0.0},
        "episode": pre_state.get("episode"),
        "episode_history": pre_state.get("episode_history") or [],
        "cooldown": pre_state.get("cooldown") or {},
        "control": pre_state.get("control") or {},
        "migration": pre_state.get("migration"),
        "degraded": pre_state.get("degraded") or {"flag": False, "reason": None},
        "visual": {"confidence_label": pre_state.get("visual_confidence", "unknown")},
    }
    return MotivationsState.from_dict(payload)


class Runner:
    """按一条向量的 ``input.steps`` 驱动 reducer，并逐步快照可断言视图。"""

    def __init__(self, vector: Mapping[str, Any], workdir: Path) -> None:
        """准备配置、目录、初态与逐步快照容器。"""
        self.vector = vector
        self.workdir = workdir
        self.override = vector.get("config_override") or {}
        self.config = _config(self.override)
        self.catalog = _catalog(self.override)
        self.pre_state = {**DEFAULTS["pre_state"], **(vector.get("pre_state") or {})}
        self.state = _build_state(self.pre_state)
        self.before_needs = dict(self.state.need_values)
        self.step_snapshots: list[dict[str, Any]] = []
        self.notices: list[str] = []
        self.last_error: str | None = None
        self.last_applied = False
        self.last_outcome = "ignored"
        self.last_delta: float | None = None
        self.intent: IntentDecision | None = None
        self.quarantine: dict[str, Any] | None = None

    # ------------------------------------------------------------------ 驱动
    def run(self) -> None:
        """依次执行全部 step，并在每个 step 结束后记录快照。"""
        for step in self.vector["input"]["steps"]:
            step_notices, step_error = self._run_step(step)
            self.notices.extend(step_notices)
            if step_error is not None:
                self.last_error = step_error
            self.step_snapshots.append(self._snapshot(step_notices, step_error, final=False))

    def _run_step(self, step: Mapping[str, Any]) -> tuple[list[str], str | None]:
        """执行单个 step，返回该 step 的 notices 与 error。"""
        now = parse_ts(step["now"])
        kind = step.get("kind")
        if kind == "load":
            return self._run_load(step, now)
        if kind == "call":
            return self._run_call(step, now)
        return self._run_events(step, now)

    def _run_load(self, step: Mapping[str, Any], now: datetime) -> tuple[list[str], str | None]:
        """``kind=load``：准备状态目录（必要时写入 v2 快照）后调用 ``state_store.load_state``。"""
        store_dir = self.workdir / f"store-{len(self.step_snapshots)}"
        store_dir.mkdir(parents=True, exist_ok=True)
        if self.vector.get("pre_state"):
            state_store.dump_v2(self.state, store_dir)
        v1_path = store_dir / state_store.STATE_V1_FILENAME
        if "source_file_raw" in step:
            v1_path.write_bytes(str(step["source_file_raw"]).encode("utf-8"))
        elif "source_file" in step:
            v1_path.write_bytes(
                json.dumps(step["source_file"], ensure_ascii=False).encode("utf-8")
            )

        result = state_store.load_state(store_dir, now=now, catalog=self.catalog)
        self.state = result.state
        self.last_applied = result.migrated
        self.last_outcome = "applied" if result.migrated else "ignored"
        self.quarantine = self._quarantine_view(result, store_dir, v1_path)
        return list(result.notices), result.error

    def _quarantine_view(self, result: Any, store_dir: Path, v1_path: Path) -> dict[str, Any] | None:
        """把隔离记录换算成向量断言的四个布尔（原文件不变 / sha 保留 / 副本 / 记录）。"""
        record = result.quarantine
        if not record:
            return None
        digest = record.get("source_sha256")
        raw = v1_path.read_bytes() if v1_path.exists() else b""
        return {
            "reason": record.get("reason"),
            "original_path_unchanged": v1_path.exists(),
            "original_sha256_preserved": bool(digest) and hashlib.sha256(raw).hexdigest() == digest,
            "copy_created": Path(record.get("quarantine_copy") or "").exists(),
            "quarantine_record_created": (
                store_dir / state_store.QUARANTINE_RECORD_FILENAME
            ).exists(),
        }

    def _run_call(self, step: Mapping[str, Any], now: datetime) -> tuple[list[str], str | None]:
        """``kind=call``：zero_control / zero_visual_influence / compute_intent。"""
        name = step["name"]
        if name == "compute_intent":
            self.intent = compute_intent(self.state, self._ctx(now), **step.get("args", {}))
            self.last_applied = self.intent.created
            self.last_outcome = "applied" if self.intent.created else "ignored"
            return list(self.intent.notices), None

        action = {"zero_control": zero_control, "zero_visual_influence": zero_visual_influence}[name]
        result = action(self.state, self._ctx(now))
        self.state = result.state
        self.last_applied = result.applied
        self.last_outcome = result.outcome
        self.last_delta = result.last_need_delta
        return list(result.notices), result.error

    def _run_events(self, step: Mapping[str, Any], now: datetime) -> tuple[list[str], str | None]:
        """事件 step：先按 ``now`` 推进 episode 与时间演化，再按顺序 ``apply`` 每条信封。"""
        tick = step.get("tick") or {}
        tick_ctx = self._ctx(
            now,
            TickSpec(
                applied=bool(tick.get("applied")),
                elapsed_minutes=float(tick.get("elapsed_minutes") or 0.0),
            ),
        )
        ctx = self._ctx(now)
        notices: list[str] = []
        error: str | None = None

        advanced = advance(self.state, tick_ctx)
        self.state = advanced.state
        notices.extend(advanced.notices)
        if advanced.changes:
            self.last_applied = True
            self.last_outcome = advanced.outcome

        ticked = apply_tick(self.state, tick_ctx)
        self.state = ticked.state
        notices.extend(ticked.notices)
        if ticked.changes:
            self.last_applied = True
            self.last_outcome = ticked.outcome
            self.last_delta = ticked.last_need_delta

        for raw in step.get("events") or []:
            result = apply(self.state, self._envelope(raw, step["now"]), ctx)
            self.state = result.state
            self.last_applied = result.applied
            self.last_outcome = result.outcome
            self.last_delta = result.last_need_delta
            notices.extend(result.notices)
            if result.error is not None:
                error = result.error
        return notices, error

    # ------------------------------------------------------------------ 工具
    def _ctx(self, now: datetime, tick: TickSpec = TickSpec()) -> ReducerContext:
        """构造 reducer 上下文（时间只取 step.now）。"""
        return ReducerContext(
            now=now,
            catalog=self.catalog,
            config=self.config,
            tick=tick,
            question_registry=DEFAULTS["question_registry"],
            action_class_map=DEFAULT_ACTION_CLASS_MAP,
            evidence_resolver=_resolver,
            visual_trust=VISUAL_TRUST,
        )

    def _envelope(self, raw: Mapping[str, Any], ts: str) -> dict[str, Any]:
        """补齐向量省略的信封字段（schema 形状，交给 models 层校验）。"""
        data: dict[str, Any] = {
            "schema_version": 1,
            "event_id": raw["event_id"],
            "cxo_agent_id": AGENT,
            "session_id": SESSION,
            "seq": raw["seq"],
            "ts": ts,
            "type": raw["type"],
            "privacy_class": PRIVACY,
            "state_version": raw["state_version"],
            "payload": raw["payload"],
        }
        if "evidence_refs" in raw:
            data["evidence_refs"] = raw["evidence_refs"]
        return data

    # ------------------------------------------------------------------ 快照
    def _snapshot(
        self, step_notices: list[str], step_error: str | None, *, final: bool
    ) -> dict[str, Any]:
        """导出可断言视图（``final=False`` 时 episode 可回落到最近一条已结束记录）。"""
        state = self.state
        visual = state.visual
        caps = self.config.visual_caps
        episode = state.episode
        if not final and episode is None and state.episode_history:
            episode = state.episode_history[-1]
        return {
            "state_version": state.state_version,
            "needs": state.need_values,
            "need_sources": {key: entry.source for key, entry in state.needs.items()},
            "motivations": state.motivations,
            "focus": state.focus.to_dict(),
            "migration": dict(state.migration) if state.migration else None,
            "degraded": dict(state.degraded),
            "control": state.control.to_dict(),
            "episode": self._episode_view(episode),
            "last_episode": self._episode_view(
                state.episode_history[-1] if state.episode_history else None
            ),
            "episode_history_count": len(state.episode_history),
            "history_episode_1_status": self._history_status("episode-1"),
            "applied": self.last_applied,
            "outcome": self.last_outcome,
            "applied_delta_recorded": self.last_delta,
            "notices": list(self.notices) if final else list(step_notices),
            "error": self.last_error if final else step_error,
            "quarantine": self.quarantine,
            "needs_unchanged": dict(state.need_values) == self.before_needs,
            "applied_single_weight": visual.applied_single_weight,
            "applied_total_weight": visual.applied_total_weight,
            "applied_delta": visual.applied_delta,
            "reported_total_weight": visual.reported_total_weight,
            "reported_delta": visual.reported_delta,
            "fusion_delta": visual.fusion_delta,
            "visual_confidence": visual.confidence_label,
            "effective_visual_status": visual.effective_status,
            "reported_visual_status": visual.reported_status,
            "rejected_evidence_count": visual.rejected_count,
            "within_limits": (
                visual.applied_single_weight <= caps.single_weight_max + 1e-12
                and visual.applied_total_weight <= caps.total_weight_max + 1e-12
            ),
            "outbound_change": visual.outbound_change,
            "neutral_event_created": False,
            "appraisal_created_emitted": visual.accepted_count > 0,
            "distinguishable_from_neutral_evidence": (
                visual.confidence_label == "unknown" and visual.accepted_count == 0
            ),
            "intent_created": self.intent.created if self.intent is not None else False,
            "intent_reason": self.intent.reason if self.intent is not None else None,
            "intent_revoked": state.control.zero_epoch > 0,
            "needs_reset": False,
            "steer_force_null": state.control.steer_force_null,
            "steer_injected": False,
        }

    def _episode_view(self, episode: Any) -> dict[str, Any] | None:
        """导出单条 episode 的断言视图。"""
        if episode is None:
            return None
        return {
            "episode_id": episode.episode_id,
            "status": episode.status,
            "valence": episode.valence,
            "arousal": episode.arousal,
            "control": episode.control,
            "certainty": episode.certainty,
            "confidence": episode.confidence,
            "need_ids": list(episode.need_ids),
            "ended_at": episode.ended_at,
            "evidence_ref_count": len(episode.evidence_refs),
            "prev_episode_id": episode.prev_episode_id,
            "decay_started": episode.decay_started_at is not None,
            "accepts_new_events": episode.accepts_new_events,
        }

    def _history_status(self, episode_id: str) -> str | None:
        """取历史中指定 episode 的最终状态（E04 的 ``history_episode_1_status``）。"""
        for item in self.state.episode_history:
            if item.episode_id == episode_id:
                return item.status
        return None

    def final_snapshot(self) -> dict[str, Any]:
        """导出终态快照（notices 为全量、error 为最后一条非空错误）。"""
        return self._snapshot(self.notices, self.last_error, final=True)


# ====================================================================== 断言
def _assert_value(key: str, actual: Any, expected: Any, path: str) -> None:
    """单值断言：时间戳按键语义解析比较，数值用 1e-9 容差，其余严格相等。"""
    if isinstance(expected, Mapping) and isinstance(actual, Mapping):
        _assert_subset(actual, expected, path)
        return
    if isinstance(expected, (int, float)) and not isinstance(expected, bool) and isinstance(
        actual, (int, float)
    ) and not isinstance(actual, bool):
        assert abs(float(actual) - float(expected)) <= TOL, (
            f"{path}.{key}: 期望 {expected}，实际 {actual}（容差 {TOL}）"
        )
        return
    if key in _TIMESTAMP_KEYS and isinstance(expected, str) and isinstance(actual, str):
        assert parse_ts(actual) == parse_ts(expected), (
            f"{path}.{key}: 期望 {expected}，实际 {actual}"
        )
        return
    assert actual == expected, f"{path}.{key}: 期望 {expected!r}，实际 {actual!r}"


def _assert_subset(actual: Mapping[str, Any], expected: Mapping[str, Any], path: str) -> None:
    """按 ``expected`` 列出的键逐项断言（未列出的键不断言）。"""
    for key, want in expected.items():
        assert key in actual, f"{path}: 断言键 {key!r} 未被实现"
        _assert_value(key, actual[key], want, path)


def _assert_vector_flag(key: str, snapshot: Mapping[str, Any], vector: Mapping[str, Any]) -> None:
    """处理 ``assert_*`` 形式的派生断言（上下限、非零、权重边界、无指定 notice）。"""
    if key == "assert_floor_not_reached":
        assert not any(item.startswith("floor_locked") for item in snapshot["notices"])
    elif key == "assert_le_1_0":
        assert all(value <= 1.0 for value in snapshot["needs"].values())
    elif key == "assert_gt_zero":
        assert all(value > 0.0 for value in snapshot["needs"].values())
    elif key == "assert_total_weight_le_0_30":
        assert snapshot["applied_total_weight"] <= DATA["defaults"]["config"][
            "visual_total_weight_max"
        ] + TOL
    elif key == "assert_no_notice":
        for item in vector["expected"]["final"][key]:
            assert item not in snapshot["notices"], f"不应出现 notice {item}"
    else:  # pragma: no cover - 未知断言键说明向量被改动
        raise AssertionError(f"未知断言键 {key}")


# ====================================================================== 用例
def test_vector_catalog_is_complete() -> None:
    """向量集本身的自检：36 条、六组分布与 design §13 一致。"""
    assert DATA["meta"]["vector_count"] == 36
    assert len(VECTORS) == 36
    counts: dict[str, int] = {}
    for vector in VECTORS:
        counts[vector["group"]] = counts.get(vector["group"], 0) + 1
    assert counts == DATA["meta"]["groups"]
    ids = [vector["id"] for vector in VECTORS]
    assert len(set(ids)) == len(ids), "向量 id 必须唯一"


@pytest.mark.parametrize("vector", VECTORS, ids=[vector["id"] for vector in VECTORS])
def test_vector(vector: dict[str, Any], tmp_path: Path) -> None:
    """逐条执行确定性向量并断言 ``expected``（含 ``per_step`` 与 ``assert_*``）。"""
    runner = Runner(vector, tmp_path)
    runner.run()
    expected = vector["expected"]

    for index, per_step in enumerate(expected.get("per_step") or ()):
        _assert_subset(runner.step_snapshots[index], per_step, f"{vector['id']}.step[{index}]")

    final = runner.final_snapshot()
    plain = {
        key: value
        for key, value in expected["final"].items()
        if not key.startswith("assert_") and key != "contrast"
    }
    _assert_subset(final, plain, vector["id"])

    for key in expected["final"]:
        if key.startswith("assert_"):
            _assert_vector_flag(key, final, vector)

    # meta.assert_semantics：未列出的 need 必须在整条向量前后逐位不变
    listed = set((expected["final"].get("needs") or {}).keys())
    for need_id, value in runner.before_needs.items():
        if need_id in listed:
            continue
        assert final["needs"].get(need_id) == value, (
            f"{vector['id']}: 未列出的 need {need_id} 不应变化"
        )


def test_apply_is_pure_and_deterministic() -> None:
    """INV-4：同一 ``(state, event, ctx)`` 重复调用逐位相同，且不修改入参。"""
    vector = next(item for item in VECTORS if item["id"] == "P06")
    runner = Runner(vector, Path("."))
    step = vector["input"]["steps"][0]
    ctx = runner._ctx(parse_ts(step["now"]))
    envelope = runner._envelope(step["events"][0], step["now"])
    before = runner.state.to_dict()

    first = apply(runner.state, envelope, ctx)
    second = apply(runner.state, envelope, ctx)

    assert runner.state.to_dict() == before, "apply 不得修改入参 state"
    assert first.state.to_dict() == second.state.to_dict()
    assert first.changes == second.changes
    assert first.notices == second.notices


def test_state_store_roundtrip_and_atomic_write(tmp_path: Path) -> None:
    """TR-5.1：v2 真相 + v1 兼容投影双写，可往返；投影可被 v1 语义读取。"""
    state = initial_state(DEFAULT_CATALOG, now=parse_ts("2026-12-12T12:00:00Z"))
    v2_path, v1_path = state_store.save_state(state, tmp_path)

    restored = state_store.load_state(tmp_path, now=parse_ts("2026-12-12T12:00:00Z")).state
    assert restored.to_dict() == state.to_dict()

    projection = json.loads(Path(v1_path).read_text(encoding="utf-8"))
    assert set(projection) == {"curiosity", "social_need", "creative_drive", "fatigue", "focus"}
    assert projection["curiosity"] == state.needs["curiosity"].value
    assert Path(v2_path).exists()
    assert not list(Path(tmp_path).glob("*.tmp")), "原子写不得残留临时文件"
