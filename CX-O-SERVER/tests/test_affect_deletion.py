"""T15 双仓删除：协调器 + A10/A11 端点（真实实现，非占位）。

覆盖（对齐 ``spec.md`` FR-13 / AC-10、``compatibility_matrix.md`` §3–§4、``t13_ui_privacy.md`` §5.3）：

| 用例 | 覆盖点 |
|---|---|
| D01 | 正常两仓删除 → ``deleted`` + 两仓计数 + 旧 ref 不可读 + SLO 达标 |
| D02 | CX-S 超时 → ``pending_retry`` + ``next_retry_at``，不得宣称 deleted |
| D03 | 对端明确拒绝授权 → ``failed``（不可重试），旧数据仍可能可读 |
| D04 | 未接入 CX-S → ``pending_retry``（不得凭单侧成功闭环） |
| D05 | 旧 ref 删除前后可读性（删除后必须抛 ``deletion_*``） |
| D06 | 重复执行幂等（回执不被改写、tombstone 不重复、epoch 不变） |
| D07 | ``deletion_epoch`` 逐次递增（只增不减） |
| D08 | tombstone 后的在途写入被拒（``deletion_in_progress``） |
| D09 | 到期重试：pending_retry → propagating → deleted |
| D10 | SLO 未达标（>60s）时 ``met=False`` 且状态仍可为 deleted |
| D11 | 作用域/选择集校验（缺必填、空选择集一律拒） |
| D12 | 导出作用域空成员表 → D02（``privacy_authorization_required``） |
| D13 | 聚合视图含两仓 delete_ok/计数/对端 status |
| A10/A11 | 端点真实回执、非法 scope 422、未知 id 404、不可达时不出现 deleted |

运行：``python -m pytest tests/test_affect_deletion.py -q``
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.api.routers import motivation as motivation_router
from server.autonomy.core.affect.client import AffectUnavailable
from server.autonomy.core.affect.deletion import (
    DELETION_SLO_TARGET_S,
    DeletionCoordinator,
    DeletionRequest,
)
from server.autonomy.core.affect.events import EventStore
from server.autonomy.core.affect.models import MotivationV2Error

AGENT = "agent-default"
SESSION = "session-1"
TS = "2026-12-12T12:00:00Z"


# ================================================================ 夹具与替身
class FakeClock:
    """可控单调时钟（驱动 60s SLO 与重试到期判定）。"""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        """返回当前伪时间（秒）。"""
        return self.now

    def advance(self, seconds: float) -> None:
        """推进伪时间。"""
        self.now += float(seconds)


class FakeRemote:
    """CX-S 删除客户端替身（可编程回执/异常/耗时，记录每次调用）。"""

    def __init__(
        self,
        *,
        receipt: Mapping[str, Any] | None = None,
        error: BaseException | None = None,
        on_call: Any | None = None,
    ) -> None:
        self.receipt = dict(receipt or {})
        self.error = error
        self.on_call = on_call
        self.calls: list[dict[str, Any]] = []

    def delete(self, payload: Mapping[str, Any], *, deletion_id: str | None = None) -> dict[str, Any]:
        """模拟 ``POST /v1/affect/delete``。"""
        self.calls.append({"payload": dict(payload), "deletion_id": deletion_id})
        if self.on_call is not None:
            self.on_call()
        if self.error is not None:
            raise self.error
        return dict(self.receipt)


def ok_receipt(deleted: int = 3, **extra: Any) -> dict[str, Any]:
    """对端（CX-S）删净回执。"""
    return {
        "deletion_id": "remote",
        "status": "deleted",
        "cxo_delete_ok": False,
        "cx_s_delete_ok": True,
        "all_old_refs_unreadable": True,
        "deletion_epoch": 1,
        "cx_s_deleted": deleted,
        "failures": [],
        "next_retry_at": None,
        **extra,
    }


def make_event(event_id: str, seq: int, state_version: int, **extra: Any) -> dict[str, Any]:
    """构造 schema 形状的 ``observation.text`` 事件。"""
    event = {
        "schema_version": 1,
        "event_id": event_id,
        "cxo_agent_id": AGENT,
        "session_id": SESSION,
        "seq": seq,
        "ts": TS,
        "type": "observation.text",
        "privacy_class": "sensitive_content",
        "state_version": state_version,
        "payload": {"text": f"seq {seq}"},
    }
    event.update(extra)
    return event


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    """每个用例独立的库文件（WAL 仅对文件库生效）。"""
    return tmp_path / "events.db"


@pytest.fixture()
def store(db_path: Path) -> Iterator[EventStore]:
    """默认参数的 EventStore（删除重试间隔 5s）。"""
    instance = EventStore(db_path, retry_interval_s=5)
    yield instance
    instance.close()


@pytest.fixture()
def clock() -> FakeClock:
    """每个用例独立的伪时钟。"""
    return FakeClock()


def seed(store: EventStore, count: int = 3) -> None:
    """写入 ``count`` 条同会话事件（seq 从 1 起）。"""
    for seq in range(1, count + 1):
        assert store.append(make_event(f"evt-{seq}", seq, seq * 10)).persisted


def session_request(**extra: Any) -> DeletionRequest:
    """默认的 session 作用域删除请求。"""
    return DeletionRequest(
        scope="session", cxo_agent_id=AGENT, session_id=SESSION, **extra
    )


def read_error(store: EventStore, event_id: str) -> MotivationV2Error | None:
    """读取活行 payload；不可读时返回异常（可读返回 None）。"""
    try:
        store.read_live_payload(event_id)
    except MotivationV2Error as exc:
        return exc
    return None


# ================================================================ D01 正常两仓
def test_d01_two_repo_delete_marks_deleted(store: EventStore, clock: FakeClock) -> None:
    """正常两仓删除：deleted + 两仓计数 + 旧 ref 不可读 + 60s SLO 达标。"""
    seed(store, 3)
    remote = FakeRemote(receipt=ok_receipt(2))
    coordinator = DeletionCoordinator(store, remote, clock=clock)

    receipt = coordinator.create(session_request())
    final = coordinator.execute(receipt.deletion_id)

    assert final.status == "deleted"
    assert final.cxo_delete_ok is True and final.cx_s_delete_ok is True
    assert final.all_old_refs_unreadable is True
    assert final.failures == ()
    assert final.next_retry_at is None
    assert final.cxo_deleted == 3
    assert final.cx_s_deleted == 2, "对端计数必须取 CX-S 自报值，不得用本地条数顶替"
    assert coordinator.targets(receipt.deletion_id) == ("evt-1", "evt-2", "evt-3")
    assert len(coordinator.tombstones(receipt.deletion_id)) == 3
    slo = coordinator.slo(receipt.deletion_id)
    assert slo["target_s"] == DELETION_SLO_TARGET_S
    assert slo["met"] is True and slo["status"] == "deleted"
    # 传播载荷只含定位信息，不得包含原文
    payload = remote.calls[0]["payload"]
    assert payload["scope"] == "session" and payload["target_id"] == SESSION
    assert "seq 1" not in str(payload)


# ================================================================ D02 超时
def test_d02_cx_s_timeout_is_pending_retry(store: EventStore, clock: FakeClock) -> None:
    """CX-S 超时/宕机 → pending_retry + next_retry_at；不得宣称 deleted。"""
    seed(store, 2)
    remote = FakeRemote(error=AffectUnavailable("传输超时", details={"status": 504}))
    coordinator = DeletionCoordinator(store, remote, clock=clock)
    receipt = coordinator.create(session_request())

    final = coordinator.execute(receipt.deletion_id)

    assert final.status == "pending_retry"
    assert final.cxo_delete_ok is True, "本地脱敏已完成，但不得据此闭环"
    assert final.cx_s_delete_ok is False
    assert final.all_old_refs_unreadable is False
    assert final.next_retry_at is not None
    assert any(item.startswith("cx_s_unavailable") for item in final.failures)
    assert final.is_deleted is False
    assert coordinator.slo(receipt.deletion_id)["met"] is False


# ================================================================ D03 明确拒绝
def test_d03_remote_authorization_rejected_is_failed(
    store: EventStore, clock: FakeClock
) -> None:
    """对端明确拒绝授权 → failed（不排重试），且必须展示旧数据仍可能可读。"""
    seed(store, 1)
    remote = FakeRemote(
        error=MotivationV2Error("privacy_authorization_required", "缺少授权", "no")
    )
    coordinator = DeletionCoordinator(store, remote, clock=clock)
    receipt = coordinator.create(session_request())

    final = coordinator.execute(receipt.deletion_id)

    assert final.status == "failed"
    assert "cx_s_privacy_authorization_required" in final.failures
    # schema 要求 failed 也必须带 next_retry_at（可重试凭据不得为空）
    assert final.next_retry_at is not None
    assert final.all_old_refs_unreadable is False
    # 到期重试清单里不得出现 failed（D08：failed 只能由调度器显式排期）
    assert coordinator.retry_due() == []


# ================================================================ D04 未接入
def test_d04_no_remote_never_claims_deleted(store: EventStore, clock: FakeClock) -> None:
    """未接入 CX-S 时一律 pending_retry（单侧成功不得闭环）。"""
    seed(store, 2)
    coordinator = DeletionCoordinator(store, None, clock=clock)
    receipt = coordinator.create(session_request())

    final = coordinator.execute(receipt.deletion_id)

    assert final.status == "pending_retry"
    assert final.failures == ("cx_s_not_configured",)
    assert final.cx_s_deleted == 0


# ================================================================ D05 旧 ref
def test_d05_old_refs_unreadable_after_delete(store: EventStore, clock: FakeClock) -> None:
    """删除前可读、删除后必抛 deletion_*（AC-10 旧 ref 不可读断言）。"""
    seed(store, 2)
    assert read_error(store, "evt-1") is None

    coordinator = DeletionCoordinator(store, FakeRemote(receipt=ok_receipt()), clock=clock)
    receipt = coordinator.create(session_request())
    coordinator.execute(receipt.deletion_id)

    for event_id in ("evt-1", "evt-2"):
        error = read_error(store, event_id)
        assert error is not None
        assert error.error_code in ("deletion_in_progress", "deletion_failed")
    # 回放必须可见 redacted 标注与新的 deletion_epoch
    rows = store.replay(AGENT, SESSION)
    assert all(row.deleted == 1 and row.deletion_epoch == receipt.deletion_epoch for row in rows)
    assert store.redacted_entries(AGENT, SESSION) == tuple(
        (row.seq, receipt.deletion_epoch) for row in rows
    )


# ================================================================ D06 幂等
def test_d06_repeat_execute_is_idempotent(store: EventStore, clock: FakeClock) -> None:
    """同一 deletion_id 重复执行：回执不变、tombstone 不重复、不再调用对端。"""
    seed(store, 3)
    remote = FakeRemote(receipt=ok_receipt())
    coordinator = DeletionCoordinator(store, remote, clock=clock)
    receipt = coordinator.create(session_request())

    first = coordinator.execute(receipt.deletion_id)
    snapshot = first.to_dict()
    second = coordinator.execute(receipt.deletion_id)

    assert second.to_dict() == snapshot
    assert second.deletion_epoch == receipt.deletion_epoch
    assert len(coordinator.tombstones(receipt.deletion_id)) == 3
    assert len(remote.calls) == 1, "终态不得再发一次删除请求"


# ================================================================ D07 epoch
def test_d07_deletion_epoch_increments(store: EventStore, clock: FakeClock) -> None:
    """每次新删除分配更大 deletion_epoch（只增不减），且每次都能落到 deleted。"""
    seed(store, 2)
    coordinator = DeletionCoordinator(store, FakeRemote(receipt=ok_receipt(2)), clock=clock)

    first = coordinator.create(session_request())
    coordinator.execute(first.deletion_id)
    # 再写两条新事件（已墓碑化的会话写入被拒，因此换一个会话）
    for seq in (1, 2):
        assert store.append(
            make_event(f"evt-s2-{seq}", seq, seq, session_id="session-2")
        ).persisted
    second = coordinator.create(
        DeletionRequest(scope="session", cxo_agent_id=AGENT, session_id="session-2")
    )
    coordinator.execute(second.deletion_id)

    assert first.deletion_epoch == 1
    assert second.deletion_epoch == 2
    assert coordinator.get(first.deletion_id).deletion_epoch == 1, "旧回执的 epoch 不得被改写"


# ================================================================ D08 在途写入
def test_d08_in_flight_write_rejected_after_tombstone(
    store: EventStore, clock: FakeClock
) -> None:
    """tombstone 之后的写回必须被拒（在途请求不得复活已删数据）。"""
    seed(store, 2)
    coordinator = DeletionCoordinator(store, FakeRemote(receipt=ok_receipt()), clock=clock)
    receipt = coordinator.create(session_request())
    coordinator.execute(receipt.deletion_id)
    epoch = coordinator.tombstone_epoch(AGENT, SESSION)
    assert epoch == receipt.deletion_epoch

    late = store.append(make_event("evt-late", 3, 30))

    assert late.error_code == "deletion_in_progress"
    assert late.http_status == 409 and late.retry == "poll"
    assert store.read_event("evt-late") is None
    assert len(store.replay(AGENT, SESSION)) == 2, "被拒写入不得留在库里"


# ================================================================ D09 重试
def test_d09_retry_after_recovery_reaches_deleted(
    store: EventStore, clock: FakeClock
) -> None:
    """超时后对端恢复：到期重试 → propagating → deleted（不得跳过 propagating）。"""
    seed(store, 2)
    remote = FakeRemote(error=AffectUnavailable("503", details={"status": 503}))
    coordinator = DeletionCoordinator(store, remote, clock=clock)
    receipt = coordinator.create(session_request())
    pending = coordinator.execute(receipt.deletion_id)
    assert pending.status == "pending_retry"

    remote.error = None
    remote.receipt = ok_receipt(2)
    later = datetime.now(timezone.utc) + timedelta(seconds=10)
    results = coordinator.run_due_retries(now=later)

    assert [item.status for item in results] == ["deleted"]
    final = coordinator.get(receipt.deletion_id)
    assert final.status == "deleted" and final.deletion_epoch == receipt.deletion_epoch
    assert final.failures == () and final.next_retry_at is None
    assert len(remote.calls) == 2


def test_d09b_retry_not_due_yet_is_skipped(store: EventStore, clock: FakeClock) -> None:
    """未到 next_retry_at 的重试不得提前执行（不做忙等重试）。"""
    seed(store, 1)
    remote = FakeRemote(error=AffectUnavailable("timeout"))
    coordinator = DeletionCoordinator(store, remote, clock=clock, retry_interval_s=30.0)
    receipt = coordinator.create(session_request(), now=TS)
    coordinator.execute(receipt.deletion_id, now=TS)

    early = datetime(2026, 12, 12, 12, 0, 10, tzinfo=timezone.utc)
    due = datetime(2026, 12, 12, 12, 0, 30, tzinfo=timezone.utc)
    assert coordinator.retry_due(now=early) == []
    assert coordinator.retry_due(now=due) == [receipt.deletion_id]
    assert len(remote.calls) == 1, "未到期不得提前发起对端调用"


# ================================================================ D10 SLO
def test_d10_slo_not_met_when_slow(store: EventStore, clock: FakeClock) -> None:
    """超过 60s 仍未完成时 met=False（SLO 只做观测，不改变回执真值）。"""
    seed(store, 1)
    remote = FakeRemote(receipt=ok_receipt(1), on_call=lambda: clock.advance(61))
    coordinator = DeletionCoordinator(store, remote, clock=clock)
    receipt = coordinator.create(session_request())

    final = coordinator.execute(receipt.deletion_id)

    assert final.status == "deleted"
    slo = coordinator.slo(receipt.deletion_id)
    assert slo["elapsed_s"] >= 61
    assert slo["met"] is False, "超时不等于失败，但也不得算达标"


# ================================================================ D11/D12 校验
@pytest.mark.parametrize(
    "spec",
    [
        DeletionRequest(scope="planet", cxo_agent_id=AGENT),
        DeletionRequest(scope="session", cxo_agent_id=AGENT),
        DeletionRequest(scope="episode", cxo_agent_id=AGENT, episode_id=None),
        DeletionRequest(scope="agent"),
    ],
)
def test_d11_scope_validation_rejects_missing_fields(
    store: EventStore, spec: DeletionRequest
) -> None:
    """作用域必填项缺失一律拒（不得用默认 agent/session 猜一个）。"""
    coordinator = DeletionCoordinator(store, FakeRemote(receipt=ok_receipt()))
    with pytest.raises(MotivationV2Error):
        coordinator.create(spec)


def test_d12_export_scope_without_members_is_rejected(
    store: EventStore, clock: FakeClock
) -> None:
    """导出作用域成员表为空 → D02（``privacy_authorization_required``），不建空回执。"""
    coordinator = DeletionCoordinator(store, FakeRemote(receipt=ok_receipt()))
    with pytest.raises(MotivationV2Error) as excinfo:
        coordinator.create(DeletionRequest(scope="export", export_id="export-1"))
    assert excinfo.value.error_code == "privacy_authorization_required"


# ================================================================ D12b 重试耗尽
def test_d12b_retry_exhaustion_ends_in_failed(store: EventStore, clock: FakeClock) -> None:
    """重试次数用尽 → failed 且不再排期（不得无限 pending_retry）。"""
    seed(store, 1)
    remote = FakeRemote(error=AffectUnavailable("timeout"))
    coordinator = DeletionCoordinator(
        store, remote, clock=clock, max_attempts=2, retry_interval_s=1.0
    )
    receipt = coordinator.create(session_request())

    assert coordinator.execute(receipt.deletion_id).status == "pending_retry"
    final = coordinator.execute(receipt.deletion_id)

    assert final.status == "failed"
    assert final.next_retry_at is not None, "failed 仍需保留重试凭据字段（schema 强制）"
    far_future = datetime.now(timezone.utc) + timedelta(days=1)
    assert coordinator.retry_due(now=far_future) == []


# ================================================================ D13 聚合
def test_d13_aggregate_exposes_both_repositories(
    store: EventStore, clock: FakeClock
) -> None:
    """聚合视图必须同时给出两仓 delete_ok/计数与对端 status（UI B12 数据源）。"""
    seed(store, 2)
    coordinator = DeletionCoordinator(
        store, FakeRemote(receipt=ok_receipt(1)), clock=clock
    )
    receipt = coordinator.create(session_request())
    coordinator.execute(receipt.deletion_id)

    body = coordinator.aggregate(receipt.deletion_id)

    assert body["status"] == "deleted"
    assert body["cxo"] == {"delete_ok": True, "deleted": 2}
    assert body["cx_s"]["delete_ok"] is True
    assert body["cx_s"]["deleted"] == 1
    assert body["cx_s"]["status"] == "deleted"
    assert body["all_old_refs_unreadable"] is True
    assert body["deletion_epoch"] == receipt.deletion_epoch
    assert body["receipt"]["deletion_id"] == receipt.deletion_id
    assert body["slo"]["met"] is True


# ================================================================ A10/A11 端点
@pytest.fixture()
def api(store: EventStore, clock: FakeClock) -> Iterator[tuple[TestClient, FakeRemote]]:
    """挂载 motivation 路由的测试客户端 + 可编程 CX-S 替身。"""
    from server.api.routers.admin import verify_admin_api_key

    remote = FakeRemote(receipt=ok_receipt(2))
    motivation_router.set_deletion_coordinator(
        DeletionCoordinator(store, remote, clock=clock)
    )
    app = FastAPI()
    app.include_router(motivation_router.router, prefix="/api")
    app.dependency_overrides[verify_admin_api_key] = lambda: True
    yield TestClient(app), remote
    motivation_router.set_deletion_coordinator(None)


def test_a10_creates_real_deletion_receipt(api) -> None:
    """A10 返回真实回执（deleted 只在两仓都 ok 时出现）。"""
    client, _remote = api
    seed(motivation_router.get_deletion_coordinator().store, 2)

    response = client.post(
        "/api/autonomy/privacy/deletions",
        json={"scope": "session", "agent_id": AGENT, "target_id": SESSION},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "deleted"
    assert body["deletion_epoch"] >= 1
    assert body["cxo"]["deleted"] == 2 and body["cx_s"]["deleted"] == 2
    assert body["all_old_refs_unreadable"] is True
    assert body["slo_target_s"] == DELETION_SLO_TARGET_S
    # A11 必须能查到同一份回执
    polled = client.get(f"/api/autonomy/privacy/deletions/{body['deletion_id']}")
    assert polled.status_code == 200
    assert polled.json()["deletion_epoch"] == body["deletion_epoch"]


def test_a10_invalid_scope_422(api) -> None:
    """非法 scope 422（词表与 deletionTombstonePayload 同源）。"""
    client, _remote = api
    response = client.post(
        "/api/autonomy/privacy/deletions", json={"scope": "planet", "target_id": "x"}
    )
    assert response.status_code == 422


def test_a10_missing_target_422(api) -> None:
    """缺必填目标 422（不得用默认 agent 猜一个）。"""
    client, _remote = api
    assert (
        client.post(
            "/api/autonomy/privacy/deletions", json={"scope": "session", "target_id": SESSION}
        ).status_code
        == 422
    )


def test_a10_unreachable_remote_never_reports_deleted(api) -> None:
    """对端不可达 → pending_retry，响应里不得出现 deleted 回执。"""
    client, remote = api
    seed(motivation_router.get_deletion_coordinator().store, 2)
    remote.error = AffectUnavailable("连接被拒绝", details={"endpoint": "delete"})

    body = client.post(
        "/api/autonomy/privacy/deletions",
        json={"scope": "session", "agent_id": AGENT, "target_id": SESSION},
    ).json()

    assert body["status"] == "pending_retry"
    assert body["next_retry_at"] is not None
    assert body["receipt"]["status"] != "deleted"
    assert body["cx_s"]["delete_ok"] is False


def test_a11_unknown_deletion_is_404(api) -> None:
    """未知 deletion_id → 404（不得伪造 accepted/deleted）。"""
    client, _remote = api
    response = client.get("/api/autonomy/privacy/deletions/not-exist")
    assert response.status_code == 404
    assert response.json()["detail"]["reason"] == "deletion_not_found"
    assert "deleted" not in response.text.replace("deletion_not_found", "")
