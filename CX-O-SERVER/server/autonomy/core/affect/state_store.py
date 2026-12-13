"""T5 状态持久化：v1 → v2 迁移、损坏文件隔离、原子写（双文件投影）。

实现依据 ``contracts/design/t5_reducer.md`` §8（v1 迁移映射）、§9（损坏文件隔离）、
§10（与 v1 差异表）与 ``spec.md`` AC-2。

硬约束：

* ``motivation_state_v2.json`` 是**唯一真相**；``motivation_state.json`` 只是 v1 兼容投影，
  不得反向覆盖（INV-6）。写序固定「先 v2、后 v1 投影」，两次独立原子写。
* 迁移幂等：``migration != null`` 时**不再读** v1 文件（即使它仍在）。
* 损坏文件**原样保留**（sha256 不变）、有隔离副本与 ``quarantine`` 记录、有 ``degraded_reason``；
  不覆盖、不删除、不"修复后继续"（INV-9）。
* 所有写盘经 ``server.autonomy._atomic_io.atomic_write_json``（同目录临时文件 + fsync + os.replace）。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from server.autonomy._atomic_io import atomic_write_json

from .episode import format_ts
from .reducer import (
    DEFAULT_CATALOG,
    FocusState,
    MotivationsState,
    NeedEntry,
    NeedsCatalog,
    clamp_need,
    initial_state,
)

STATE_V2_FILENAME = "motivation_state_v2.json"
STATE_V1_FILENAME = "motivation_state.json"
QUARANTINE_RECORD_FILENAME = "motivation_state_v2.quarantine.json"

#: v1 ``load()`` 的字段默认值（与 ``motivation/state.py`` 逐字段等价）。
V1_DEFAULT_CURIOSITY = 0.20
V1_DEFAULT_SOCIAL_NEED = 0.20
V1_DEFAULT_CREATIVE_DRIVE = 0.20
V1_DEFAULT_FATIGUE = 0.0

#: v1 字段 → need_id（迁移一次性写入 ``source="migration"``）。
_V1_FIELDS: tuple[tuple[str, str], ...] = (
    ("curiosity", "curiosity"),
    ("social_need", "social_need"),
    ("creative_drive", "creative_drive"),
    ("fatigue", "fatigue"),
)

_V1_DEFAULTS = {
    "curiosity": V1_DEFAULT_CURIOSITY,
    "social_need": V1_DEFAULT_SOCIAL_NEED,
    "creative_drive": V1_DEFAULT_CREATIVE_DRIVE,
    "fatigue": V1_DEFAULT_FATIGUE,
}


@dataclass(frozen=True)
class LoadResult:
    """``load_state`` 的结果：新状态 + 审计信息（不抛异常，损坏按降级返回）。"""

    state: MotivationsState
    notices: tuple[str, ...] = ()
    error: str | None = None
    migrated: bool = False
    quarantine: Mapping[str, Any] | None = None


def load_state(
    store_dir: str | Path,
    *,
    now: datetime | None = None,
    catalog: NeedsCatalog = DEFAULT_CATALOG,
) -> LoadResult:
    """读取/迁移动机状态。

    优先级：v2 文件（真相）→ v1 文件（一次性迁移）→ 目录初值。

    Args:
        store_dir: 状态目录（``motivation_state_v2.json`` / ``motivation_state.json`` 所在目录）。
        now: 迁移时间源（缺省取系统 UTC，仅 I/O 层使用）。
        catalog: needs 目录（迁移时补齐新增四维初值）。
    """
    directory = Path(store_dir)
    moment = now or datetime.now(timezone.utc)
    v2_path = directory / STATE_V2_FILENAME
    v1_path = directory / STATE_V1_FILENAME

    if v2_path.exists():
        raw = v2_path.read_bytes()
        try:
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, Mapping):
                raise ValueError("顶层必须是对象")
            state = MotivationsState.from_dict(data)
        except (ValueError, TypeError, UnicodeDecodeError) as exc:
            return _corrupt(directory, v2_path, raw, "schema_invalid", moment, str(exc), catalog, moment)
        return LoadResult(state=state, notices=(), error=None, migrated=False)

    if not v1_path.exists():
        return LoadResult(state=initial_state(catalog, now=moment), notices=(), error=None)

    raw = v1_path.read_bytes()
    try:
        source = json.loads(raw.decode("utf-8"))
        if not isinstance(source, Mapping):
            raise ValueError("v1 顶层必须是对象")
    except (ValueError, TypeError, UnicodeDecodeError) as exc:
        return _corrupt(
            directory, v1_path, raw, "json_decode_error", moment, str(exc), catalog, moment
        )

    state, notices = migrate_v1(source, now=moment, catalog=catalog, source_sha256=_sha256(raw))
    return LoadResult(state=state, notices=tuple(notices), error=None, migrated=True)


def migrate_v1(
    source: Mapping[str, Any],
    *,
    now: datetime,
    catalog: NeedsCatalog = DEFAULT_CATALOG,
    source_sha256: str = "",
) -> tuple[MotivationsState, list[str]]:
    """把 v1 ``motivation_state.json`` 映射为 v2 状态（纯函数，一次性、幂等由调用方保证）。

    映射规则（design §8.1）：

    * 四维取值 ``clamp(v, min_value, max_value)``；源文件缺键按 v1 ``load()`` 默认值补齐并记
      ``v1_field_defaulted:{field}``；
    * 超出 v1 值域 ``[0,1]`` 的值记 ``v1_value_clamped:{field}``（``fatigue=0.0 → 0.02`` 属 v1
      自身构造收拢，**不**记为语义变更）；
    * 新增四维取目录 ``initial_value``；``focus`` 去首尾空白，缺失记 ``v1_focus_absent``；
    * 缺 ``focus`` 的提示属信息类，**越界收拢类告警优先独占**（已有 ``v1_value_clamped``
      时不再附加，向量 M03 的口径）；
    * 无任何告警时记一条 ``v1_migrated``。
    """
    stamp = format_ts(now)
    needs: dict[str, NeedEntry] = {}
    notices: list[str] = []

    for field_name, need_id in _V1_FIELDS:
        descriptor = catalog[need_id]
        if field_name in source:
            raw_value = source[field_name]
            try:
                value = float(raw_value)
            except (TypeError, ValueError):
                value = _V1_DEFAULTS[field_name]
                notices.append(f"v1_field_defaulted:{field_name}")
            else:
                if value < 0.0 or value > 1.0:
                    notices.append(f"v1_value_clamped:{field_name}")
        else:
            value = _V1_DEFAULTS[field_name]
            notices.append(f"v1_field_defaulted:{field_name}")
        needs[need_id] = NeedEntry(
            need_id=need_id,
            value=clamp_need(value, descriptor),
            confidence=1.0,
            source="migration",
            updated_at=stamp,
        )

    for need_id in catalog.ordered_ids():
        if need_id in needs:
            continue
        descriptor = catalog[need_id]
        needs[need_id] = NeedEntry(
            need_id=need_id,
            value=clamp_need(descriptor.initial_value, descriptor),
            confidence=1.0,
            source="migration",
            updated_at=stamp,
        )

    focus_raw = source.get("focus")
    if isinstance(focus_raw, Mapping):
        focus = FocusState(
            topic=str(focus_raw.get("topic") or "").strip(),
            level=max(0.0, min(1.0, float(focus_raw.get("level") or 0.0))),
        )
    else:
        focus = FocusState()
        # 越界收拢类告警优先独占：已报告数值被改写时不再附加"缺 focus"的信息类提示
        if not any(item.startswith("v1_value_clamped") for item in notices):
            notices.append("v1_focus_absent")

    migration = {"from_schema": "v1", "at": stamp, "source_sha256": source_sha256}
    state = MotivationsState(
        state_version=1,
        needs=needs,
        focus=focus,
        migration=migration,
    )
    return state, notices or ["v1_migrated"]


def dump_v2(state: MotivationsState, store_dir: str | Path) -> str:
    """只写 v2 真相文件（原子写），返回路径。"""
    directory = Path(store_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / STATE_V2_FILENAME
    atomic_write_json(path, state.to_dict())
    return str(path)


def save_state(state: MotivationsState, store_dir: str | Path) -> tuple[str, str]:
    """写 v2 真相 + v1 兼容投影（先 v2 后 v1，两次原子写）。

    Returns:
        ``(v2_path, v1_path)``。崩溃恢复以 v2 为准（下次启动会补写投影，INV-6）。
    """
    v2_path = dump_v2(state, store_dir)
    directory = Path(store_dir)
    v1_path = directory / STATE_V1_FILENAME
    atomic_write_json(v1_path, state.legacy_projection())
    return v2_path, str(v1_path)


def _corrupt(
    directory: Path,
    source: Path,
    raw: bytes,
    reason: str,
    moment: datetime,
    detail: str,
    catalog: NeedsCatalog,
    now: datetime,
) -> LoadResult:
    """隔离损坏文件并降级到目录初值（原文件原样保留，不覆盖不删除）。"""
    directory.mkdir(parents=True, exist_ok=True)
    digest = _sha256(raw)
    stamp = moment.strftime("%Y%m%dT%H%M%SZ")
    copy_path = directory / f"motivation_state_v2.corrupt-{stamp}-{digest[:8]}.json"
    copy_path.write_bytes(raw)
    record = {
        "reason": reason,
        "detail": detail,
        "source_path": str(source),
        "source_sha256": digest,
        "quarantine_copy": str(copy_path),
        "quarantined_at": format_ts(moment),
    }
    atomic_write_json(directory / QUARANTINE_RECORD_FILENAME, record)
    state = initial_state(catalog, now=now)
    state = _with_degraded(state, "state_corrupt_quarantined")
    return LoadResult(
        state=state,
        notices=("state_quarantined",),
        error="state_corrupt_quarantined",
        migrated=False,
        quarantine=record,
    )


def _with_degraded(state: MotivationsState, reason: str) -> MotivationsState:
    """把状态标记为降级（不递增 state_version：这是加载期标记，不是事件变更）。"""
    from dataclasses import replace

    return replace(state, degraded={"flag": True, "reason": reason})


def _sha256(raw: bytes) -> str:
    """返回字节串的 SHA-256 小写 hex。"""
    return hashlib.sha256(raw).hexdigest()
