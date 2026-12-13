"""T5 appraisal→episode 状态机：``active → decaying → ended``（ended 为终态，不可复活）。

依据 ``contracts/design/t5_reducer.md`` §5 与 ``t5_vectors.json`` 的 ``episode`` 组实现：

* 衰减由**调用方给出的 ``now``** 驱动，与 ``ctx.tick.applied`` 解耦 —— 没有事件推进时间也照样衰减；
  本模块不读系统时钟、不做 I/O（纯函数）。
* ``decay_base`` 在进入 ``decaying`` 时**一次性快照**，此后每次衰减都从快照按
  ``0.5 ** (elapsed / half_life)`` 重算，避免"逐次相乘"累积误差（E02 → E03 的
  ``0.5 * 0.5^6 = 0.0078125`` 即依赖该口径）。
* 边界口径（由向量固定）：
  - ``active → decaying``：``now - last_evidence_at`` **严格大于** ``quiet_s``
    （恰好 60s 仍算 active，见 V01/V09/V10 的 pre_state 情形）；
  - ``decaying → ended``：``now - decay_started_at`` **大于等于** ``end_s``，
    或幅度触底（``|valence| < 0.02 且 arousal < 0.05``）。
* ``episode_id`` 由 ``episode-{n}`` 单调派生（不使用 UUID/时间戳）；``ended`` 后再来的证据
  必须新建 id 并记 ``prev_episode_id``（lineage）。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

from .models import EvidenceRef, normalize_timestamp

#: 参与衰减的全场数值（valence 为有符号量，衰减只乘幅度、不跨零翻转）。
DECAY_FIELDS: tuple[str, ...] = ("valence", "arousal", "control", "certainty", "confidence")

#: 幅度触底判据（design §5 表格：``|valence|<0.02 且 arousal<0.05``）。
LOW_VALENCE = 0.02
LOW_AROUSAL = 0.05


def parse_ts(value: str) -> datetime:
    """把 RFC3339 串解析为带 UTC 时区的 ``datetime``（本模块唯一的解析入口）。"""
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_ts(moment: datetime) -> str:
    """把 ``datetime`` 归一为定宽 UTC 串（与 T3 ``normalize_timestamp`` 同口径）。"""
    return normalize_timestamp(moment.astimezone(timezone.utc).isoformat())


def decay_factor(elapsed_s: float, half_life_s: float) -> float:
    """半衰期因子 ``0.5 ** (elapsed / half_life)``（elapsed ≤ 0 时为 1.0）。"""
    if elapsed_s <= 0.0 or half_life_s <= 0.0:
        return 1.0
    return 0.5 ** (elapsed_s / half_life_s)


@dataclass(frozen=True)
class EpisodeRecord:
    """一条 episode：schema ``episode`` 的必填字段 + reducer 侧派生字段。

    派生字段（``prev_episode_id`` / ``last_evidence_at`` / ``decay_started_at`` / ``decay_base``）
    是状态机运行所需，不属于 schema 契约；``to_dict`` 输出 schema 形状时**不**混入派生字段，
    由 ``to_state_dict`` 另行保存。
    """

    episode_id: str
    cxo_agent_id: str
    state_version: int
    started_at: str
    valence: float
    arousal: float
    control: float
    certainty: float
    confidence: float
    status: str
    evidence_refs: tuple[EvidenceRef, ...] = ()
    need_ids: tuple[str, ...] = ()
    updated_at: str | None = None
    ended_at: str | None = None
    prev_episode_id: str | None = None
    last_evidence_at: str | None = None
    decay_started_at: str | None = None
    decay_base: Mapping[str, float] | None = None
    appraisal: Mapping[str, Any] | None = None

    # ---------------------------------------------------------------- 视图
    @property
    def accepts_new_events(self) -> bool:
        """是否还能吸收新证据（``ended`` 为终态，禁止复活）。"""
        return self.status != "ended"

    def to_dict(self) -> dict[str, Any]:
        """导出 schema ``episode`` 形状（派生字段不进入契约形状）。"""
        data: dict[str, Any] = {
            "episode_id": self.episode_id,
            "cxo_agent_id": self.cxo_agent_id,
            "state_version": self.state_version,
            "started_at": self.started_at,
            "valence": self.valence,
            "arousal": self.arousal,
            "control": self.control,
            "certainty": self.certainty,
            "confidence": self.confidence,
            "status": self.status,
            "evidence_refs": [ref.to_dict() for ref in self.evidence_refs],
        }
        if self.need_ids:
            data["need_ids"] = list(self.need_ids)
        if self.updated_at is not None:
            data["updated_at"] = self.updated_at
        if self.ended_at is not None:
            data["ended_at"] = self.ended_at
        if self.appraisal is not None:
            data["appraisal"] = dict(self.appraisal)
        return data

    def to_state_dict(self) -> dict[str, Any]:
        """导出**状态持久化**形状（schema 形状 + reducer 派生字段）。"""
        data = self.to_dict()
        if self.prev_episode_id is not None:
            data["prev_episode_id"] = self.prev_episode_id
        if self.last_evidence_at is not None:
            data["last_evidence_at"] = self.last_evidence_at
        if self.decay_started_at is not None:
            data["decay_started_at"] = self.decay_started_at
        if self.decay_base is not None:
            data["decay_base"] = dict(self.decay_base)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "EpisodeRecord":
        """从 schema 形状或状态持久化形状构造（派生字段缺省时按契约语义补齐）。"""
        refs = tuple(EvidenceRef.from_dict(item) for item in (data.get("evidence_refs") or ()))
        started_at = data.get("started_at") or format_ts(datetime.now(timezone.utc))
        base = data.get("decay_base")
        return cls(
            episode_id=str(data["episode_id"]),
            cxo_agent_id=str(data.get("cxo_agent_id") or ""),
            state_version=int(data.get("state_version") or 0),
            started_at=started_at,
            valence=float(data.get("valence") or 0.0),
            arousal=float(data.get("arousal") or 0.0),
            control=float(data.get("control") or 0.0),
            certainty=float(data.get("certainty") or 0.0),
            confidence=float(data.get("confidence") or 0.0),
            status=str(data.get("status") or "active"),
            evidence_refs=refs,
            need_ids=tuple(data.get("need_ids") or ()),
            updated_at=data.get("updated_at"),
            ended_at=data.get("ended_at"),
            prev_episode_id=data.get("prev_episode_id"),
            last_evidence_at=data.get("last_evidence_at") or started_at,
            decay_started_at=data.get("decay_started_at"),
            decay_base={k: float(v) for k, v in base.items()} if isinstance(base, Mapping) else None,
            appraisal=data.get("appraisal"),
        )


def build_episode(
    *,
    episode_id: str,
    cxo_agent_id: str,
    now: datetime,
    valence: float,
    arousal: float,
    control: float,
    certainty: float,
    confidence: float,
    need_ids: Sequence[str],
    evidence_refs: Sequence[EvidenceRef],
    prev_episode_id: str | None = None,
    appraisal: Mapping[str, Any] | None = None,
    state_version: int = 0,
) -> EpisodeRecord:
    """新建一条 ``active`` episode（``ended_at=null``、``last_evidence_at=now``）。"""
    stamp = format_ts(now)
    return EpisodeRecord(
        episode_id=episode_id,
        cxo_agent_id=cxo_agent_id,
        state_version=state_version,
        started_at=stamp,
        valence=_clamp_signed(valence),
        arousal=_clamp_unit(arousal),
        control=_clamp_unit(control),
        certainty=_clamp_unit(certainty),
        confidence=_clamp_unit(confidence),
        status="active",
        evidence_refs=tuple(evidence_refs),
        need_ids=tuple(need_ids),
        updated_at=stamp,
        ended_at=None,
        prev_episode_id=prev_episode_id,
        last_evidence_at=stamp,
        appraisal=dict(appraisal) if appraisal is not None else None,
    )


def merge_evidence(
    episode: EpisodeRecord,
    *,
    now: datetime,
    valence: float,
    arousal: float,
    certainty: float,
    confidence: float,
    need_ids: Sequence[str],
    evidence_refs: Sequence[EvidenceRef],
) -> EpisodeRecord:
    """同 episode 的新 appraisal 合并：按 ``confidence`` 加权，刷新证据链与时间戳。"""
    old_weight = max(episode.confidence, 1e-9)
    new_weight = max(confidence, 1e-9)
    total = old_weight + new_weight
    merged_refs = tuple(episode.evidence_refs) + tuple(evidence_refs)
    merged_needs = tuple(dict.fromkeys(tuple(episode.need_ids) + tuple(need_ids)))
    return replace(
        episode,
        valence=_clamp_signed(
            (episode.valence * old_weight + _clamp_signed(valence) * new_weight) / total
        ),
        arousal=_clamp_unit((episode.arousal * old_weight + _clamp_unit(arousal) * new_weight) / total),
        certainty=_clamp_unit(
            (episode.certainty * old_weight + _clamp_unit(certainty) * new_weight) / total
        ),
        confidence=_clamp_unit(
            (episode.confidence * old_weight + _clamp_unit(confidence) * new_weight) / total
        ),
        need_ids=merged_needs,
        evidence_refs=merged_refs,
        updated_at=format_ts(now),
        last_evidence_at=format_ts(now),
        status="active",
    )


def advance(
    episode: EpisodeRecord,
    now: datetime,
    *,
    quiet_s: float,
    end_s: float,
    half_life_s: float,
) -> tuple[EpisodeRecord | None, bool, tuple[str, ...]]:
    """推进 episode 的时间状态机（只由 ``now`` 驱动，与 tick 解耦）。

    Returns:
        ``(episode_or_none, changed, notices)``；``episode_or_none`` 为 ``None`` 表示已进入
        ``ended`` 终态，调用方应移入 ``episode_history``。``changed`` 为 False 时入参原样返回。
    """
    if episode.status == "ended":
        return episode, False, ()

    notices: list[str] = []
    current = episode

    if current.status == "active":
        last = parse_ts(current.last_evidence_at or current.started_at)
        idle = (now - last).total_seconds()
        if idle <= float(quiet_s):
            return episode, False, ()
        decay_started = last + _seconds(quiet_s)
        base = {name: float(getattr(current, name)) for name in DECAY_FIELDS}
        current = replace(
            current,
            status="decaying",
            decay_started_at=format_ts(decay_started),
            decay_base=base,
        )
        notices.append("episode_decaying")

    if current.status == "decaying":
        started = parse_ts(current.decay_started_at or current.last_evidence_at or current.started_at)
        elapsed = (now - started).total_seconds()
        base = current.decay_base or {name: float(getattr(current, name)) for name in DECAY_FIELDS}
        factor = decay_factor(elapsed, float(half_life_s))
        decayed = {name: _bound(name, base[name] * factor) for name in DECAY_FIELDS}
        ended = elapsed >= float(end_s) or (
            abs(decayed["valence"]) < LOW_VALENCE and decayed["arousal"] < LOW_AROUSAL
        )
        current = replace(
            current,
            valence=decayed["valence"],
            arousal=decayed["arousal"],
            control=decayed["control"],
            certainty=decayed["certainty"],
            confidence=decayed["confidence"],
            updated_at=format_ts(now),
            status="ended" if ended else "decaying",
            ended_at=format_ts(now) if ended else None,
        )
        if ended:
            notices.append("episode_ended")
            return current, True, tuple(notices)
        return current, True, tuple(notices)

    return current, False, ()


def _seconds(value: float) -> timedelta:
    """把秒数转为 ``timedelta``（保持 float 精度）。"""
    return timedelta(seconds=float(value))


def _bound(name: str, value: float) -> float:
    """按字段边界收拢（valence ∈ [-1,1]，其余 ∈ [0,1]）。"""
    if name == "valence":
        return _clamp_signed(value)
    return _clamp_unit(value)


def _clamp_unit(value: float) -> float:
    """收拢到 [0,1]。"""
    return max(0.0, min(1.0, float(value)))


def _clamp_signed(value: float) -> float:
    """收拢到 [-1,1]（保持符号，不跨零翻转）。"""
    return max(-1.0, min(1.0, float(value)))
