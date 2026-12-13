"""DreamTalk 应用门面：入睡、共演、插话、醒来与清醒侧读取。

本模块只依赖端口协议与 ``core/`` 纯领域层，不直接依赖 FastAPI / SQLite /
ModelRouter：LLM、存储、记忆源、随机源、时钟与事件出口全部由构造注入。
同步存储调用统一放入线程池（``asyncio.to_thread``），事件推送异常隔离，
失败只告警、不影响梦境推进。

事件口径（载荷只含会话状态与回合，不含梦外上下文）：

- ``dream.session_started``：会话创建后推送一次
- ``dream.turn_added``：每个新增回合推送一次（加载旧回合数做差）
- ``dream.session_completed``：会话结束（含醒来、无梦、达到最大轮数）推送一次

章节拐点（T7b）：每章开始时经注入判定取一次方向/强度并绑定，章内复用，切章失败回退
上一章或 ``null``，章节记录可由 ``list_chapters()`` 读取；绑定只经注入的 T12 发布入口
对外生效，不改变 Dream 内容生成逻辑。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import random
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from .adapters.events import NullEventSink
from .core.dialogue import DialogueConfig, DreamDialogue
from .core.errors import DreamTalkError, InvalidMode, StoreError
from .core.models import (
    CONTRACT_VERSION,
    MODES,
    STATUS_ENDED,
    DreamRecall,
    DreamSession,
    MemoryMaterial,
    SessionView,
    Turn,
)
from .core.modes import ModeWeights, select_mode
from .ports import (
    Clock,
    EventSink,
    LLMClient,
    MemorySource,
    RandomSource,
    SessionStore,
)

logger = logging.getLogger(__name__)

_AUTO_MODE = "auto"


class _SystemClock:
    """默认时钟：使用本机当前时间。"""

    def now(self) -> datetime:
        """返回当前时间。"""
        return datetime.now()


class DreamTalkService:
    """DreamTalk 门面：把端口调用编排为一场可推进、可醒来的梦。

    Args:
        dreamer: 梦者角色 LLM 客户端
        director: 潜意识导演角色 LLM 客户端
        store: 会话与回合存储（同步短操作，由本类放入线程池）
        memory_source: 记忆素材源；缺省时以空素材入睡
        events: 事件出口；缺省为 ``NullEventSink()``
        rng: 随机源（模式判定用）；缺省为 ``random.Random()``
        clock: 时钟；缺省为系统时钟
        dialogue_config: 编排参数；缺省使用 ``DialogueConfig()``
        mode_weights: 自动模式基础权重；缺省使用 ``ModeWeights()``
        enabled: 服务开关，仅影响 ``get_status()`` 的状态口径
        chapter_rule: 章节拐点规则（``ChapterRule`` 或等价配置映射）；缺省按默认规则
        chapter_decider: 章节判定 callable（``payload -> Mapping``），等价于 CX-S 判定注入点
        chapter_injector: 章节绑定发布 callable（接收章节记录字典，即既有 T12 注入入口）
    """

    def __init__(
        self,
        *,
        dreamer: LLMClient,
        director: LLMClient,
        store: SessionStore,
        memory_source: Optional[MemorySource] = None,
        events: Optional[EventSink] = None,
        rng: Optional[RandomSource] = None,
        clock: Optional[Clock] = None,
        dialogue_config: Optional[DialogueConfig] = None,
        mode_weights: Optional[ModeWeights] = None,
        enabled: bool = True,
        chapter_rule: Optional[Any] = None,
        chapter_decider: Optional[Callable[[Dict[str, Any]], Any]] = None,
        chapter_injector: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ):
        self._dreamer = dreamer
        self._director = director
        self._store = store
        self._memory_source = memory_source
        self._events = events if events is not None else NullEventSink()
        self._rng = rng if rng is not None else random.Random()
        self._clock = clock if clock is not None else _SystemClock()
        self._mode_weights = mode_weights if mode_weights is not None else ModeWeights()
        self._enabled = bool(enabled)
        self._sessions_started = 0
        self._locks: Dict[str, asyncio.Lock] = {}
        self._chapter_decider = chapter_decider
        self._chapter_injector = chapter_injector
        self._chapter_binder = _build_chapter_binder(chapter_rule)
        self._chapter_records: Dict[str, List[Dict[str, Any]]] = {}
        # 事件由门面统一推送（会话/回合/结束各一次），编排器不再重复推送
        self._dialogue = DreamDialogue(
            dreamer=dreamer,
            director=director,
            store=store,
            rng=self._rng,
            clock=self._clock,
            config=dialogue_config,
        )

    # ================================================================ 入睡
    async def start_session(
        self,
        agent_id: str = "default",
        mode: str = "auto",
    ) -> SessionView:
        """创建一场梦境会话。

        记忆素材由注入的 ``MemorySource`` 采集一次（无 source 时为空素材），
        采集失败降级为空素材；显式 ``memory`` 且无当天记忆时抛
        ``NoMemoryMaterial``；显式非法模式抛 ``InvalidMode``。

        Args:
            agent_id: agent 标识，空值按 ``default`` 处理
            mode: auto / memory / wild / dreamless，默认 auto

        Returns:
            SessionView: 会话 + 本场回合（已结束时含醒来摘要）

        Raises:
            InvalidMode: 模式不在允许枚举内（422）
            NoMemoryMaterial: 显式记忆梦但采集素材无当天记忆（422）
            StoreError: 会话存储不可用（500）
        """
        agent = _clean_text(agent_id) or "default"
        requested = _clean_text(mode) or _AUTO_MODE
        forced: Optional[str] = None if requested == _AUTO_MODE else requested
        if forced is not None and forced not in MODES:
            raise InvalidMode(f"未知梦境模式: {requested}")

        material = await self._collect_material(agent)
        last_mode = await self._store_call(self._store.last_mode, agent)
        chosen, reason = select_mode(
            material.day_memories,
            material.emotion,
            self._mode_weights,
            self._rng,
            forced=forced,
            last_mode=last_mode,
        )
        view = await self._dialogue.start(material, chosen, reason, agent_id=agent)
        self._sessions_started += 1
        # 首章绑定：会话建立后按章节规则取一次方向/强度（章内后续回合复用）；
        # 无梦或首轮即结束的会话不产生章节记录（后续没有生成轮可绑定）。
        if view.turns and view.session.status != STATUS_ENDED:
            self._bind_chapter(view.session.id, view.turns)
        await self._emit(
            "dream.session_started",
            {
                "session_id": view.session.id,
                "agent_id": view.session.agent_id,
                "mode": view.session.mode,
                "status": view.session.status,
            },
        )
        await self._emit_turns(view.session.id, view.turns)
        if view.session.status == STATUS_ENDED:
            await self._emit_completed(view.session)
        return view

    # ================================================================ 推进
    async def interject(self, session_id: str, content: str) -> SessionView:
        """醒者插话并推进一轮；内容为空等价于继续做梦。

        Raises:
            SessionNotFound: 会话不存在（404）
            SessionEnded: 会话已结束（409）
            StoreError: 会话存储不可用（500）
        """
        if not _clean_text(content):
            return await self._progress(session_id, advance=True)
        return await self._progress(session_id, content=content)

    async def advance(self, session_id: str) -> SessionView:
        """不插话，直接推进一轮。

        Raises:
            SessionNotFound: 会话不存在（404）
            SessionEnded: 会话已结束（409）
            StoreError: 会话存储不可用（500）
        """
        return await self._progress(session_id, advance=True)

    async def wake(self, session_id: str) -> SessionView:
        """主动醒来：结束会话并生成醒来摘要。

        Raises:
            SessionNotFound: 会话不存在（404）
            SessionEnded: 会话已结束（重复醒来，409）
            StoreError: 会话存储不可用（500）
        """
        lock = self._lock_for(session_id)
        async with lock:
            view = await self._dialogue.wake(session_id)
            self._close_chapters(session_id, view.turns)
            await self._emit_completed(view.session)
            return view

    # ================================================================ 读取
    async def get_session(self, session_id: str) -> SessionView:
        """读取梦境档案（会话 + 全部回合）。

        Raises:
            SessionNotFound: 会话不存在（404）
        """
        return await self._dialogue.get_session(session_id)

    def list_chapters(self, session_id: str) -> List[Dict[str, Any]]:
        """读取本场梦境的章节绑定记录（``chapter_id/direction/intensity/knob/intent_id``）。

        记录按章节顺序返回；章节注入不可用时返回空列表，不影响梦境推进。
        """
        binder = self._chapter_binder
        if binder is not None:
            try:
                return binder.bindings(session_id)
            except Exception as exc:  # noqa: BLE001 - 读取失败按空记录降级
                logger.debug("动机 v2 Dream 章节记录读取降级: %s", exc)
        return [dict(item) for item in self._chapter_records.get(str(session_id or "dreamtalk"), [])]

    async def list_sessions(
        self,
        agent_id: str = "default",
        limit: int = 20,
    ) -> List[DreamSession]:
        """按 agent 过滤，按创建时间倒序列出最近会话（不含回合）。"""
        agent = _clean_text(agent_id) or "default"
        return await self._store_call(
            self._store.list_sessions, agent, max(int(limit), 0)
        )

    async def get_recall(self, session_id: str) -> DreamRecall:
        """读取清醒侧摘要（不含回合）。

        Raises:
            SessionNotFound: 会话不存在（404）
            SessionEnded: 会话尚未结束，暂无可读摘要（409）
        """
        return await self._dialogue.get_recall(session_id)

    async def list_recalls(
        self,
        agent_id: str = "default",
        limit: int = 20,
    ) -> List[DreamRecall]:
        """按 agent 过滤，列出已结束会话的摘要（不含回合）。"""
        count = max(int(limit), 0)
        sessions = await self.list_sessions(agent_id, count)
        recalls = [
            DreamRecall.from_session(session)
            for session in sessions
            if session.status == STATUS_ENDED
        ]
        return recalls[:count]

    # ================================================================ 状态
    def get_status(self) -> Dict[str, Any]:
        """返回服务状态（status / enabled / contract_version / sessions）。"""
        return {
            "status": "idle" if self._enabled else "disabled",
            "enabled": self._enabled,
            "contract_version": CONTRACT_VERSION,
            "sessions": self._sessions_started,
        }

    # ================================================================ 内部实现
    async def _progress(
        self,
        session_id: str,
        *,
        content: Optional[str] = None,
        advance: bool = False,
    ) -> SessionView:
        """串行化推进同一会话，并按「旧回合数做差」推送新增回合事件。"""
        lock = self._lock_for(session_id)
        async with lock:
            # T12 接入点：插话与续梦共用本入口，两种语义各入库一次（失败静默）。
            # 放在门面而非 core：core 层纯度测试禁止反向依赖 server.* 模块。
            self._record_affect_turn(session_id, content or "")
            previous = await self._store_call(self._store.get_turns, session_id)
            # T7b：开新章则判定一次并绑定本章方向/强度，章内复用（判定失败不阻断生成）
            self._bind_chapter(session_id, previous)
            if advance:
                view = await self._dialogue.advance(session_id)
            else:
                view = await self._dialogue.interject(session_id, content or "")
            await self._emit_turns(session_id, view.turns[len(previous) :])
            if view.session.status == STATUS_ENDED:
                self._close_chapters(session_id, view.turns)
                await self._emit_completed(view.session)
            return view

    def _record_affect_turn(self, session_id: str, content: str) -> None:
        """T12 接入点：DreamTalk 用户回合单点入库（插话与续梦均记一次，失败静默）。

        续梦（``content`` 为空）不产生 ``awakened`` 回合，但同样是一轮用户可见的梦内
        推进，故以固定占位文本入库，避免"续梦无事件"；通道不可用不影响梦境生成，
        也不影响 ``dream.turn_added`` 等既有事件。
        """
        try:
            from server.services.emotion_instruction_service import record_affect_event

            record_affect_event(
                "dreamtalk_turn",
                agent_id="dreamtalk",
                session_id=str(session_id or "dreamtalk"),
                text=(content or "").strip() or "继续做梦",
            )
        except Exception as e:  # noqa: BLE001 - 动机通道绝不阻断梦境链路
            logger.debug("动机 v2 DreamTalk 事件入库降级: %s", e)

    # ---------------------------------------------------------------- 章节拐点（T7b）
    def _bind_chapter(self, session_id: str, turns: List[Turn]) -> None:
        """T7b：每章开始时判定并绑定方向/强度，章内复用，失败不阻断梦境生成。

        判定 callable 由构造注入（= CX-S 判定的接入点）；判定缺失、返回非法或抛异常时
        绑定器回退上一章或 ``null``。章节记录按会话追加，仅**新章**经注入的发布入口
        （既有 T12 协议）对外发布；不改 Dream 内容生成逻辑。
        """
        binder = self._chapter_binder
        if binder is None:
            return
        key = str(session_id or "dreamtalk")
        try:
            binding = binder.bind(
                key,
                turns,
                decider=self._chapter_decider,
                context={"agent_id": "dreamtalk", "session_id": key},
            )
        except Exception as exc:  # noqa: BLE001 - 章节绑定失败不得影响梦境
            logger.debug("动机 v2 Dream 章节绑定降级: %s", exc)
            return
        if binding is None:
            return
        records = self._chapter_records.setdefault(key, [])
        if records and records[-1].get("chapter_id") == binding.chapter_id:
            return
        record = binding.to_dict()
        record["session_id"] = key
        records.append(record)
        self._publish_chapter(record)

    def _publish_chapter(self, record: Dict[str, Any]) -> None:
        """把章节绑定交给注入的发布入口（既有 T12 协议）；失败只降级。"""
        if self._chapter_injector is None:
            return
        try:
            self._chapter_injector(dict(record))
        except Exception as exc:  # noqa: BLE001 - 注入通道绝不阻断梦境链路
            logger.debug("动机 v2 Dream 章节注入降级: %s", exc)

    def _close_chapters(self, session_id: str, turns: List[Turn]) -> None:
        """梦境结束时回填末章 ``end_turn``（含已发布记录）。"""
        binder = self._chapter_binder
        if binder is None or not turns:
            return
        key = str(session_id or "dreamtalk")
        end_turn = len(turns) - 1
        try:
            binder.close(key, end_turn)
        except Exception as exc:  # noqa: BLE001 - 收尾失败不影响醒来摘要
            logger.debug("动机 v2 Dream 章节收尾降级: %s", exc)
            return
        records = self._chapter_records.get(key)
        if records:
            records[-1]["end_turn"] = end_turn

    def _lock_for(self, session_id: str) -> asyncio.Lock:
        """取会话级推进锁，保证同一会话的插话 / 醒来不交叉。"""
        lock = self._locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_id] = lock
        return lock

    async def _collect_material(self, agent_id: str) -> MemoryMaterial:
        """入睡时采集一次素材快照；无源或失败时返回空素材。"""
        if self._memory_source is None:
            return MemoryMaterial(source="cxo")
        try:
            material = self._memory_source.collect(agent_id)
            if inspect.isawaitable(material):
                material = await material
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 采集失败降级为空素材
            logger.warning("梦境记忆素材采集失败，按空素材入睡: %s", exc)
            return MemoryMaterial(source="cxo")
        if not isinstance(material, MemoryMaterial):
            logger.warning("记忆源返回了非 MemoryMaterial 快照，按空素材入睡")
            return MemoryMaterial(source="cxo")
        return material

    async def _store_call(self, func, *args, **kwargs):
        """把同步短存储操作放入线程池，并把未知异常适配为 ``StoreError``。"""
        try:
            return await asyncio.to_thread(func, *args, **kwargs)
        except asyncio.CancelledError:
            raise
        except DreamTalkError:
            raise
        except Exception as exc:  # noqa: BLE001 - 存储故障统一为领域 500 语义
            raise StoreError(f"梦境存储不可用: {exc}") from exc

    # ---------------------------------------------------------------- 事件
    async def _emit_turns(self, session_id: str, turns: List[Turn]) -> None:
        """逐个推送新增回合事件。"""
        for turn in turns:
            await self._emit(
                "dream.turn_added",
                {"session_id": session_id, "turn": turn.to_dict()},
            )

    async def _emit_completed(self, session: DreamSession) -> None:
        """推送会话结束事件。"""
        await self._emit(
            "dream.session_completed",
            {
                "session_id": session.id,
                "mode": session.mode,
                "title": session.title,
                "summary": session.summary,
                "status": session.status,
            },
        )

    async def _emit(self, event_type: str, data: Dict[str, Any]) -> None:
        """推送事件；事件失败不得影响梦境推进。"""
        try:
            await self._events.emit(event_type, data)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 事件失败不得影响梦境
            logger.warning("梦境事件推送失败: %s (%s)", event_type, exc)


def _clean_text(value: Any) -> str:
    """去除首尾空白；非字符串或 None 返回空串。"""
    if value is None:
        return ""
    return str(value).strip()


def _build_chapter_binder(rule: Optional[Any]) -> Optional[Any]:
    """构造章节绑定器；导入或构造失败返回 ``None``（章节注入整体降级，梦境照常推进）。"""
    try:
        from server.autonomy.core.affect.dream_chapters import ChapterBinder, ChapterRule

        active = rule if isinstance(rule, ChapterRule) else ChapterRule.from_mapping(rule)
        return ChapterBinder(active)
    except Exception as exc:  # noqa: BLE001 - 章节规则不可用不得影响梦境
        logger.debug("动机 v2 Dream 章节规则不可用: %s", exc)
        return None
