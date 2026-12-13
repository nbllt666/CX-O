"""T3 事件存储测试：逐条覆盖 ``contracts/design/t3_event_store.md`` §8 的 16 条测试向量。

| 用例 | 覆盖点 |
|---|---|
| TV-01 | 重复 ``event_id``（同内容）→ 只生效一次，状态增量 0 |
| TV-02 | 重复 ``event_id`` 但内容不同 → ``event_sequence_conflict``，旧行不覆盖 |
| TV-03 | 同 ``seq`` 不同 ``event_id`` → ``event_sequence_conflict``，不覆盖 |
| TV-04 | 缺口（水印内）→ 200 + ``pending_seqs``，乱序事件不落库 |
| TV-05 | 缺口（超水位）→ ``event_gap_closed``（retry=after_repair），状态不推进 |
| TV-06 | 缺口补齐 → 依次落库、缓冲排空、无 409 |
| TV-07 | 迟到（``seq <= applied``）→ ``event_too_late``，不改状态 |
| TV-08 | 缓冲上限 1000 → 第 1001 条触发关闭缺口，无静默丢弃 |
| TV-09 | 同 ``ts`` 不同 ``seq`` → 回放恒按 ``seq``，两次哈希一致 |
| TV-10 | 原子 checkpoint：COMMIT 前后强杀都不出现撕裂态 |
| TV-11 | 重启恢复（一致）→ 由 ``schema_meta`` 读出前缀，可承受重投 |
| TV-12 | 重启恢复（损坏）→ ``motivation_state_corrupt`` + 原库隔离 |
| TV-13 | 按 session 删除 → 脱敏 + tombstone + 旧 ref 不可读 + 回执状态门 |
| TV-14 | 按 episode 删除 → 只命中 2 条 appraisal（覆盖不足按 D-6 记录） |
| TV-15 | 对端失败 → ``pending_retry``，回执不得为 ``deleted`` |
| TV-16 | 回放（未删除 vs 已删除）→ 同哈希 / 变哈希 + redacted 标注 |

运行：``& 'c:\\CX-O\\py311\\Scripts\\python.exe' -m pytest -q tests/test_affect_event_store.py``
"""

from __future__ import annotations

import socket
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import pytest

from server.autonomy.core.affect.events import EventStore
from server.autonomy.core.affect.models import MotivationV2Error

AGENT = "agent-default"
SESSION = "session-1"
TS = "2026-12-12T12:00:00Z"


# ================================================================ 夹具与工具
class FakeClock:
    """可控单调时钟：用于驱动水位（2000ms）到期而无需真实等待。"""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        """返回当前伪时间（秒）。"""
        return self.now

    def advance_ms(self, ms: float) -> None:
        """推进伪时间。"""
        self.now += ms / 1000.0


def make_event(
    event_id: str,
    seq: int,
    state_version: int,
    *,
    payload: dict[str, Any] | None = None,
    agent: str = AGENT,
    session: str = SESSION,
    ts: str = TS,
    type_: str = "observation.text",
    privacy_class: str = "sensitive_content",
    **extra: Any,
) -> dict[str, Any]:
    """构造 schema 形状的事件（默认 observation.text）。"""
    event = {
        "schema_version": 1,
        "event_id": event_id,
        "cxo_agent_id": agent,
        "session_id": session,
        "seq": seq,
        "ts": ts,
        "type": type_,
        "privacy_class": privacy_class,
        "state_version": state_version,
        "payload": payload if payload is not None else {"text": f"seq {seq}"},
    }
    event.update(extra)
    return event


def make_appraisal(event_id: str, seq: int, state_version: int, episode_id: str) -> dict[str, Any]:
    """构造 ``appraisal.created`` 事件（payload 带 episode_id，供 episode 作用域命中）。"""
    return make_event(
        event_id, seq, state_version,
        type_="appraisal.created",
        payload={"source": "jev", "episode_id": episode_id, "confidence": 0.5},
    )


