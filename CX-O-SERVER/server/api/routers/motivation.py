"""T13a 动机/情绪界面与隐私端点（``/api/autonomy/affect/*`` 与 ``/api/autonomy/privacy/*``）。

上游口径（只读）：

* ``contracts/design/t13_ui_privacy.md`` §2.1（13 区块）、§6.4（A1–A11 共 11 端点）、
  §5.1（8 类授权）、§5.3（``deletionReceipt`` 五态）、§4.2（R1–R9 防伪硬规则）。
* ``affect/policy.py``：``resolve_effective_mode`` 是**唯一**求交实现，本模块只调用一次。
* ``affect/reducer.py``：``initial_state`` / ``DEFAULT_CATALOG``（8 项 needs 数值真相源，
  本模块不硬编码任何初值/冷却/上下限）。
* ``affect/calibration.py``：``calibration_passed`` 只能由服务端 G0–G8 门槛置位，
  本模块**永不采信**入站证据自称。
* ``cx_serve/affect.py``：``steerAck`` 的 ``applied / units / degraded`` 语义（T7 线路形态）。

硬约束（写死，实现即契约）：

1. **不伪造完成**：删除端点（A10/A11）只返回两仓聚合后的真实回执；``deleted`` 仅当
   ``cxo_delete_ok && cx_s_delete_ok && all_old_refs_unreadable`` 且 ``failures=[]``；
   对端不可达/超时只允许 ``pending_retry`` / ``failed``（``affect/deletion.py``）。
2. **生效只认 ack**：``applied && units>0 && degraded=false``，其余一律 ``False``/``None``。
3. **effective_egress 三态**：``None`` = 当前不可判定，不得降级成 ``False``。
4. **视觉 fail-closed**：没有服务端校准注册表可用时 ``calibration_passed`` 恒 ``False``。
5. **反馈无契约载体**（design §8-U4）：`event.type` 没有 feedback 类型，本端点只记录
   ``recorded=true`` 并显式回传 ``contract_gap``，不冒充 ``action.result``。
6. 本模块不写 ``public/``、不改 ``autonomy_config.schema.json``（mode/四开关是 CX-O
   私有设置，走独立 affect settings 端点）。
"""

from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from server.api.routers._pagination import clamp_pagination
from server.api.routers.admin import verify_admin_api_key
from server.autonomy._atomic_io import atomic_write_json
from server.autonomy.core.affect.deletion import (
    DELETION_SLO_TARGET_S,
    DeletionCoordinator,
    DeletionRequest as DeletionSpec,
)
from server.autonomy.core.affect.episode import format_ts, parse_ts
from server.autonomy.core.affect.models import DELETION_SCOPES, NEED_IDS, MotivationV2Error
from server.autonomy.core.affect.policy import MODES, SWITCHES, resolve_effective_mode
from server.autonomy.core.affect.reducer import DEFAULT_CATALOG, initial_state

logger = logging.getLogger(__name__)

router = APIRouter()

#: 8 类授权键（§5.1，逐项独立、默认最小）。
CONSENT_KEYS: tuple[str, ...] = (
    "text_observation",
    "asr_observation",
    "camera_capture",
    "screen_capture",
    "video_capture",
    "raw_media_retention",
    "visual_latent_retention",
    "research_export",
)

#: 授权默认值：仅 ``text_observation`` 为 True（沿用 v1 本地动机；§5.1 #1 备注"待确认"）。
DEFAULT_CONSENTS: Mapping[str, bool] = {
    key: (key == "text_observation") for key in CONSENT_KEYS
}

#: 反馈三档（§3.5）。**契约缺口**：`event.type` 无 feedback 类型（§8-U4）。
FEEDBACK_RATINGS: tuple[str, ...] = ("appropriate", "too_strong", "uncomfortable")

#: 设置默认值（mode 默认 shadow，四开关默认 false，与 `motivation_v2_config.schema.json` 同构）。
DEFAULT_SETTINGS: Mapping[str, Any] = {
    "mode": "shadow",
    "prompt_context_enabled": False,
    "tts_enabled": False,
    "steer_enabled": False,
    "visual_influence_enabled": False,
    "updated_at": None,
}

#: 开关名 → 设置字段名（顺序写死，与 `policy.SWITCHES` 一致）。
SWITCH_FIELDS: Mapping[str, str] = {
    "prompt_context": "prompt_context_enabled",
    "tts": "tts_enabled",
    "steer": "steer_enabled",
    "visual_influence": "visual_influence_enabled",
}

#: 视觉状态取值域（§2.1-B8）。
VISUAL_STATUSES: tuple[str, ...] = (
    "observed",
    "missing",
    "unknown",
    "uncalibrated",
    "calibrated",
)

#: 删除回执五态（§5.3；``deleted`` 之外的任何状态都不得显示"已删除"）。
DELETION_STATUSES: tuple[str, ...] = (
    "accepted",
    "propagating",
    "deleted",
    "failed",
    "pending_retry",
)

#: 反馈契约缺口说明（§8-U4）。
FEEDBACK_CONTRACT_GAP = "feedback_event_type_missing"


# ====================================================================== 运行时存储
def _utcnow() -> datetime:
    """当前 UTC 时间（本模块唯一时间源）。"""
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    """当前 UTC 定宽时间戳（与 T3 归一化同口径）。"""
    return format_ts(_utcnow())


