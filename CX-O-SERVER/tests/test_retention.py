"""数据保留期清理回归测试（server.core.retention + 主会话库保留期）。

覆盖两个只增表的保留策略：
1. ``audit_logs``：``purge_audit_logs`` 按 timestamp 只删早于保留期的记录；
   分批（LIMIT）删除仍能删净；非法保留天数不删；库文件缺失返回 0；
   ``RetentionSweeper`` 单次巡检生效且失败只 warning 不抛。
2. 主会话库 ``data/sessions.db``：``ContextManager.delete_sessions_before``
   按"最后活动时间"（COALESCE(updated_at, created_at)）分批硬删会话及其消息；
   ``ContextSessionCleanupTask`` 单次清理只删长期未活动会话。

全部使用临时 SQLite，不触碰真实 data/ 目录。
"""
import asyncio
import sqlite3
from datetime import datetime, timedelta

import pytest

from server.core.context.manager import ContextManager
from server.core.retention import (
    DEFAULT_AUDIT_LOG_PURGE_BATCH,
    RetentionSweeper,
    purge_audit_logs,
    purge_audit_logs_for_db,
)
from server.core.session.cleanup import ContextSessionCleanupTask

_TIMESTAMP_FMT = "%Y-%m-%d %H:%M:%S"

# 与 memory/mixins/db_mixin.py 建表语句一致的 audit_logs DDL（不导入该模块，
# 避免与并行改动冲突；表结构以本文件副本为准）
_AUDIT_DDL = """
CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    operation VARCHAR(50) NOT NULL,
    memory_id INTEGER,
    memory_type VARCHAR(50),
    session_id VARCHAR(36),
    operator VARCHAR(20) NOT NULL,
    details TEXT,
    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""


def _make_audit_db(path, rows):
    """建 audit_logs 表并写入 (operation, timestamp) 明细。"""
    conn = sqlite3.connect(str(path))
    conn.execute(_AUDIT_DDL)
    for operation, timestamp in rows:
        conn.execute(
            "INSERT INTO audit_logs (operation, operator, timestamp) VALUES (?, 'tester', ?)",
            (operation, timestamp),
        )
    conn.commit()
    return conn


def _ts(days_ago: int) -> str:
    return (datetime.now() - timedelta(days=days_ago)).strftime(_TIMESTAMP_FMT)


# --------------------------------------------------------------------------- #
# audit_logs 保留期
# --------------------------------------------------------------------------- #
class TestPurgeAuditLogs:
    def test_deletes_only_old_records(self, tmp_path):
        db = tmp_path / "memories.db"
        conn = _make_audit_db(
            db,
            [
                ("old-200d", _ts(200)),
                ("old-91d", _ts(91)),
                ("keep-89d", _ts(89)),
                ("keep-now", _ts(0)),
            ],
        )
        try:
            deleted = purge_audit_logs(conn, older_than_days=90)
            assert deleted == 2
            remaining = [
                row[0] for row in conn.execute("SELECT operation FROM audit_logs ORDER BY id")
            ]
            assert remaining == ["keep-89d", "keep-now"]
        finally:
            conn.close()

    def test_batched_delete_removes_all_expired(self, tmp_path):
        db = tmp_path / "memories.db"
        conn = _make_audit_db(db, [(f"old-{i}", _ts(120)) for i in range(5)])
        try:
            # batch_size=2 → 循环 3 批（2+2+1），总数必须仍为 5
            deleted = purge_audit_logs(conn, older_than_days=90, batch_size=2)
            assert deleted == 5
            assert conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0] == 0
        finally:
            conn.close()

    def test_idempotent_second_run(self, tmp_path):
        db = tmp_path / "memories.db"
        conn = _make_audit_db(db, [("old", _ts(120))])
        try:
            assert purge_audit_logs(conn, 90) == 1
            assert purge_audit_logs(conn, 90) == 0
        finally:
            conn.close()

    @pytest.mark.parametrize("days", [0, -1])
    def test_invalid_retention_days_deletes_nothing(self, tmp_path, days):
        db = tmp_path / "memories.db"
        conn = _make_audit_db(db, [("old-9999d", _ts(9999))])
        try:
            assert purge_audit_logs(conn, older_than_days=days) == 0
            assert conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0] == 1
        finally:
            conn.close()

    def test_default_batch_size_positive(self):
        assert DEFAULT_AUDIT_LOG_PURGE_BATCH >= 1


class TestPurgeAuditLogsForDb:
    def test_missing_db_returns_zero(self, tmp_path):
        assert purge_audit_logs_for_db(tmp_path / "absent.db", 90) == 0

    def test_deletes_from_path(self, tmp_path):
        db = tmp_path / "memories.db"
        conn = _make_audit_db(db, [("old", _ts(200)), ("keep", _ts(1))])
        conn.close()

        assert purge_audit_logs_for_db(str(db), older_than_days=90) == 1

        verify = sqlite3.connect(str(db))
        try:
            assert [r[0] for r in verify.execute("SELECT operation FROM audit_logs")] == ["keep"]
        finally:
            verify.close()


class TestRetentionSweeper:
    def test_run_once_purges_old_rows(self, tmp_path):
        db = tmp_path / "memories.db"
        _make_audit_db(db, [("old", _ts(200)), ("keep", _ts(1))]).close()

        sweeper = RetentionSweeper(db_path=db, audit_retention_days=90)
        assert asyncio.run(sweeper.run_once()) == 1

    def test_missing_db_is_noop(self, tmp_path):
        sweeper = RetentionSweeper(db_path=tmp_path / "absent.db")
        assert asyncio.run(sweeper.run_once()) == 0

    def test_loop_swallows_error_and_stops(self, tmp_path, caplog):
        sweeper = RetentionSweeper(db_path=tmp_path / "absent.db", interval_hours=1)
        calls = {"n": 0}

        async def fake_purge():
            calls["n"] += 1
            if calls["n"] == 1:
                raise sqlite3.OperationalError("no such table: audit_logs")
            raise asyncio.CancelledError

        sweeper._perform_purge = fake_purge

        async def run():
            await sweeper.start()
            await asyncio.sleep(0.05)
            await sweeper.stop()

        asyncio.run(run())  # 不抛异常即通过
        assert calls["n"] >= 1
        assert sweeper._task is None


# --------------------------------------------------------------------------- #
# 主会话库（data/sessions.db）保留期
# --------------------------------------------------------------------------- #
@pytest.fixture
def context_manager(tmp_path):
    """临时库 ContextManager（不触碰真实 data/sessions.db）。"""
    manager = ContextManager(db_path=str(tmp_path / "sessions.db"))
    try:
        yield manager
    finally:
        manager.shutdown()


def _seed_session(manager, session_id, created_days_ago, updated_days_ago, messages=1):
    """直插会话并回填 created_at / updated_at 以模拟历史数据。"""
    manager.create_session(session_id=session_id, title=session_id)
    for index in range(messages):
        manager.add_message(session_id=session_id, role="user", content=f"{session_id}-{index}")

    created_at = (datetime.now() - timedelta(days=created_days_ago)).isoformat()
    updated_at = (datetime.now() - timedelta(days=updated_days_ago)).isoformat()
    conn = manager._get_connection()
    conn.execute(
        "UPDATE sessions SET created_at = ?, updated_at = ? WHERE id = ?",
        (created_at, updated_at, session_id),
    )
    conn.commit()


class TestDeleteSessionsBefore:
    def test_deletes_only_inactive_sessions_with_messages(self, context_manager):
        _seed_session(context_manager, "s-old", 60, 40, messages=2)
        _seed_session(context_manager, "s-new", 1, 1)

        cutoff = datetime.now() - timedelta(days=30)
        assert context_manager.delete_sessions_before(cutoff) == 1

        assert context_manager.get_session("s-old") is None
        assert context_manager.get_session("s-new") is not None
        assert context_manager.get_messages("s-old") == []
        # 保留会话的消息不受影响
        assert len(context_manager.get_messages("s-new")) == 1

    def test_old_created_but_recent_activity_is_kept(self, context_manager):
        # created_at 很早但 updated_at 近期 → 属活跃会话，不得误删
        _seed_session(context_manager, "s-long-running", 90, 1)

        cutoff = datetime.now() - timedelta(days=30)
        assert context_manager.delete_sessions_before(cutoff) == 0
        assert context_manager.get_session("s-long-running") is not None

    def test_batched_delete(self, context_manager):
        for index in range(5):
            _seed_session(context_manager, f"s-{index}", 60, 40)

        cutoff = datetime.now() - timedelta(days=30)
        # page_size=2 → 3 批（2+2+1），总数仍为 5
        assert context_manager.delete_sessions_before(cutoff, page_size=2) == 5
        assert context_manager.get_sessions(workspace_id="default", limit=50) == []
        assert context_manager._get_connection().execute(
            "SELECT COUNT(*) AS cnt FROM messages"
        ).fetchone()["cnt"] == 0

    def test_nothing_to_delete(self, context_manager):
        _seed_session(context_manager, "s-new", 1, 1)
        cutoff = datetime.now() - timedelta(days=30)
        assert context_manager.delete_sessions_before(cutoff) == 0


class TestContextSessionCleanupTask:
    def test_run_once_cleans_old_only(self, context_manager):
        _seed_session(context_manager, "s-old", 60, 40)
        _seed_session(context_manager, "s-new", 1, 1)

        task = ContextSessionCleanupTask(context_manager, max_session_age_days=30)
        assert asyncio.run(task.run_once()) == 1
        assert context_manager.get_session("s-old") is None
        assert context_manager.get_session("s-new") is not None

    def test_start_stop_lifecycle(self, context_manager):
        task = ContextSessionCleanupTask(context_manager, cleanup_interval_minutes=5)

        async def run():
            await task.start()
            assert task._running is True
            assert task._task is not None
            await task.stop()
            assert task._running is False
            assert task._task is None

        asyncio.run(run())