def connect_raw(db_path: Path) -> sqlite3.Connection:
    """独立只读连接（用于在测试侧核对落库真相，不经过 EventStore）。"""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def raw_conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    """独立连接上下文（提交后必定关闭，避免 Windows 上文件被占用而无法隔离改名）。"""
    conn = connect_raw(db_path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def meta_value(db_path: Path, key: str) -> str | None:
    """直接从 ``schema_meta`` 读一个键。"""
    with raw_conn(db_path) as conn:
        row = conn.execute(
            "SELECT meta_value FROM schema_meta WHERE meta_key = ?", (key,)
        ).fetchone()
    return None if row is None else row["meta_value"]


@pytest.fixture()
def clock() -> FakeClock:
    """每个用例独立的伪时钟。"""
    return FakeClock()


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    """每个用例独立的库文件（WAL 仅对文件库生效，故不用 :memory:）。"""
    return tmp_path / "events.db"


@pytest.fixture()
def store(db_path: Path, clock: FakeClock) -> Iterator[EventStore]:
    """默认参数的 EventStore（watermark=2000ms / buffer=1000 来自配置冻结量）。"""
    instance = EventStore(db_path, clock=clock)
    yield instance
    instance.close()


# ================================================================ TV-01
def test_tv_01_duplicate_event_id_effective_once(store: EventStore) -> None:
    """同 event_id / 同 seq / 同 payload 投递两次：只生效一次，状态增量 0。"""
    event = make_event("evt-dup-1", 5, 7, payload={"text": "同一 event_id 的第一次投递"})

    first = store.append(event)
    second = store.append(dict(event))

    assert first.status == "applied"
    assert second.status == "duplicate_ignored"
    assert second.error_code is None and second.http_status == 200
    assert len(store.replay(AGENT, SESSION)) == 1
    assert store.state_version == 7
    assert second.state_version - first.state_version == 0


# ================================================================ TV-02
def test_tv_02_duplicate_event_id_different_payload(store: EventStore) -> None:
    """同 event_id 但 payload 不同：409 event_sequence_conflict，旧行不被覆盖。"""
    store.append(make_event("evt-dup-1", 5, 7, payload={"text": "原始内容"}))
    result = store.append(make_event("evt-dup-1", 5, 7, payload={"text": "被篡改的内容"}))

    assert result.error_code == "event_sequence_conflict"
    assert result.http_status == 409 and result.retry == "no"
    rows = store.replay(AGENT, SESSION)
    assert len(rows) == 1
    assert rows[0].event_id == "evt-dup-1"
    assert rows[0].payload == {"text": "原始内容"}
    assert store.state_version == 7


# ================================================================ TV-03
def test_tv_03_same_seq_different_event_id(store: EventStore) -> None:
    """已存 evt-A(seq=5)，来 evt-B(seq=5)：409，stored_event_overwritten=false。"""
    store.append(make_event("evt-A", 5, 7, payload={"text": "A"}))
    result = store.append(make_event("evt-B", 5, 7, payload={"text": "B"}))

    assert result.error_code == "event_sequence_conflict"
    assert result.http_status == 409
    rows = store.replay(AGENT, SESSION)
    assert [row.event_id for row in rows] == ["evt-A"]
    assert rows[0].payload == {"text": "A"}
    assert store.state_version == 7


# ================================================================ TV-04
def test_tv_04_gap_within_watermark(store: EventStore, clock: FakeClock) -> None:
    """seq=1 应用、seq=3 到达而 seq=2 缺失（水印内）：200 + pending_seqs=[2]。"""
    applied = store.append(make_event("evt-gap-1", 1, 7, payload={"text": "seq 1"}))
    buffered = store.append(make_event("evt-gap-3", 3, 8, payload={"text": "seq 3，seq 2 缺失"}))
    clock.advance_ms(1999)  # 缺口未超水位

    assert applied.status == "applied"
    assert buffered.status == "buffered"
    assert buffered.error_code is None and buffered.http_status == 200
    assert buffered.pending_seqs == (2,)
    assert [row.seq for row in store.replay(AGENT, SESSION)] == [1]
    assert store.state_version == 7
    assert store.checkpoint(AGENT, SESSION) == 1
    assert store.buffered_seqs(AGENT, SESSION) == (3,)


# ================================================================ TV-05
def test_tv_05_gap_beyond_watermark(store: EventStore, clock: FakeClock) -> None:
    """缺口打开 >= 2000ms：409 event_gap_closed（after_repair），状态仍停在 7。"""
    store.append(make_event("evt-gap-1", 1, 7, payload={"text": "seq 1"}))
    store.append(make_event("evt-gap-3", 3, 8, payload={"text": "seq 3，seq 2 缺失"}))
    clock.advance_ms(2000)

    result = store.append(make_event("evt-gap-4", 4, 9, payload={"text": "seq 4，缺口已超水位"}))

    assert result.error_code == "event_gap_closed"
    assert result.http_status == 409 and result.retry == "after_repair"
    assert result.gap_must_be_filled_explicitly is True
    assert result.pending_seqs == (2,)
    assert store.state_version == 7
    assert [row.seq for row in store.replay(AGENT, SESSION)] == [1]
    audit = store.gap_audit(AGENT, SESSION)
    assert audit is not None and audit["reason"] == "watermark_exceeded"
    assert 2 in audit["missing_seqs"]


# ================================================================ TV-06
def test_tv_06_gap_filled_explicitly(store: EventStore, clock: FakeClock) -> None:
    """缺口补齐：投递 seq=2 后排空缓冲，seq=2、3 依次落库，无 409。"""
    store.append(make_event("evt-gap-1", 1, 7, payload={"text": "seq 1"}))
    store.append(make_event("evt-gap-3", 3, 8, payload={"text": "seq 3，seq 2 缺失"}))
    clock.advance_ms(2000)
    closed = store.append(make_event("evt-gap-4", 4, 9, payload={"text": "seq 4"}))
    assert closed.error_code == "event_gap_closed"

    fill_two = store.append(make_event("evt-gap-2", 2, 8, payload={"text": "seq 2（补齐）"}))
    again_three = store.append(make_event("evt-gap-3", 3, 8, payload={"text": "seq 3，seq 2 缺失"}))

    assert fill_two.error_code is None and fill_two.http_status == 200
    assert again_three.error_code is None and again_three.http_status == 200
    assert again_three.status == "duplicate_ignored"
    assert store.checkpoint(AGENT, SESSION) == 3
    assert store.pending_seqs(AGENT, SESSION) == ()
    assert store.buffered_count() == 0
    assert [row.seq for row in store.replay(AGENT, SESSION)] == [1, 2, 3]


# ================================================================ TV-07
def test_tv_07_too_late(store: EventStore, db_path: Path) -> None:
    """applied=5 后投递 seq=3（该 seq 已无对应行）：409 event_too_late，不落库。"""
    for seq in range(1, 6):
        assert store.append(make_event(f"evt-{seq}", seq, 100 + seq)).status == "applied"
    # 模拟「该 seq 已被清除（历史洞）」：design §4.4 的 redacted 清理路径
    with raw_conn(db_path) as conn:
        conn.execute("DELETE FROM events WHERE seq = 3")

    state_before = store.state_version
    result = store.append(make_event("evt-late-3", 3, 118, payload={"text": "迟到事件"}))

    assert result.error_code == "event_too_late"
    assert result.http_status == 409 and result.retry == "no"
    assert store.read_event("evt-late-3") is None
    assert store.state_version == state_before
    assert store.checkpoint(AGENT, SESSION) == 5


# ================================================================ TV-08
def test_tv_08_buffer_limit(store: EventStore) -> None:
    """一次性投递 1001 条乱序事件：缓冲恒 ≤1000，第 1001 条触发 event_gap_closed。"""
    store.append(make_event("evt-base", 1, 7))

    statuses: list[tuple[int, str | None]] = []
    for offset, seq in enumerate(range(3, 1004)):  # seq=3..1003，共 1001 条
        result = store.append(make_event(f"evt-buf-{seq}", seq, 8 + offset))
        statuses.append((seq, result.error_code))

    buffered_ok = [seq for seq, code in statuses if code is None]
    rejected = [seq for seq, code in statuses if code is not None]

    assert len(buffered_ok) == 1000
    assert rejected == [1003]
    assert store.buffered_count() == store.buffer_max == 1000
    assert store.buffered_seqs(AGENT, SESSION) == tuple(range(3, 1003))
    assert store.pending_seqs(AGENT, SESSION) == (2,)
    # 无静默丢弃：每条投递要么在库里、要么在缓冲区、要么被显式拒绝（seq=2 从未投递）
    persisted = {row.seq for row in store.replay(AGENT, SESSION)}
    assert persisted | set(buffered_ok) | set(rejected) == set(range(1, 1004)) - {2}
    assert store.state_version == 7


# ================================================================ TV-09
def test_tv_09_same_ts_order_by_seq(store: EventStore, tmp_path: Path, clock: FakeClock) -> None:
    """3 条事件同 ts、seq=7/8/9 乱序投递：回放恒按 seq，两次回放哈希一致。"""
    events = [
        make_event(f"evt-ts-{seq}", seq, 200 + seq, ts=TS, payload={"text": f"同 ts 的 seq {seq}"})
        for seq in (7, 8, 9)
    ]
    store.append(events[0])  # baseline=7
    store.append(events[2])  # 9 先到 → 缺口
    store.append(events[1])  # 8 到达 → 8、9 依次排空

    assert store.checkpoint(AGENT, SESSION) == 9
    assert [row.seq for row in store.replay(AGENT, SESSION)] == [7, 8, 9]
    assert {row.ts for row in store.replay(AGENT, SESSION)} == {"2026-12-12T12:00:00.000Z"}
    first_hash = store.snapshot_hash(AGENT, SESSION)
    assert store.snapshot_hash(AGENT, SESSION) == first_hash

    # 顺序投递同一事件流：哈希与投递顺序无关
    other = EventStore(tmp_path / "ordered.db", clock=clock)
    try:
        for event in events:
            other.append(event)
        assert other.snapshot_hash(AGENT, SESSION) == first_hash
    finally:
        other.close()


# ================================================================ TV-10
def test_tv_10_atomic_checkpoint(store: EventStore, db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """COMMIT 前强杀不落行、不推进 checkpoint；COMMIT 后强杀则行与 checkpoint 同时可见。"""

    def crash_before_commit() -> None:
        raise RuntimeError("simulated crash before COMMIT")

    monkeypatch.setattr(store, "_commit", crash_before_commit)
    with pytest.raises(MotivationV2Error) as excinfo:
        store.append(make_event("evt-atomic-1", 1, 7))
    assert excinfo.value.error_code == "motivation_persist_error"
    assert excinfo.value.retry == "same_request_limited"

    with raw_conn(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"] == 0
    assert meta_value(db_path, f"checkpoint.applied.{AGENT}.{SESSION}") is None
    assert store.checkpoint(AGENT, SESSION) == -1

    real_commit = store._conn.execute

    def commit_then_crash() -> None:
        real_commit("COMMIT")
        raise RuntimeError("simulated crash after COMMIT")

    monkeypatch.setattr(store, "_commit", commit_then_crash)
    with pytest.raises(MotivationV2Error) as excinfo2:
        store.append(make_event("evt-atomic-2", 2, 8))
    assert excinfo2.value.error_code == "motivation_persist_error"

    # 撕裂态不存在：行在则 checkpoint 必在
    with raw_conn(db_path) as conn:
        rows = conn.execute("SELECT event_id FROM events ORDER BY seq").fetchall()
    assert [row["event_id"] for row in rows] == ["evt-atomic-2"]
    assert meta_value(db_path, f"checkpoint.applied.{AGENT}.{SESSION}") == "2"
    assert meta_value(db_path, "checkpoint.state_version") == "8"


# ================================================================ TV-11
def test_tv_11_restart_recovery_consistent(db_path: Path, clock: FakeClock) -> None:
    """提交 seq=1..5 后重启：applied 由 schema_meta 读出，重投 seq=5 仍是幂等行为。"""
    store = EventStore(db_path, clock=clock)
    for seq in range(1, 6):
        assert store.append(make_event(f"evt-{seq}", seq, 100 + seq)).status == "applied"
    assert store.state_version == 105
    store.close()

    reopened = EventStore(db_path, clock=clock)
    try:
        assert reopened.checkpoint(AGENT, SESSION) == 5
        assert reopened.state_version == 105
        assert meta_value(db_path, f"checkpoint.applied.{AGENT}.{SESSION}") == "5"

        duplicate = reopened.append(make_event("evt-5", 5, 105))
        assert duplicate.status == "duplicate_ignored"
        assert duplicate.error_code is None
        assert len(reopened.replay(AGENT, SESSION)) == 5
    finally:
        reopened.close()


# ================================================================ TV-12
def test_tv_12_restart_recovery_corrupt(tmp_path: Path, clock: FakeClock) -> None:
    """checkpoint.applied 大于 MAX(seq)：启动即 motivation_state_corrupt，原库被隔离。"""
    db_path = tmp_path / "events.db"
    store = EventStore(db_path, clock=clock)
    for seq in range(1, 4):
        store.append(make_event(f"evt-{seq}", seq, 100 + seq))
    store.close()

    with raw_conn(db_path) as conn:
        conn.execute(
            "UPDATE schema_meta SET meta_value = '99' WHERE meta_key = ?",
            (f"checkpoint.applied.{AGENT}.{SESSION}",),
        )

    with pytest.raises(MotivationV2Error) as excinfo:
        EventStore(db_path, clock=clock)

    assert excinfo.value.error_code == "motivation_state_corrupt"
    assert excinfo.value.retry == "no"
    assert not db_path.exists(), "原库必须被改名隔离，不得原地保留"
    quarantined = list(tmp_path.glob("events.db.corrupt-*"))
    assert quarantined, "缺失隔离副本"
    assert excinfo.value.details["quarantined"], "隔离路径必须写进异常详情"


# ================================================================ TV-13
def test_tv_13_delete_by_session(store: EventStore) -> None:
    """按 session 删除：全行脱敏 + tombstone 等量 + 旧 ref 不可读 + 回执状态门。"""
    for seq in range(1, 4):
        store.append(make_event(f"evt-{seq}", seq, 100 + seq))

    deletion = store.create_deletion(scope="session", cxo_agent_id=AGENT, session_id=SESSION)
    assert deletion.status == "accepted" and deletion.deletion_epoch == 1

    partial = store.delete_by_scope(deletion.deletion_id)
    assert partial.status == "propagating", "只有本地删净，不得宣称 deleted"
    assert partial.cxo_delete_ok is True and partial.cx_s_delete_ok is False
    assert partial.all_old_refs_unreadable is False, "单侧删净不得声明两仓旧 ref 均不可读"
    assert partial.is_deleted is False

    rows = store.replay(AGENT, SESSION)
    assert all(row.deleted == 1 for row in rows)
    assert all(row.payload is None and row.payload_sha256 is None for row in rows)
    assert {row.deletion_epoch for row in rows} == {1}
    tombstones = store.tombstones(deletion.deletion_id)
    assert len(tombstones) == len(rows) == 3
    assert all(len(item["event_id_sha256"]) == 64 for item in tombstones)

    with pytest.raises(MotivationV2Error) as excinfo:
        store.read_live_payload("evt-1")
    assert excinfo.value.error_code == "deletion_in_progress"

    done = store.delete_by_scope(deletion.deletion_id, cx_s_delete_ok=True)
    assert done.status == "deleted" and done.is_deleted is True
    assert done.all_old_refs_unreadable is True
    assert done.cxo_deleted == done.cx_s_deleted == 3
    assert len(store.tombstones(deletion.deletion_id)) == 3, "重复执行不得重复记账"

    # 幂等重放：已到终态的回执不得被无对端结果的再次调用降级
    assert store.delete_by_scope(deletion.deletion_id).status == "deleted"

    with pytest.raises(MotivationV2Error):
        store.read_live_payload("evt-1")


# ================================================================ TV-14
def test_tv_14_delete_by_episode_partial_coverage(store: EventStore) -> None:
    """按 episode 删除只命中 2 条 appraisal.created；5 条无 episode 关联的观测事件不变。

    该覆盖不足是 design D-6 的记录用证据（信封无 episode_id），**不是**通过判据。
    """
    store.append(make_appraisal("evt-appr-1", 1, 101, "E1"))
    store.append(make_appraisal("evt-appr-2", 2, 102, "E1"))
    for seq in range(3, 8):
        assert store.append(make_event(f"evt-obs-{seq}", seq, 100 + seq)).status == "applied"

    deletion = store.create_deletion(
        scope="episode", cxo_agent_id=AGENT, episode_id="E1"
    )
    receipt = store.delete_by_scope(deletion.deletion_id, cx_s_delete_ok=True)

    assert receipt.cxo_deleted == 2
    assert len(store.tombstones(deletion.deletion_id)) == 2
    rows = {row.event_id: row for row in store.replay(AGENT, SESSION)}
    assert rows["evt-appr-1"].redacted and rows["evt-appr-2"].redacted
    for seq in range(3, 8):
        row = rows[f"evt-obs-{seq}"]
        assert row.redacted is False and row.payload == {"text": f"seq {seq}"}
    # D-6 覆盖率证据：7 条事件中只有 2 条被 episode 作用域命中
    assert sum(1 for row in rows.values() if row.redacted) == 2


# ================================================================ TV-15
def test_tv_15_partial_failure(store: EventStore) -> None:
    """对端不可达：回执停在 pending_retry，next_retry_at / failures 非空，不得为 deleted。"""
    for seq in range(1, 3):
        store.append(make_event(f"evt-{seq}", seq, 100 + seq))
    deletion = store.create_deletion(scope="session", cxo_agent_id=AGENT, session_id=SESSION)

    receipt = store.delete_by_scope(
        deletion.deletion_id, failures=["cx_s_unavailable：对端 60s 内不可达"]
    )

    assert receipt.status == "pending_retry"
    assert receipt.is_deleted is False
    assert receipt.next_retry_at is not None
    assert receipt.failures and "cx_s_unavailable" in receipt.failures[0]
    payload = receipt.to_dict()
    assert payload["status"] != "deleted"
    assert payload["failures"] and payload["next_retry_at"]

    # 本地副本已脱敏：不得继续读取旧 ref
    with pytest.raises(MotivationV2Error) as excinfo:
        store.read_live_payload("evt-1")
    assert excinfo.value.error_code in ("deletion_in_progress", "deletion_failed")


# ================================================================ TV-16
def test_tv_16_replay_hash_before_and_after_deletion(
    store: EventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """①同一事件流回放两次哈希一致且零网络；②删除后哈希改变且显式标注 redacted。"""
    for seq in range(1, 4):
        store.append(make_event(f"evt-{seq}", seq, 100 + seq))

    def no_network(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("回放不得触网")

    monkeypatch.setattr(socket, "socket", no_network)
    first_replay = store.replay(AGENT, SESSION)
    hash_before = store.snapshot_hash(AGENT, SESSION)
    second_replay = store.replay(AGENT, SESSION)
    assert hash_before == store.snapshot_hash(AGENT, SESSION)
    assert [row.to_dict() for row in first_replay] == [row.to_dict() for row in second_replay]
    assert store.redacted_entries(AGENT, SESSION) == ()
    monkeypatch.undo()

    deletion = store.create_deletion(scope="session", cxo_agent_id=AGENT, session_id=SESSION)
    store.delete_by_scope(deletion.deletion_id, cx_s_delete_ok=True)

    hash_after = store.snapshot_hash(AGENT, SESSION)
    assert hash_after != hash_before, "删除后回放哈希必须改变（redacted）"
    redacted = store.redacted_entries(AGENT, SESSION)
    assert redacted == ((1, 1), (2, 1), (3, 1))
    assert all(row.payload is None for row in store.replay(AGENT, SESSION))
    assert all(row.redacted for row in store.replay(AGENT, SESSION))


# ================================================================ DDL 兜底（TV-01/02/03/15 的存储层断言）
def test_invalid_event_rejected_by_validation(store: EventStore, db_path: Path) -> None:
    """缺 state_version / 非法 privacy_class / generation_round 无 turn_id → 422 且不落库。"""
    missing_state_version = make_event("evt-bad-1", 1, 7)
    missing_state_version.pop("state_version")
    assert store.append(missing_state_version).error_code == "motivation_event_invalid"

    assert store.append(
        make_event("evt-bad-2", 2, 7, privacy_class="public")
    ).error_code == "motivation_event_invalid"

    assert store.append(
        make_event("evt-bad-3", 3, 7, generation_round=1)
    ).error_code == "motivation_event_invalid"

    with raw_conn(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"] == 0
    assert store.state_version == 0


def test_ddl_rejects_redaction_inconsistency(db_path: Path, clock: FakeClock) -> None:
    """存储层 CHECK 兜底：脱敏行不得带 payload，活行不得带 deletion_epoch。"""
    store = EventStore(db_path, clock=clock)
    store.append(make_event("evt-1", 1, 7))
    store.close()

    with raw_conn(db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE events SET deleted = 1, deletion_epoch = 1 WHERE event_id = 'evt-1'"
            )
        conn.rollback()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE events SET deletion_epoch = 3 WHERE event_id = 'evt-1'")
        conn.rollback()


def test_watermark_and_buffer_are_configuration_driven(db_path: Path, clock: FakeClock) -> None:
    """水印与缓冲上限来自构造参数（配置冻结量），不是硬编码常量。"""
    store = EventStore(db_path, watermark_ms=50, buffer_max=2, clock=clock)
    try:
        assert store.watermark_ms == 50 and store.buffer_max == 2
        store.append(make_event("evt-1", 1, 7))
        store.append(make_event("evt-3", 3, 8))
        store.append(make_event("evt-4", 4, 8))
        assert store.buffered_count() == 2
        closed = store.append(make_event("evt-5", 5, 8))
        assert closed.error_code == "event_gap_closed", "缓冲满即关闭缺口（不驱逐已缓冲项）"

        store2 = EventStore(db_path.with_name("watermark.db"), watermark_ms=500, clock=clock)
        try:
            store2.append(make_event("evt-1", 1, 7))
            store2.append(make_event("evt-3", 3, 8))
            clock.advance_ms(500)
            assert store2.append(make_event("evt-4", 4, 8)).error_code == "event_gap_closed"
        finally:
            store2.close()
    finally:
        store.close()