def state_path() -> Path:
    """UI 侧持久化文件路径（``CXO_AFFECT_UI_STATE`` 可覆盖，默认 data/affect/ui_state.json）。"""
    override = os.environ.get("CXO_AFFECT_UI_STATE", "").strip()
    if override:
        return Path(override)
    server_root = Path(__file__).resolve().parents[3]
    return server_root / "data" / "affect" / "ui_state.json"


def _deep_merge_defaults(defaults: Mapping[str, Any], loaded: Mapping[str, Any]) -> Dict[str, Any]:
    """用默认值补齐已加载文档的缺失键（一层递归即可覆盖本模块结构）。"""
    merged: Dict[str, Any] = dict(defaults)
    for key, value in loaded.items():
        if isinstance(merged.get(key), dict) and isinstance(value, Mapping):
            merged[key] = _deep_merge_defaults(merged[key], value)
        else:
            merged[key] = value
    return merged


class MotivationUiStore:
    """界面/隐私侧的轻量状态容器（进程内单例 + 原子 JSON 落盘）。

    职责仅限"界面需要看到的投影 + 用户可改的设置"：不做动机计算（那是 T5 reducer）、
    不做仲裁（那是 T8 policy）、不落业务事件（那是 T3 event store）。T11/T12 编排层通过
    :func:`ingest_intent` / :func:`ingest_ack` / :func:`ingest_appraisal` / :func:`ingest_visual`
    把运行期事实投影进来。
    """

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else state_path()
        self._lock = threading.RLock()
        self._doc = self._load()

    # ------------------------------------------------------------ 持久化
    def _blank(self) -> Dict[str, Any]:
        state = initial_state(DEFAULT_CATALOG, now=_utcnow())
        return {
            "schema_version": 1,
            "settings": dict(DEFAULT_SETTINGS),
            "consents": {
                key: {"granted": DEFAULT_CONSENTS[key], "updated_at": None, "revoked_at": None}
                for key in CONSENT_KEYS
            },
            "state": {
                "state_version": state.state_version,
                "needs": {need_id: entry.to_dict() for need_id, entry in state.needs.items()},
                "focus": state.focus.to_dict(),
                "episode": None,
                "control": {"zero_epoch": 0, "steer_force_null": False, "zeroed_at": None},
            },
            "intent": None,
            "ack": None,
            "appraisal": None,
            "visual": None,
            "timeline": [],
            "feedback": [],
            "calibrations": [],
        }

    def _load(self) -> Dict[str, Any]:
        """读取落盘文档；缺失/损坏即回退默认（不抛错，坏档不覆盖）。"""
        blank = self._blank()
        try:
            import json

            raw = self.path.read_bytes().decode("utf-8")
            loaded = json.loads(raw)
            if not isinstance(loaded, Mapping):
                raise ValueError("顶层必须是对象")
        except FileNotFoundError:
            return blank
        except Exception as exc:  # noqa: BLE001 - 损坏文档只降级，不阻断端点
            logger.warning("affect UI 状态读取失败（已降级为默认值）: %s", exc)
            return blank
        return _deep_merge_defaults(blank, loaded)

    def _flush(self) -> None:
        """原子落盘（持锁调用）；失败只告警——UI 设置不因磁盘问题伪造成功。"""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(self.path, self._doc)
        except OSError as exc:
            logger.warning("affect UI 状态落盘失败: %s", exc)

    # ------------------------------------------------------------ 只读投影
    @property
    def doc(self) -> Dict[str, Any]:
        """当前文档快照（浅拷贝顶层，避免调用方改内部状态）。"""
        with self._lock:
            return {key: value for key, value in self._doc.items()}

    def settings(self) -> Dict[str, Any]:
        """设置快照（mode + 四开关 + updated_at）。"""
        with self._lock:
            return dict(self._doc["settings"])

    def consents(self) -> List[Dict[str, Any]]:
        """8 类授权快照（顺序固定为 :data:`CONSENT_KEYS`）。"""
        with self._lock:
            rows = self._doc["consents"]
            return [
                {
                    "consent_key": key,
                    "granted": bool(rows.get(key, {}).get("granted", DEFAULT_CONSENTS[key])),
                    "updated_at": rows.get(key, {}).get("updated_at"),
                    "revoked_at": rows.get(key, {}).get("revoked_at"),
                }
                for key in CONSENT_KEYS
            ]

    def state(self) -> Dict[str, Any]:
        """动机状态投影（state_version / needs / focus / episode / control）。"""
        with self._lock:
            return dict(self._doc["state"])

    def timeline(self) -> List[Dict[str, Any]]:
        """intent/A10/ack 时间线（新→旧）。"""
        with self._lock:
            return [dict(item) for item in self._doc["timeline"]]

    # ------------------------------------------------------------ 写入
    def update_settings(self, patch: Mapping[str, Any]) -> Dict[str, Any]:
        """局部更新设置并落盘（只接受白名单字段，值域由调用方校验）。"""
        with self._lock:
            current = dict(self._doc["settings"])
            for key, value in patch.items():
                if key in DEFAULT_SETTINGS and key != "updated_at":
                    current[key] = value
            current["updated_at"] = _now_iso()
            self._doc["settings"] = current
            self._flush()
            return dict(current)

    def update_consent(self, consent_key: str, granted: bool) -> Dict[str, Any]:
        """改写单项授权；撤回时记录 ``revoked_at``（刷新不得回到 True）。"""
        with self._lock:
            row = dict(self._doc["consents"].get(consent_key) or {})
            stamp = _now_iso()
            row["granted"] = bool(granted)
            row["updated_at"] = stamp
            row["revoked_at"] = None if granted else stamp
            self._doc["consents"][consent_key] = row
            self._flush()
            return {
                "consent_key": consent_key,
                "granted": bool(granted),
                "updated_at": row["updated_at"],
                "revoked_at": row["revoked_at"],
            }

    def is_source_authorized(self, consent_key: str) -> bool:
        """该来源是否已授权（未授权时调用方必须拒绝新写，不得当成"无情绪变化"）。"""
        with self._lock:
            row = self._doc["consents"].get(consent_key) or {}
            return bool(row.get("granted", DEFAULT_CONSENTS.get(consent_key, False)))

    def set_need_value(self, need_id: str, value: float, *, source: str = "manual") -> float:
        """写入单项 need 值（调用方负责 clamp），返回写入后的值。"""
        with self._lock:
            entry = dict(self._doc["state"]["needs"].get(need_id) or {})
            entry.update(
                {"need_id": need_id, "value": float(value), "source": source, "updated_at": _now_iso()}
            )
            entry.setdefault("confidence", 1.0)
            self._doc["state"]["needs"][need_id] = entry
            self._flush()
            return float(entry["value"])

    def bump_state_version(self) -> int:
        """推进 state_version（只增不减），返回新值。"""
        with self._lock:
            version = int(self._doc["state"].get("state_version") or 0) + 1
            self._doc["state"]["state_version"] = version
            return version

    def record_calibration(self, payload: Mapping[str, Any]) -> None:
        """追加一条 ``calibration.manual`` 投影（含冷却判据所需时间戳）。"""
        with self._lock:
            self._doc["calibrations"].append(dict(payload))
            self._flush()

    def last_calibration_at(self, need_id: str) -> Optional[datetime]:
        """该 need 最近一次手动校准时刻（无记录返回 None）。"""
        with self._lock:
            for row in reversed(self._doc["calibrations"]):
                if row.get("need_id") != need_id:
                    continue
                try:
                    return parse_ts(str(row.get("at")))
                except (TypeError, ValueError):
                    return None
            return None

    def record_feedback(self, payload: Mapping[str, Any]) -> None:
        """追加一条反馈记录（无事件载体，只留界面侧回执）。"""
        with self._lock:
            self._doc["feedback"].append(dict(payload))
            self._flush()

    def set_intent(self, intent: Optional[Mapping[str, Any]]) -> None:
        """记录当前 active intent 投影（``None`` 表示本轮无方向意图）。"""
        with self._lock:
            self._doc["intent"] = dict(intent) if intent is not None else None

    def set_ack(self, ack: Optional[Mapping[str, Any]]) -> None:
        """记录最近一次 steer ack（生效判据的唯一来源）。"""
        with self._lock:
            self._doc["ack"] = dict(ack) if ack is not None else None

    def set_appraisal(self, payload: Optional[Mapping[str, Any]]) -> None:
        """记录最近一次 ``appraisal.created`` 投影（概率/来源/降级）。"""
        with self._lock:
            self._doc["appraisal"] = dict(payload) if payload is not None else None

    def set_visual(self, evidence: Optional[Mapping[str, Any]]) -> None:
        """记录最近一次视觉证据投影（``visual_status`` 等，不断言已校准）。"""
        with self._lock:
            self._doc["visual"] = dict(evidence) if evidence is not None else None

    def set_episode(self, episode: Optional[Mapping[str, Any]]) -> None:
        """记录当前 episode 投影（``None`` = 无进行中 episode，不等于"中性"）。"""
        with self._lock:
            self._doc["state"]["episode"] = dict(episode) if episode is not None else None

    def push_timeline(self, item: Mapping[str, Any]) -> None:
        """把一条 intent→A10→ack 投影压入时间线（新记录在前）。"""
        with self._lock:
            self._doc["timeline"].insert(0, dict(item))

    def attach_ack(self, ack: Mapping[str, Any]) -> None:
        """把 ack 挂到对应 intent 的时间线行；找不到行时单独追加一行（不伪造 intent 段）。"""
        with self._lock:
            intent_id = str(ack.get("intent_id") or "")
            for item in self._doc["timeline"]:
                if intent_id and item.get("intent_id") != intent_id:
                    continue
                item["ack"] = dict(ack)
                return
            self._doc["timeline"].insert(
                0,
                {
                    "intent_id": intent_id or None,
                    "intent_version": ack.get("intent_version"),
                    "state_version": ack.get("state_version"),
                    "status": "ack_only",
                    "ttl_s": None,
                    "expires_at": None,
                    "candidate_execution_hash": ack.get("candidate_execution_hash"),
                    "a10": None,
                    "ack": dict(ack),
                    "at": str(ack.get("at") or _now_iso()),
                },
            )

    def apply_zero(self, reason: str) -> Dict[str, Any]:
        """立即归零：递增 ``zero_epoch`` + 置 ``steer_force_null`` + 失效 active intent。"""
        with self._lock:
            invalidated = self.mark_intents_superseded(reason)
            control = dict(self._doc["state"].get("control") or {})
            control["zero_epoch"] = int(control.get("zero_epoch") or 0) + 1
            control["steer_force_null"] = True
            control["zeroed_at"] = _now_iso()
            self._doc["state"]["control"] = control
            self._doc["state"]["state_version"] = int(
                self._doc["state"].get("state_version") or 0
            ) + 1
            self._flush()
            return {
                "state_version": int(self._doc["state"]["state_version"]),
                "invalidated_intents": invalidated,
                "at": control["zeroed_at"],
                "zero_epoch": control["zero_epoch"],
            }

    def mark_intents_superseded(self, reason: str) -> List[Dict[str, Any]]:
        """把 ``active`` 的 intent/时间线记录置为 ``superseded``，返回受影响清单（按 id 去重）。"""
        with self._lock:
            invalidated: List[Dict[str, Any]] = []
            seen: set[str] = set()

            def _invalidate(intent_id: str) -> None:
                """登记一条失效记录（同一 intent 只登记一次）。"""
                if intent_id in seen:
                    return
                seen.add(intent_id)
                invalidated.append({"intent_id": intent_id, "reason": reason})

            current = self._doc.get("intent")
            if isinstance(current, Mapping) and str(current.get("status") or "active") == "active":
                _invalidate(str(current.get("intent_id") or ""))
                self._doc["intent"] = None
            for item in self._doc["timeline"]:
                if str(item.get("status") or "") != "active":
                    continue
                item["status"] = "superseded"
                item["superseded_reason"] = reason
                _invalidate(str(item.get("intent_id") or ""))
            return invalidated


