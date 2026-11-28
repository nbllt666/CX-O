"""数据保留期清理——只增表的按时间分批清除。

背景：``data/memories.db`` 的 ``audit_logs`` 表（建表见
``server/core/memory/mixins/db_mixin.py``）全仓只有 11 处 INSERT、0 处
DELETE，长期运行会无限增长。本模块提供它唯一的清除入口，**不修改**
``db_mixin.py``（建表/写入侧保持原样），也不触碰 ``public/`` 契约。

设计约束（rules-0 §三 / rules-4 §4.3）：
- 全部 SQL 参数化，不拼接外部输入；
- 删除一律"固定谓词 + LIMIT 分批"，单批持锁时间可控，避免一次性大事务；
- 巡检失败只 warning，不阻断启动、不影响主流程；表不存在视作未初始化正常情形；
- 记忆库连接是线程本地连接池（``db_mixin._get_connection``），巡检跑在 IO
  线程池里，故另开独立连接，不跨线程借用池内连接。
"""
import asyncio
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Union

from server.core.logging_config import get_contextual_logger
from server.core.utils import run_io

logger = get_contextual_logger(__name__)

# audit_logs 默认保留天数。config 侧暂无 audit_logs 保留配置节（新增字段需同步
# public/config_template 契约），故以常量兜底；装配方可用
# getattr(settings.config.memory, "audit_log_retention_days", 本常量) 覆盖。
DEFAULT_AUDIT_LOG_RETENTION_DAYS = 90
# 单批删除行数（固定谓词 + LIMIT 分批，控制单事务规模与持锁时间）
DEFAULT_AUDIT_LOG_PURGE_BATCH = 1000
# 巡检周期：每日一次
DEFAULT_RETENTION_INTERVAL_HOURS = 24

# audit_logs.timestamp 由 DEFAULT CURRENT_TIMESTAMP 写入，格式为
# "YYYY-MM-DD HH:MM:SS"（空格分隔）。cutoff 必须用同一格式做字符串比较：
# 用带 "T" 的 isoformat 会在同一自然日边界上比较错位（" " < "T"）。
_TIMESTAMP_FMT = "%Y-%m-%d %H:%M:%S"


def purge_audit_logs(
    conn: sqlite3.Connection,
    older_than_days: int = DEFAULT_AUDIT_LOG_RETENTION_DAYS,
    batch_size: int = DEFAULT_AUDIT_LOG_PURGE_BATCH,
) -> int:
    """分批删除 ``audit_logs`` 中早于保留期的记录。

    以 ``timestamp`` 列为判定列（该表无 created_at，时间列名为 timestamp），
    固定谓词 ``timestamp < cutoff`` 反复取 ``LIMIT batch_size`` 的 id 批删除，
    已删行不影响剩余集合的匹配性，无分页漂移。

    Args:
        conn: 已打开的 SQLite 连接（audit_logs 所在库）。
        older_than_days: 保留天数；<=0 视为非法输入，跳过清理并返回 0。
        batch_size: 单批删除上限（<1 时按 1 处理）。

    Returns:
        实际删除的记录数。

    Raises:
        sqlite3.Error: 表缺失或 SQL 失败时上抛，由调用方（RetentionSweeper，
            或 main.py 接线处）统一 warning 兜底。
    """
    days = int(older_than_days)
    if days <= 0:
        logger.warning(f"audit_logs 保留天数非法({older_than_days})，跳过清理")
        return 0

    batch = max(1, int(batch_size))
    cutoff = (datetime.now() - timedelta(days=days)).strftime(_TIMESTAMP_FMT)

    deleted = 0
    cursor = conn.cursor()
    while True:
        cursor.execute(
            """
            DELETE FROM audit_logs
            WHERE id IN (
                SELECT id FROM audit_logs WHERE timestamp < ? ORDER BY id LIMIT ?
            )
            """,
            (cutoff, batch),
        )
        affected = cursor.rowcount
        if affected is None or affected < 0:
            affected = 0
        deleted += affected
        if affected < batch:
            break
    conn.commit()

    return deleted


def purge_audit_logs_for_db(
    db_path: Union[str, Path],
    older_than_days: int = DEFAULT_AUDIT_LOG_RETENTION_DAYS,
    batch_size: int = DEFAULT_AUDIT_LOG_PURGE_BATCH,
) -> int:
    """按库路径新开独立连接执行 audit_logs 清理。

    Args:
        db_path: 记忆库文件路径（不存在时视作未初始化，返回 0）。
        older_than_days: 保留天数。
        batch_size: 单批删除上限。

    Returns:
        实际删除的记录数。
    """
    path = Path(str(db_path))
    if not path.exists():
        logger.info(f"记忆库不存在，跳过 audit_logs 清理: {path}")
        return 0

    conn = sqlite3.connect(str(path), timeout=20.0)
    try:
        return purge_audit_logs(conn, older_than_days, batch_size)
    finally:
        conn.close()


class RetentionSweeper:
    """保留期巡检任务：周期清理只增表（当前仅 ``audit_logs``）。

    Args:
        db_path: 目标库路径（记忆库 ``data/memories.db``）。
        audit_retention_days: audit_logs 保留天数，默认 90。
        batch_size: 单批删除上限，默认 1000。
        interval_hours: 巡检周期，默认 24 小时（每日一次）。
    """

    def __init__(
        self,
        db_path: Union[str, Path],
        audit_retention_days: int = DEFAULT_AUDIT_LOG_RETENTION_DAYS,
        batch_size: int = DEFAULT_AUDIT_LOG_PURGE_BATCH,
        interval_hours: int = DEFAULT_RETENTION_INTERVAL_HOURS,
    ):
        self.db_path = db_path
        self.audit_retention_days = audit_retention_days
        self.batch_size = batch_size
        self.interval = timedelta(hours=interval_hours)
        self._task: Optional[asyncio.Task] = None
        self._running = False

    async def start(self):
        """启动巡检任务"""
        if self._running:
            logger.warning("保留期巡检任务已在运行")
            return

        self._running = True
        self._task = asyncio.create_task(self._loop())
        logger.info(
            f"保留期巡检任务已启动，间隔: {self.interval}, "
            f"audit_logs 保留: {self.audit_retention_days} 天"
        )

    async def stop(self):
        """停止巡检任务"""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("保留期巡检任务已停止")

    async def _loop(self):
        """巡检循环（单次失败只 warning，不影响后续轮次）"""
        while self._running:
            try:
                await self._perform_purge()
            except Exception as e:
                logger.warning(f"保留期巡检失败（不影响主流程）: {e}")

            await asyncio.sleep(self.interval.total_seconds())

    async def _perform_purge(self) -> int:
        """执行一次清理，返回删除的 audit_logs 行数。"""
        count = await run_io(
            purge_audit_logs_for_db,
            self.db_path,
            self.audit_retention_days,
            self.batch_size,
        )
        if count > 0:
            logger.info(f"已清理 {count} 条过期 audit_logs")
        return count

    async def run_once(self):
        """立即执行一次清理"""
        return await self._perform_purge()
