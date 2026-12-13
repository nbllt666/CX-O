"""T15 双仓删除协调器：``deletion_id`` 创建、两仓传播、回执聚合、60s SLO、重试与 tombstone。

依据（只读）：

* ``spec.md`` FR-13（双仓隐私/留存/删除矩阵）与 AC-10（跨仓回执、旧 ref 不可读、
  在途请求不得复活、redacted 回放与新 ``deletion_epoch``）。
* ``contracts/core/compatibility_matrix.md`` §3（``deletionReceipt`` 14 条迁移）
  与 §4（R3 propagating 必须有推进凭据 / R4 deleted 只能由 propagating 迁入 /
  R5 回执不得改写、``deletion_epoch`` 只增不减 / R6 非法迁移一律业务拒绝）。
* ``contracts/design/t13_ui_privacy.md`` §5.2（撤回→删除两段式）、§5.3（五态 UI 映射）。
* ``affect/events.py``：``create_deletion`` / ``deletion_target_ids`` /
  ``delete_by_scope`` / ``read_live_payload`` / ``tombstones`` 为唯一存储真相源。

五条硬边界（任一被绕过即等于没删）：

1. **``deleted`` 只在两仓都删净且旧 ref 全部不可读时成立**：单侧成功一律
   ``pending_retry``（``all_old_refs_unreadable=False``），不得以"本地已脱敏"冒充跨仓完成。
2. **``deletion_epoch`` 由 :class:`~.events.EventStore` 分配且只增不减**；同一
   ``deletion_id`` 重复执行返回旧回执（幂等），不新建回执、不重置 epoch。
3. **失败必须可续推**：失败一律写 ``next_retry_at`` + ``failures``（R3）；只有重试次数
   用尽或对端明确拒绝授权时才落 ``failed``。
4. **在途请求不得写回**：本地脱敏先于对端传播，tombstone 之后的写入由
   ``EventStore.append`` 的 ``deletion_in_progress`` 闸门拒绝。
5. **60s 只是对端在线时的 SLO**：超时/宕机只允许 ``pending_retry`` / ``failed``，
   不得把"已等够 60 秒"当成成功，也不得据此改判 ``deleted``。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .client import AffectUnavailable
from .events import EventStore
from .models import (
    DELETION_SCOPES,
    DeletionReceipt,
    MotivationV2Error,
    invalid_event,
    normalize_timestamp,
)

logger = logging.getLogger(__name__)

#: 对端在线且可用时的删除 SLO（FR-13 / AC-10）。**不是**超时判定成功的依据。
DELETION_SLO_TARGET_S = 60.0

#: 失败后的默认重试间隔（秒），与 ``EventStore.retry_interval_s`` 同口径。
DEFAULT_RETRY_INTERVAL_S = 5.0

#: 同一 ``deletion_id`` 的默认最大执行次数（超过后落 ``failed``，不再排期）。
DEFAULT_MAX_ATTEMPTS = 5

#: 视为"旧 ref 不可读"的错误码（脱敏行按回执状态给出前两者）。
UNREADABLE_CODES: frozenset[str] = frozenset(
    {"deletion_in_progress", "deletion_failed", "motivation_event_invalid"}
)


def _utc_now_iso() -> str:
    """当前 UTC 的定宽时间戳（与事件库同口径：``YYYY-MM-DDTHH:MM:SS.sssZ``）。"""
    return normalize_timestamp(datetime.now(timezone.utc).isoformat())


def _parse_iso(text: str | None) -> datetime | None:
    """宽松解析回执里的时间戳（缺失/非法返回 None，不做默认值兜底）。"""
    if not isinstance(text, str) or not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


# ====================================================================== 请求
@dataclass(frozen=True)
class DeletionRequest:
    """一次删除请求（作用域 + 选择集）。

    作用域词表与 ``deletionTombstonePayload.scope`` 同源（``agent`` / ``session`` /
    ``episode`` / ``export``）。``export`` 作用域成员表属 T14，这里只接受显式
    ``export_event_ids``；为空时按 D02 走 ``failed``，不得"删了个空"还报成功。
    """

    scope: str
    cxo_agent_id: str | None = None
    session_id: str | None = None
    episode_id: str | None = None
    export_id: str | None = None
    trace_id: str | None = None
    request_ids: tuple[str, ...] = ()
    refs: tuple[str, ...] = ()
    include_history: bool = False
    export_event_ids: tuple[str, ...] = ()

    def validate(self) -> "DeletionRequest":
        """校验作用域与必填选择器。

        Raises:
            MotivationV2Error: ``motivation_event_invalid``（作用域/必填项非法）或
                ``privacy_authorization_required``（选择集为空，D02）。
        """
        if self.scope not in DELETION_SCOPES:
            raise invalid_event(f"scope 非法：{self.scope!r}")
        if self.scope != "export" and not self.cxo_agent_id:
            raise invalid_event(f"scope={self.scope} 必须给出 cxo_agent_id")
        if self.scope == "session" and not self.session_id:
            raise invalid_event("scope=session 必须给出 session_id")
        if self.scope == "episode" and not self.episode_id:
            raise invalid_event("scope=episode 必须给出 episode_id")
        if self.scope == "export" and not self.export_id:
            raise invalid_event("scope=export 必须给出 export_id")
        if not self._has_selector():
            raise MotivationV2Error(
                "privacy_authorization_required",
                "删除选择集为空（既无作用域目标也无 trace/request/ref），禁止以重试绕过",
                "no",
                {"scope": self.scope},
            )
        return self

    def _has_selector(self) -> bool:
        """选择集是否非空（导出作用域还要求显式成员表或 ref）。"""
        if self.trace_id or self.request_ids or self.refs:
            return True
        if self.scope == "export":
            return bool(self.export_id and self.export_event_ids)
        return True

    def remote_target_id(self) -> str | None:
        """传给 CX-S 的 ``target_id``（导出作用域用 export_id，其余用作用域 id）。"""
        if self.scope == "export":
            return self.export_id
        if self.scope == "session":
            return self.session_id
        if self.scope == "episode":
            return self.episode_id
        return self.cxo_agent_id

    def to_remote_payload(self, receipt: DeletionReceipt) -> dict[str, Any]:
        """构造 CX-S ``POST /v1/affect/delete`` 的请求体（只含定位信息，不含原文）。"""
        body: dict[str, Any] = {
            "deletion_id": receipt.deletion_id,
            "deletion_epoch": int(receipt.deletion_epoch),
            "scope": self.scope,
            "target_id": self.remote_target_id(),
            "trace_id": self.trace_id,
            "request_ids": list(self.request_ids),
            "refs": list(self.refs),
            "include_history": bool(self.include_history),
        }
        if self.scope == "export":
            body["export_id"] = self.export_id
        return body


# ====================================================================== 协调器
class DeletionCoordinator:
    """跨仓删除协调器：本地脱敏 → 传播 CX-S → 聚合回执 → SLO/重试/tombstone。

    Args:
        store: 本地事件库（唯一 ``deletion_epoch`` 与回执真相源）。
        remote: CX-S 客户端（须提供 ``delete(payload, deletion_id=...)``）；
            ``None`` 表示对端未接入——一律按"不可达"处理，不得宣称跨仓完成。
        clock: 单调/挂钟时钟（默认 ``time.monotonic``，SLO 只测耗时）。
        slo_target_s: SLO 目标（FR-13 固定 60s；允许测试注入以验证不达标时的降级）。
        retry_interval_s: 失败后的重试间隔（秒）。
        max_attempts: 同一 ``deletion_id`` 的最大执行次数（超过即 ``failed``）。
    """

    def __init__(
        self,
        store: EventStore,
        remote: Any | None = None,
        *,
        clock: Any | None = None,
        slo_target_s: float = DELETION_SLO_TARGET_S,
        retry_interval_s: float = DEFAULT_RETRY_INTERVAL_S,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ) -> None:
        self.store = store
        self.remote = remote
        self._clock = clock or time.monotonic
        self.slo_target_s = float(slo_target_s)
        self.retry_interval_s = float(retry_interval_s)
        self.max_attempts = max(1, int(max_attempts))
        self._requests: dict[str, DeletionRequest] = {}
        self._targets: dict[str, tuple[str, ...]] = {}
        self._remote_receipts: dict[str, dict[str, Any]] = {}
        self._slo: dict[str, dict[str, Any]] = {}
        self._attempts: dict[str, int] = {}
        self.audit: list[dict[str, Any]] = []

    # ------------------------------------------------------------ 创建
    def create(
        self,
        request: DeletionRequest,
        *,
        deletion_id: str | None = None,
        now: str | None = None,
    ) -> DeletionReceipt:
        """登记删除请求（``accepted``）并锁定选择集。

        选择集必须在脱敏**之前**固化：删除后按作用域再查恒为空，事后无法校验旧 ref。

        Raises:
            MotivationV2Error: 作用域/选择集非法（见 :meth:`DeletionRequest.validate`）。
        """
        request.validate()
        receipt = self.store.create_deletion(
            scope=request.scope,
            cxo_agent_id=request.cxo_agent_id,
            session_id=request.session_id,
            episode_id=request.episode_id,
            export_id=request.export_id,
            deletion_id=deletion_id,
            now=now,
        )
        self._requests[receipt.deletion_id] = request
        self._targets[receipt.deletion_id] = tuple(
            self.store.deletion_target_ids(
                receipt.deletion_id, list(request.export_event_ids) or None
            )
        )
        self.audit.append(
            {
                "event": "deletion_created",
                "deletion_id": receipt.deletion_id,
                "scope": request.scope,
                "deletion_epoch": receipt.deletion_epoch,
                "targets": len(self._targets[receipt.deletion_id]),
            }
        )
        return receipt

    def get(self, deletion_id: str) -> DeletionReceipt:
        """读取回执（未知 id 抛 ``deletion_failed``）。"""
        return self.store.get_deletion(deletion_id)

    def targets(self, deletion_id: str) -> tuple[str, ...]:
        """本次删除锁定的本地事件 id 清单（``create`` 之后可见）。"""
        return self._targets.get(str(deletion_id), ())

    def tombstone_epoch(self, cxo_agent_id: str, session_id: str | None = None) -> int | None:
        """该 ``(agent, session)`` 的 tombstone epoch（写入闸门用；无则 None）。"""
        return self.store.active_deletion_epoch(cxo_agent_id, session_id)

    def tombstones(self, deletion_id: str | None = None) -> list[dict[str, Any]]:
        """删除审计行（只含 ``event_id`` 哈希与 ``seq``，不含原文）。"""
        return self.store.tombstones(deletion_id)

    # ------------------------------------------------------------ 执行
    def execute(self, deletion_id: str, *, now: str | None = None) -> DeletionReceipt:
        """执行一次完整删除（幂等：``deleted`` 直接回放，不再触碰任何存储）。

        顺序固定：本地脱敏（先 tombstone，阻断在途写回）→ 传播 CX-S → 校验旧 ref 不可读
        → 聚合回执（只有两仓 ok **且** 旧 ref 全不可读才写 ``deleted``）。
        """
        receipt = self.store.get_deletion(deletion_id)
        if receipt.status == "deleted":
            return receipt
        request = self._requests.get(str(deletion_id))
        if request is None:
            raise MotivationV2Error(
                "deletion_failed",
                f"deletion_id={deletion_id} 未经本协调器创建，拒绝凭未知请求推进回执",
                "poll",
                {"deletion_id": str(deletion_id)},
            )
        stamp = now or _utc_now_iso()
        started = self._clock()
        attempt = self._attempts.get(str(deletion_id), 0) + 1
        self._attempts[str(deletion_id)] = attempt

        # ① 本地脱敏：先落 tombstone，使在途请求的写回立即被拒（AC-10）
        local = self.store.delete_by_scope(deletion_id, now=stamp)

        # ② 传播 CX-S
        remote_ok, remote_count, failures, retry_allowed, remote_body = self._propagate(
            request, receipt
        )
        if remote_body:
            self._remote_receipts[str(deletion_id)] = remote_body

        # ③ 旧 ref 不可读校验（只认本地实测，不采信任何单侧自述）
        targets = self._targets.get(str(deletion_id), ())
        readable = [event_id for event_id in targets if self._readable(event_id)]
        if readable:
            failures.append(f"cxo_old_refs_readable:{readable[0]}")
        if not targets:
            failures.append("cxo_scope_empty")
        if failures and attempt >= self.max_attempts:
            # 重试次数用尽：落 failed 且不再排期（D08），不得无限 pending_retry
            retry_allowed = False

        both_ok = bool(remote_ok) and not readable and bool(targets) and not failures
        retry_at = None
        if failures and retry_allowed:
            base = _parse_iso(stamp) or datetime.now(timezone.utc)
            retry_at = normalize_timestamp(
                (base + timedelta(seconds=self.retry_interval_s)).isoformat()
            )
        final = self.store.delete_by_scope(
            deletion_id,
            cx_s_delete_ok=both_ok,
            failures=failures,
            retry=retry_allowed,
            next_retry_at=retry_at,
            cx_s_deleted=remote_count,
            now=stamp,
        )
        elapsed = max(0.0, float(self._clock() - started))
        self._slo[str(deletion_id)] = {
            "target_s": self.slo_target_s,
            "elapsed_s": round(elapsed, 3),
            "met": final.status == "deleted" and elapsed <= self.slo_target_s,
            "status": final.status,
            "attempt": attempt,
        }
        self.audit.append(
            {
                "event": "deletion_executed",
                "deletion_id": final.deletion_id,
                "status": final.status,
                "deletion_epoch": final.deletion_epoch,
                "cxo_deleted": local.cxo_deleted,
                "cx_s_deleted": remote_count,
                "failures": list(final.failures),
                "elapsed_s": round(elapsed, 3),
                "attempt": attempt,
            }
        )
        logger.info(
            "[INFO] deletion %s status=%s epoch=%s cxo=%s cx_s=%s elapsed=%.3fs",
            final.deletion_id, final.status, final.deletion_epoch,
            local.cxo_deleted, remote_count, elapsed,
        )
        return final

    def _propagate(
        self,
        request: DeletionRequest,
        receipt: DeletionReceipt,
    ) -> tuple[bool, int, list[str], bool, dict[str, Any] | None]:
        """把删除作业传播到 CX-S。

        Returns:
            ``(ok, remote_deleted, failures, retry_allowed, remote_receipt)``。
            对端未接入/超时/5xx → ``ok=False`` 且可重试；对端明确拒绝授权 → 不可重试（D02）。
        """
        if self.remote is None:
            return False, 0, ["cx_s_not_configured"], True, None
        payload = request.to_remote_payload(receipt)
        try:
            body = self.remote.delete(payload, deletion_id=receipt.deletion_id)
        except AffectUnavailable as exc:
            return False, 0, [f"cx_s_unavailable:{exc.error_code}"], True, None
        except MotivationV2Error as exc:
            code = str(exc.error_code or "deletion_failed")
            if code == "privacy_authorization_required":
                return False, 0, [f"cx_s_{code}"], False, None
            if code == "deletion_in_progress":
                # 对端已有同 id 作业在跑：按 poll 处理（R5），不改写回执
                return False, 0, [f"cx_s_{code}"], True, dict(exc.details or {})
            return False, 0, [f"cx_s_{code}"], True, None
        except (TimeoutError, OSError) as exc:
            return False, 0, [f"cx_s_transport:{type(exc).__name__}"], True, None

        body = dict(body or {})
        ok = body.get("cx_s_delete_ok") is True and str(body.get("status")) == "deleted"
        count = body.get("cx_s_deleted")
        failures = [f"cx_s_{item}" for item in body.get("failures") or ()]
        if not ok and not failures:
            failures = [f"cx_s_status:{body.get('status')}"]
        return ok, int(count) if isinstance(count, int) else 0, failures, True, body

    def _readable(self, event_id: str) -> bool:
        """旧 ref 是否仍可读（未知 id 视为不可读，脱敏行一律不可读）。"""
        try:
            self.store.read_live_payload(event_id)
        except MotivationV2Error as exc:
            return str(exc.error_code) not in UNREADABLE_CODES
        return True

    # ------------------------------------------------------------ 重试与聚合
    def retry_due(self, *, now: datetime | None = None) -> list[str]:
        """到期待重试的 ``deletion_id`` 清单（``pending_retry`` 且 ``next_retry_at <= now``）。"""
        anchor = now or datetime.now(timezone.utc)
        due: list[str] = []
        for deletion_id in list(self._requests):
            try:
                receipt = self.store.get_deletion(deletion_id)
            except MotivationV2Error:
                continue
            if receipt.status != "pending_retry":
                continue
            retry_at = _parse_iso(receipt.next_retry_at)
            if retry_at is None or retry_at <= anchor:
                due.append(deletion_id)
        return due

    def run_due_retries(self, *, now: datetime | None = None) -> list[DeletionReceipt]:
        """按到达时间执行所有到期重试（单次调用只推进一轮，不做忙等）。"""
        results: list[DeletionReceipt] = []
        for deletion_id in self.retry_due(now=now):
            results.append(self.execute(deletion_id))
        return results

    def slo(self, deletion_id: str) -> dict[str, Any]:
        """最近一次执行的 SLO 实测（未执行返回 ``{"met": None}`` = 当前不可判定）。"""
        return dict(
            self._slo.get(str(deletion_id))
            or {"target_s": self.slo_target_s, "elapsed_s": None, "met": None}
        )

    def aggregate(self, deletion_id: str) -> dict[str, Any]:
        """两仓回执聚合视图（设计 §5.3 五个展示字段 + SLO）。

        Raises:
            MotivationV2Error: 未知 ``deletion_id``（``deletion_failed``）。
        """
        receipt = self.store.get_deletion(deletion_id)
        remote = self._remote_receipts.get(str(deletion_id)) or {}
        return {
            "deletion_id": receipt.deletion_id,
            "status": receipt.status,
            "deletion_epoch": receipt.deletion_epoch,
            "all_old_refs_unreadable": receipt.all_old_refs_unreadable,
            "failures": list(receipt.failures),
            "next_retry_at": receipt.next_retry_at,
            "cxo": {
                "delete_ok": receipt.cxo_delete_ok,
                "deleted": receipt.cxo_deleted,
            },
            "cx_s": {
                "delete_ok": receipt.cx_s_delete_ok,
                "deleted": receipt.cx_s_deleted,
                "status": remote.get("status"),
                "failures": list(remote.get("failures") or ()),
            },
            "slo": self.slo(deletion_id),
            "receipt": receipt.to_dict(),
        }


__all__ = [
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_RETRY_INTERVAL_S",
    "DELETION_SLO_TARGET_S",
    "DeletionCoordinator",
    "DeletionRequest",
    "UNREADABLE_CODES",
]