_STORE: Optional[MotivationUiStore] = None
_STORE_PATH_OVERRIDE: Optional[Path] = None


def get_store() -> MotivationUiStore:
    """返回模块级 store 单例（首次访问时按 :func:`state_path` 懒加载）。"""
    global _STORE
    if _STORE is None:
        _STORE = MotivationUiStore(_STORE_PATH_OVERRIDE or state_path())
    return _STORE


def set_store(store: Optional[MotivationUiStore], *, path: Path | str | None = None) -> None:
    """注入/重置 store（测试用；``None`` 表示下次访问重新懒加载）。"""
    global _STORE, _STORE_PATH_OVERRIDE
    _STORE = store
    if store is None:
        _STORE_PATH_OVERRIDE = Path(path) if path is not None else None


# ====================================================================== 删除协调器
def event_db_path() -> Path:
    """事件库路径（``CXO_AFFECT_EVENT_DB`` 可覆盖，默认 ``data/affect/events.db``）。"""
    override = os.environ.get("CXO_AFFECT_EVENT_DB", "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[3] / "data" / "affect" / "events.db"


def _default_coordinator() -> DeletionCoordinator:
    """装配默认删除协调器（本地事件库 + CX-S HTTP 客户端；对端不可达即 pending_retry）。"""
    from server.autonomy.core.affect.client import AffectClient
    from server.autonomy.core.affect.events import EventStore, load_motivation_v2_config

    base_url = os.environ.get("CXO_CX_S_BASE_URL", "").strip() or "http://127.0.0.1:8082"
    # 水位/缓冲来自 motivation_v2 配置（AC-1）：缺键回落 schema 默认 2000/1000
    return DeletionCoordinator(
        EventStore(event_db_path(), config=load_motivation_v2_config()),
        AffectClient(base_url=base_url),
    )


_COORDINATOR: Optional[DeletionCoordinator] = None


def get_deletion_coordinator() -> DeletionCoordinator:
    """返回删除协调器单例（首次访问时按默认装配懒加载）。"""
    global _COORDINATOR
    if _COORDINATOR is None:
        _COORDINATOR = _default_coordinator()
    return _COORDINATOR


def set_deletion_coordinator(coordinator: Optional[DeletionCoordinator]) -> None:
    """注入/重置删除协调器（测试用；``None`` 表示下次访问重新装配）。"""
    global _COORDINATOR
    _COORDINATOR = coordinator


# ====================================================================== 运行期注入面
def ingest_intent(intent: Mapping[str, Any]) -> None:
    """T11 编排层注入：本轮 intent 投影（含 ``status`` / ``state_version`` / ``expires_at``）。"""
    store = get_store()
    store.set_intent(intent)
    store.push_timeline(
        {
            "intent_id": str(intent.get("intent_id") or ""),
            "intent_version": intent.get("intent_version"),
            "state_version": intent.get("state_version"),
            "status": str(intent.get("status") or "active"),
            "ttl_s": intent.get("ttl_s"),
            "expires_at": intent.get("expires_at"),
            "candidate_execution_hash": intent.get("candidate_execution_hash"),
            "a10": dict(intent["a10"]) if isinstance(intent.get("a10"), Mapping) else None,
            "ack": None,
            "at": str(intent.get("at") or _now_iso()),
        }
    )


def ingest_ack(ack: Mapping[str, Any]) -> None:
    """T9/T11 注入：steer ack（``applied/units/degraded`` + 耗时 + 是否流已开始）。"""
    store = get_store()
    store.set_ack(ack)
    store.attach_ack(ack)


def ingest_appraisal(payload: Mapping[str, Any]) -> None:
    """T6/T11 注入：``appraisal.created`` 投影（来源/概率/降级）。"""
    get_store().set_appraisal(payload)


def ingest_visual(evidence: Optional[Mapping[str, Any]]) -> None:
    """T10/T11 注入：视觉证据投影（``visual_status`` / 权重 / 有效期）。"""
    get_store().set_visual(evidence)


def ingest_episode(episode: Optional[Mapping[str, Any]]) -> None:
    """T5 reducer 注入：当前 episode 投影（``None`` 表示无进行中 episode）。"""
    get_store().set_episode(episode)


# ====================================================================== 生效判定
def _autonomy_gate() -> tuple[bool, bool]:
    """读取 CX-O 启停闸门（``autonomy.enabled`` / ``auto_start``），缺失 fail-closed。"""
    try:
        from server.config import get_settings

        section = get_settings().config.autonomy
        return bool(getattr(section, "enabled", False)), bool(getattr(section, "auto_start", False))
    except Exception as exc:  # noqa: BLE001 - 配置不可读时一律视为关闭
        logger.warning("读取 autonomy 启停闸门失败（按 fail-closed 处理）: %s", exc)
        return False, False


def ack_applied(ack: Optional[Mapping[str, Any]]) -> bool:
    """生效判据：``applied && units>0 && degraded=false``（design §4.1 唯一口径）。"""
    if not isinstance(ack, Mapping):
        return False
    if ack.get("applied") is not True:
        return False
    units = ack.get("units")
    if not isinstance(units, int) or isinstance(units, bool) or units <= 0:
        return False
    return ack.get("degraded") is False


def _visual_projection(
    evidence: Optional[Mapping[str, Any]], *, calibration_passed: bool, calibration_source: str
) -> Dict[str, Any]:
    """把视觉证据投影为 B8 卡片的字段集（不自称校准通过，fail-closed）。"""
    data = dict(evidence or {})
    raw_status = str(data.get("visual_status") or ("missing" if not data else "unknown"))
    status = raw_status if raw_status in VISUAL_STATUSES else "unknown"
    expires_at = data.get("expires_at")
    expired = False
    if isinstance(expires_at, str) and expires_at:
        try:
            expired = _utcnow() >= parse_ts(expires_at)
        except (TypeError, ValueError):
            expired = True
    passed = bool(calibration_passed) and not expired
    if not data:
        status = "missing"
    elif not passed and status not in ("missing", "unknown"):
        status = "uncalibrated"
    return {
        "visual_status": status,
        "calibration_passed": passed,
        "calibration_source": calibration_source,
        "calibration_registry_version": data.get("calibration_registry_version"),
        "evaluation_set_version": data.get("evaluation_set_version"),
        "expires_at": expires_at,
        "expired": expired,
        "visual_single_weight": data.get("visual_single_weight"),
        "visual_total_weight": data.get("visual_total_weight"),
        "has_evidence": bool(data),
    }


def derive_effective_egress(
    *,
    effective_mode: str,
    settings: Mapping[str, Any],
    ack: Optional[Mapping[str, Any]],
    visual: Mapping[str, Any],
) -> Dict[str, Optional[bool]]:
    """四个开关的"实际出站"三态（``True`` 已生效 / ``False`` 未发出 / ``None`` 不可判定）。

    口径：非 ``enabled`` 模式一律 ``False``（shadow/observe/off 都零出站）；
    ``enabled`` 但开关未开 → ``False``；开关已开但缺少该通道的运行期记录 →
    ``None``（**不得**显示成"未注入"）。
    """
    enabled_mode = effective_mode == "enabled"
    egress: Dict[str, Optional[bool]] = {}
    for switch, field in SWITCH_FIELDS.items():
        if not enabled_mode or not bool(settings.get(field, False)):
            egress[switch] = False
            continue
        if switch == "steer":
            if ack is None:
                egress[switch] = None
            else:
                egress[switch] = ack_applied(ack)
        elif switch == "visual_influence":
            if not visual.get("has_evidence"):
                egress[switch] = None
            else:
                egress[switch] = bool(visual.get("calibration_passed"))
        else:
            # prompt_context / tts：界面侧没有逐轮出站记录 → 不可判定
            egress[switch] = None
    return egress


def _status_projection(store: MotivationUiStore) -> Dict[str, Any]:
    """组装 A1 响应（旧四维 + needs + focus + episode + 视觉 + 生效 + cause）。"""
    settings = store.settings()
    state = store.state()
    doc = store.doc
    enabled, auto_start = _autonomy_gate()
    configured_mode = str(settings.get("mode") or "shadow")
    try:
        effective_mode, cause, forced_off = resolve_effective_mode(
            enabled, auto_start, configured_mode
        )
    except Exception as exc:  # noqa: BLE001 - 配置非法按 fail-closed 显示
        logger.warning("模式求交失败（按 off 处理）: %s", exc)
        effective_mode, cause, forced_off = "off", "mode_off", False

    needs_rows = state.get("needs") or {}
    ordered = [need_id for need_id in DEFAULT_CATALOG.ordered_ids() if need_id in needs_rows]
    needs = [
        {
            "need_id": need_id,
            "value": float(needs_rows[need_id].get("value") or 0.0),
            "confidence": float(needs_rows[need_id].get("confidence") or 0.0),
            "source": str(needs_rows[need_id].get("source") or "migration"),
            "updated_at": str(needs_rows[need_id].get("updated_at") or ""),
        }
        for need_id in ordered
    ]
    motivations = {
        need_id: float(needs_rows[need_id].get("value") or 0.0)
        for need_id in ("curiosity", "social_need", "creative_drive", "fatigue")
        if need_id in needs_rows
    }
    episode = state.get("episode")
    if isinstance(episode, Mapping):
        evidence_refs = episode.get("evidence_refs") or []
        episode = {**dict(episode), "evidence_count": len(evidence_refs)}
    else:
        episode = None

    visual = _visual_projection(
        doc.get("visual"),
        calibration_passed=_calibration_checker(doc.get("visual")),
        calibration_source=_calibration_source(),
    )
    ack = doc.get("ack") if isinstance(doc.get("ack"), Mapping) else None
    degraded: List[str] = []
    if not visual.get("has_evidence"):
        degraded.append("visual_evidence_missing")
    elif not visual.get("calibration_passed"):
        degraded.append("visual_uncalibrated")
    if effective_mode == "off" and forced_off:
        degraded.append(f"mode_forced_off:{cause}")
    return {
        "state_version": int(state.get("state_version") or 0),
        "motivations": motivations,
        "needs": needs,
        "focus": dict(state.get("focus") or {"topic": "", "level": 0.0}),
        "episode": episode,
        "last_appraisal": dict(doc["appraisal"]) if isinstance(doc.get("appraisal"), Mapping) else None,
        "visual": visual,
        "effective_mode": effective_mode,
        "configured_mode": configured_mode,
        "cause": cause,
        "forced_off": bool(forced_off),
        "effective_egress": derive_effective_egress(
            effective_mode=effective_mode, settings=settings, ack=ack, visual=visual
        ),
        "last_intent": dict(doc["intent"]) if isinstance(doc.get("intent"), Mapping) else None,
        "last_ack": dict(ack) if ack is not None else None,
        "degraded_reasons": degraded,
    }


#: 视觉校准判据注入：默认不采信任何入站自称，返回 False。
_CALIBRATION_CHECKER: Optional[Any] = None
_CALIBRATION_SOURCE = "unavailable"


def set_visual_calibration_checker(checker: Optional[Any], *, source: str = "unavailable") -> None:
    """注入服务端校准判据（T10a registry 就绪后由装配层接；未注入 = 永不通过）。"""
    global _CALIBRATION_CHECKER, _CALIBRATION_SOURCE
    _CALIBRATION_CHECKER = checker
    _CALIBRATION_SOURCE = str(source or "unavailable")


def _calibration_source() -> str:
    """当前校准判据来源（``unavailable`` 表示服务端门槛未接入 → fail-closed）。"""
    return _CALIBRATION_SOURCE


def _calibration_checker(evidence: Optional[Mapping[str, Any]]) -> bool:
    """返回 ``calibration_passed``：只有注入的服务端门槛能给出 True。"""
    checker = _CALIBRATION_CHECKER
    if checker is None or not isinstance(evidence, Mapping):
        return False
    try:
        result = checker(dict(evidence))
    except Exception as exc:  # noqa: BLE001 - 门槛异常一律视为未通过
        logger.warning("视觉校准判据执行失败（按未通过处理）: %s", exc)
        return False
    return result is True


# ====================================================================== 请求模型
class SettingsPatch(BaseModel):
    """A4 局部更新体（任意子集；未提供字段不改）。"""

    mode: Optional[str] = None
    prompt_context_enabled: Optional[bool] = None
    tts_enabled: Optional[bool] = None
    steer_enabled: Optional[bool] = None
    visual_influence_enabled: Optional[bool] = None


class ResetRequest(BaseModel):
    """A5 归零请求体。"""

    reason: Optional[str] = None


class CalibrationRequest(BaseModel):
    """A6 手动 needs 调整请求体（``value`` 与 ``delta`` 二选一）。"""

    need_id: str
    value: Optional[float] = None
    delta: Optional[float] = None
    reason: Optional[str] = None
    confirmed_by_human: bool = False


class FeedbackRequest(BaseModel):
    """A7 反馈三档请求体（绑定当前 intent 版本）。"""

    rating: str
    intent_id: str
    intent_version: int
    reason: Optional[str] = None


class ConsentPatch(BaseModel):
    """A9 单项授权改写请求体。"""

    consent_key: str
    granted: bool


class DeletionCreateBody(BaseModel):
    """A10 删除请求体（T15 真实实现；``scope`` 词表与 ``deletionTombstonePayload`` 同源）。

    ``agent/session/episode`` 作用域需要 ``agent_id``（``agent`` 可直接用 ``target_id``）；
    ``export`` 作用域把 ``target_id`` 当 ``export_id``。``trace_id`` / ``request_ids`` /
    ``refs`` 是传播到 CX-S 的选择集（按 trace / request / ref 删除）。
    """

    scope: str
    target_id: Optional[str] = None
    agent_id: Optional[str] = None
    include_history: Optional[bool] = None
    trace_id: Optional[str] = None
    request_ids: Optional[List[str]] = None
    refs: Optional[List[str]] = None


# ====================================================================== 端点
@router.get("/autonomy/affect/status")
def get_affect_status():
    """A1：动机/情绪状态投影（旧四维 + needs + focus + episode + 视觉 + 生效 + cause）。

    与 ``GET /autonomy/status`` 并存而非改写它：``autonomy.py`` 不属本任务可写范围，
    因此 A1 以独立端点提供同一份投影（字段集与设计 §6.4-A1 一致）。
    """
    return _status_projection(get_store())


@router.get("/autonomy/affect/timeline")
def get_affect_timeline(limit: int = 20, offset: int = 0):
    """A2：intent → A10 → binding → ack 时间线（分页；只投影，不新增语义）。

    某段缺失时该段返回 ``null``（前端显示"当前不可判定"），**不**补默认值。
    """
    limit, offset = clamp_pagination(limit, offset)
    items = get_store().timeline()
    return {"items": items[offset : offset + limit], "total": len(items)}


@router.get("/autonomy/affect/settings")
def get_affect_settings():
    """A3：读取模式与四个生成影响开关（取值域同 ``motivation_v2_config.schema.json``）。"""
    return get_store().settings()


@router.put("/autonomy/affect/settings")
def update_affect_settings(
    patch: SettingsPatch, _: bool = Depends(verify_admin_api_key)
):
    """A4：局部更新模式/开关；非法 ``mode`` 返回 422（不做"就近取值"兜底）。"""
    payload = {key: value for key, value in patch.model_dump().items() if value is not None}
    if not payload:
        raise HTTPException(status_code=422, detail="无可更新字段")
    mode = payload.get("mode")
    if mode is not None and mode not in MODES:
        raise HTTPException(
            status_code=422,
            detail=f"非法 mode {mode!r}，可选 {list(MODES)}",
        )
    return get_store().update_settings(payload)


@router.post("/autonomy/affect/reset")
def reset_affect(body: ResetRequest, _: bool = Depends(verify_admin_api_key)):
    """A5：立即归零（递增 state_version + 把所有 active intent 置 superseded）。

    归零只撤销控制面（``steer_force_null``），不重置 needs（reducer §7 口径）；
    已发出的 steer 不承诺当轮撤销（返回 ``next_turn_only=true``）。
    """
    store = get_store()
    reason = (body.reason or "").strip() or "manual_requested"
    result = store.apply_zero(reason)
    return {**result, "next_turn_only": True}


@router.post("/autonomy/affect/calibration")
def submit_calibration(
    body: CalibrationRequest, _: bool = Depends(verify_admin_api_key)
):
    """A6：手动 needs 调整（``calibration.manual`` 投影，含冷却与人工确认门控）。

    失败一律不写状态、不回显"已生效"：非法 need/参数 → 422，冷却中 → 409。
    情绪（``valence``/``arousal``）无契约载体（§8-U2 首版只读），本端点不接受。
    """
    if body.need_id not in NEED_IDS:
        raise HTTPException(
            status_code=422, detail=f"非法 need_id {body.need_id!r}，可选 {list(NEED_IDS)}"
        )
    if (body.value is None) == (body.delta is None):
        raise HTTPException(status_code=422, detail="value 与 delta 必须且只能提供一个")
    descriptor = DEFAULT_CATALOG[body.need_id]
    if body.need_id == "safety" and not body.confirmed_by_human:
        raise HTTPException(
            status_code=422,
            detail="safety 手动调整需要显式确认（confirmed_by_human=true）",
        )

    store = get_store()
    state = store.state()
    entry = (state.get("needs") or {}).get(body.need_id) or {}
    before = float(entry.get("value") or 0.0)

    last_at = store.last_calibration_at(body.need_id)
    cooldown_s = int(descriptor.cooldown_s)
    if last_at is not None:
        elapsed = (_utcnow() - last_at).total_seconds()
        if elapsed < cooldown_s:
            raise HTTPException(
                status_code=409,
                detail={
                    "reason": "cooldown_active",
                    "need_id": body.need_id,
                    "cooldown_s": cooldown_s,
                    "remaining_s": round(cooldown_s - elapsed, 3),
                },
            )

    requested_delta = float(body.delta) if body.delta is not None else float(body.value) - before
    if abs(requested_delta) > float(descriptor.manual_offset_max) + 1e-9:
        raise HTTPException(
            status_code=422,
            detail={
                "reason": "manual_offset_exceeded",
                "need_id": body.need_id,
                "requested_delta": requested_delta,
                "manual_offset_max": float(descriptor.manual_offset_max),
            },
        )
    after = min(max(before + requested_delta, descriptor.min_value), descriptor.max_value)
    delta = round(after - before, 6)
    state_version = store.bump_state_version()
    store.set_need_value(body.need_id, after, source="manual")
    event_id = f"calib-{uuid4().hex}"
    store.record_calibration(
        {
            "need_id": body.need_id,
            "before": before,
            "after": after,
            "delta": delta,
            "reason": body.reason,
            "confirmed_by_human": bool(body.confirmed_by_human),
            "cooldown_s": cooldown_s,
            "state_version": state_version,
            "event_id": event_id,
            "at": _now_iso(),
        }
    )
    return {
        "need_id": body.need_id,
        "before": before,
        "after": after,
        "delta": delta,
        "cooldown_s": cooldown_s,
        "state_version": state_version,
        "event_id": event_id,
        "source": "manual",
    }


@router.post("/autonomy/affect/feedback")
def submit_feedback(body: FeedbackRequest, _: bool = Depends(verify_admin_api_key)):
    """A7：合适/过强/不适三档反馈（绑定当前 intent 版本；无 intent 时拒绝）。

    **契约缺口**：``event.type`` 无反馈类型（design §8-U4），因此响应显式带
    ``contract_gap``，且不得把反馈塞进 ``action.result``。
    """
    if body.rating not in FEEDBACK_RATINGS:
        raise HTTPException(
            status_code=422,
            detail=f"非法 rating {body.rating!r}，可选 {list(FEEDBACK_RATINGS)}",
        )
    store = get_store()
    intent = store.doc.get("intent")
    if not isinstance(intent, Mapping):
        raise HTTPException(
            status_code=409,
            detail={"reason": "no_active_intent", "rating": body.rating},
        )
    if str(intent.get("intent_id") or "") != body.intent_id or int(
        intent.get("intent_version") or 0
    ) != int(body.intent_version):
        raise HTTPException(
            status_code=409,
            detail={
                "reason": "intent_version_mismatch",
                "active_intent_id": intent.get("intent_id"),
                "active_intent_version": intent.get("intent_version"),
            },
        )
    at = _now_iso()
    event_id = f"feedback-{uuid4().hex}"
    store.record_feedback(
        {
            "rating": body.rating,
            "intent_id": body.intent_id,
            "intent_version": int(body.intent_version),
            "reason": body.reason,
            "at": at,
            "event_id": event_id,
        }
    )
    return {
        "recorded": True,
        "at": at,
        "event_id": event_id,
        "contract_gap": FEEDBACK_CONTRACT_GAP,
    }


@router.get("/autonomy/privacy/consents")
def get_consents():
    """A8：读取 8 类授权（逐项独立；读失败时前端必须显示"未知"，不得假装关闭）。"""
    store = get_store()
    return {
        "items": store.consents(),
        "version": int(store.doc.get("schema_version") or 1),
    }


@router.put("/autonomy/privacy/consents")
def update_consent(body: ConsentPatch, _: bool = Depends(verify_admin_api_key)):
    """A9：改写单项授权；撤回后该来源的新采集必须被拒（``is_source_authorized``）。"""
    if body.consent_key not in CONSENT_KEYS:
        raise HTTPException(
            status_code=422,
            detail=f"非法 consent_key {body.consent_key!r}，可选 {list(CONSENT_KEYS)}",
        )
    return get_store().update_consent(body.consent_key, body.granted)


def _deletion_spec_from_body(body: DeletionCreateBody) -> DeletionSpec:
    """把 A10 请求体映射为协调器的 :class:`DeletionSpec`（不做默认值猜测）。

    Raises:
        HTTPException: 422（作用域非法/必填目标缺失）、403（选择集为空）。
    """
    if body.scope not in DELETION_SCOPES:
        raise HTTPException(
            status_code=422,
            detail=f"非法 scope {body.scope!r}，可选 {list(DELETION_SCOPES)}",
        )
    agent_id = (body.agent_id or "").strip() or None
    target_id = (body.target_id or "").strip() or None
    spec = DeletionSpec(
        scope=body.scope,
        cxo_agent_id=agent_id or (target_id if body.scope == "agent" else None),
        session_id=target_id if body.scope == "session" else None,
        episode_id=target_id if body.scope == "episode" else None,
        export_id=target_id if body.scope == "export" else None,
        trace_id=(body.trace_id or "").strip() or None,
        request_ids=tuple(body.request_ids or ()),
        refs=tuple(body.refs or ()),
        include_history=bool(body.include_history),
    )
    if body.scope in ("session", "episode") and not (spec.cxo_agent_id and target_id):
        raise HTTPException(
            status_code=422,
            detail=f"scope={body.scope} 必须同时给出 agent_id 与 target_id",
        )
    if body.scope in ("agent", "export") and not target_id:
        raise HTTPException(
            status_code=422,
            detail=f"scope={body.scope} 必须给出 target_id",
        )
    return spec


@router.post("/autonomy/privacy/deletions")
def create_deletion(body: DeletionCreateBody, _: bool = Depends(verify_admin_api_key)):
    """A10：创建删除并立即执行一次（返回两仓聚合后的真实回执）。

    ``deleted`` 只在两仓都删净且旧 ref 全部不可读时出现；对端不可达/超时 → ``pending_retry``
    且带 ``next_retry_at``，UI 不得倒计时结束自动转"已删除"（design §5.3）。
    """
    spec = _deletion_spec_from_body(body)
    coordinator = get_deletion_coordinator()
    try:
        spec.validate()
        receipt = coordinator.create(spec)
        final = coordinator.execute(receipt.deletion_id)
    except MotivationV2Error as exc:
        status = 403 if exc.error_code == "privacy_authorization_required" else 422
        if exc.error_code in ("motivation_persist_error", "deletion_failed"):
            status = 503
        raise HTTPException(
            status_code=status,
            detail={
                "reason": exc.error_code,
                "scope": body.scope,
                "retry": exc.retry,
                "details": dict(exc.details or {}),
            },
        ) from exc
    return {
        **coordinator.aggregate(final.deletion_id),
        "slo_target_s": DELETION_SLO_TARGET_S,
    }


@router.get("/autonomy/privacy/deletions/{deletion_id}")
def get_deletion(deletion_id: str):
    """A11：删除进度（``deletionReceipt`` 全字段 + 两仓计数 + SLO 实测）。

    未知 ``deletion_id`` 一律 404（``deletion_not_found``），不得伪造 ``accepted``/``deleted``。
    """
    try:
        body = get_deletion_coordinator().aggregate(deletion_id)
    except MotivationV2Error as exc:
        raise HTTPException(
            status_code=404,
            detail={
                "reason": "deletion_not_found",
                "deletion_id": deletion_id,
                "error_code": exc.error_code,
            },
        ) from exc
    return {**body, "slo_target_s": DELETION_SLO_TARGET_S}


__all__ = [
    "CONSENT_KEYS",
    "DEFAULT_CONSENTS",
    "DEFAULT_SETTINGS",
    "DELETION_SLO_TARGET_S",
    "DELETION_STATUSES",
    "FEEDBACK_CONTRACT_GAP",
    "FEEDBACK_RATINGS",
    "MotivationUiStore",
    "SWITCH_FIELDS",
    "VISUAL_STATUSES",
    "ack_applied",
    "derive_effective_egress",
    "event_db_path",
    "get_deletion_coordinator",
    "get_store",
    "ingest_ack",
    "ingest_appraisal",
    "ingest_episode",
    "ingest_intent",
    "ingest_visual",
    "router",
    "set_deletion_coordinator",
    "set_store",
    "set_visual_calibration_checker",
    "state_path",
]
