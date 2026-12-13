"""会话清理——过期会话的定时扫描与清除。"""
import asyncio
from datetime import datetime, timedelta
from typing import Optional

from server.core.logging_config import get_contextual_logger
from server.core.utils import run_io

from .store import SessionStore

logger = get_contextual_logger(__name__)


class SessionCleanupTask:
    """会话清理任务

    定期清理过期会话，释放存储空间
    """

    def __init__(
        self,
        session_store: SessionStore,
        cleanup_interval_minutes: int = 60,
        max_session_age_days: int = 30,
    ):
        self.session_store = session_store
        self.cleanup_interval = timedelta(minutes=cleanup_interval_minutes)
        self.max_session_age = timedelta(days=max_session_age_days)
        self._task: Optional[asyncio.Task] = None
        self._running = False

    async def start(self):
        """启动清理任务"""
        if self._running:
            logger.warning("清理任务已在运行")
            return

        self._running = True
        self._task = asyncio.create_task(self._cleanup_loop())
        logger.info(f"会话清理任务已启动，间隔: {self.cleanup_interval}")

    async def stop(self):
        """停止清理任务"""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("会话清理任务已停止")

    async def _cleanup_loop(self):
        """清理循环"""
        while self._running:
            try:
                await self._perform_cleanup()
            except Exception as e:
                logger.error(f"会话清理失败: {e}")

            await asyncio.sleep(self.cleanup_interval.total_seconds())

    async def _perform_cleanup(self):
        """执行清理。

        store 层清理接口均为同步 sqlite 实现（全表谓词扫描 + 批量删除），
        必须在有界 IO 线程池中执行：直接在事件循环里同步调用，数千过期行时
        会阻塞整个循环数秒，拖住在途 WS/HTTP 请求。
        """
        # 清理过期会话
        expired_count = await run_io(self.session_store.cleanup_expired_sessions)

        # 清理长期未访问的会话
        old_count = await self._cleanup_old_sessions()

        total = expired_count + old_count
        if total > 0:
            logger.info(f"会话清理完成: 过期 {expired_count} 个, 长期未访问 {old_count} 个")

    async def _cleanup_old_sessions(self) -> int:
        """清理长期未访问的会话。

        H2 条目4: 改为 store 层固定谓词游标删除（delete_sessions_last_accessed_before），
        取代旧的"SELECT 分页 + offset 前推"——后者在批内发生删除后前推 offset
        会造成分页漂移、跳过未扫描会话。游标方案：已删行不影响剩余集合对
        ``last_accessed_at < cutoff`` 谓词的匹配性，天然无漂移；关联 messages
        由 store 层显式级联硬删防孤儿。
        """
        cutoff_date = datetime.now() - self.max_session_age

        count = await run_io(
            self.session_store.delete_sessions_last_accessed_before, cutoff_date
        )

        if count > 0:
            logger.info(f"已清理 {count} 个长期未访问的会话")
        return count

    async def run_once(self):
        """立即执行一次清理"""
        await self._perform_cleanup()


class ContextSessionCleanupTask:
    """主会话库（``data/sessions.db``）保留期清理任务。

    背景：本文件原只覆盖 tuner_sessions.db（``SessionStore``）。主会话库由
    ``server.core.context.manager.ContextManager`` 独占，其 sessions/messages
    两表此前没有任何清理入口，长期运行只增不减。

    策略与 ``SessionCleanupTask`` 一致：按"最后活动时间"（主库无
    last_accessed_at 列，取 ``COALESCE(updated_at, created_at)``）保留最近
    N 天，超出者交给 ``ContextManager.delete_sessions_before`` 做固定谓词
    游标分批删除（LIMIT 批），失败只 warning、不向上抛。

    Args:
        context_manager: ContextManager 实例（注入以便测试替身）。
        cleanup_interval_minutes: 巡检周期，默认 1440 分钟（每日一次）——
            主库行数远大于 tuner 库，逐小时全量谓词扫描收益低。
        max_session_age_days: 保留天数，默认 30，与 tuner 侧默认值一致。
    """

    def __init__(
        self,
        context_manager,
        cleanup_interval_minutes: int = 1440,
        max_session_age_days: int = 30,
    ):
        self.context_manager = context_manager
        self.cleanup_interval = timedelta(minutes=cleanup_interval_minutes)
        self.max_session_age = timedelta(days=max_session_age_days)
        self._task: Optional[asyncio.Task] = None
        self._running = False

    async def start(self):
        """启动清理任务"""
        if self._running:
            logger.warning("主会话库清理任务已在运行")
            return

        self._running = True
        self._task = asyncio.create_task(self._cleanup_loop())
        logger.info(
            f"主会话库清理任务已启动，间隔: {self.cleanup_interval}, "
            f"保留: {self.max_session_age.days} 天"
        )

    async def stop(self):
        """停止清理任务"""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("主会话库清理任务已停止")

    async def _cleanup_loop(self):
        """清理循环（单次失败不影响后续轮次）"""
        while self._running:
            try:
                await self._perform_cleanup()
            except Exception as e:
                logger.warning(f"主会话库清理失败: {e}")

            await asyncio.sleep(self.cleanup_interval.total_seconds())

    async def _perform_cleanup(self) -> int:
        """执行一次清理，返回删除的会话数。"""
        cutoff = datetime.now() - self.max_session_age
        count = self.context_manager.delete_sessions_before(cutoff)
        if count > 0:
            logger.info(f"已清理主会话库 {count} 个长期未活动会话")
        return count

    async def run_once(self):
        """立即执行一次清理"""
        return await self._perform_cleanup()


# 全局清理任务实例
_cleanup_task: Optional[SessionCleanupTask] = None


async def start_session_cleanup(
    session_store: SessionStore, cleanup_interval_minutes: int = 60, max_session_age_days: int = 30
):
    """启动全局会话清理任务"""
    global _cleanup_task
    if _cleanup_task is None:
        _cleanup_task = SessionCleanupTask(
            session_store=session_store,
            cleanup_interval_minutes=cleanup_interval_minutes,
            max_session_age_days=max_session_age_days,
        )
    await _cleanup_task.start()


async def stop_session_cleanup():
    """停止全局会话清理任务"""
    global _cleanup_task
    if _cleanup_task:
        await _cleanup_task.stop()
        _cleanup_task = None


# 全局主会话库清理任务实例
_context_cleanup_task: Optional[ContextSessionCleanupTask] = None


async def start_context_session_cleanup(
    context_manager,
    cleanup_interval_minutes: int = 1440,
    max_session_age_days: int = 30,
):
    """启动主会话库（data/sessions.db）保留期清理任务"""
    global _context_cleanup_task
    if _context_cleanup_task is None:
        _context_cleanup_task = ContextSessionCleanupTask(
            context_manager=context_manager,
            cleanup_interval_minutes=cleanup_interval_minutes,
            max_session_age_days=max_session_age_days,
        )
    await _context_cleanup_task.start()


async def stop_context_session_cleanup():
    """停止主会话库保留期清理任务"""
    global _context_cleanup_task
    if _context_cleanup_task:
        await _context_cleanup_task.stop()
        _context_cleanup_task = None

