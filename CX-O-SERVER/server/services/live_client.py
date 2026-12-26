"""
Live 客户端处理器
处理直播弹幕等实时消息
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from typing import Optional, TYPE_CHECKING

from server.core.utils import run_io
from server.services.marker_adapter import MarkerAdapter
from server.services.context_manager import get_context_manager
from server.services.firewall import FilterResult, get_firewall_service
from server.services.frontend_marker import get_frontend_marker
from server.services.live_feedback import LiveFeedbackTracker, get_live_feedback_tracker
from server.services.vad_processor import ensure_stream_processor_configured
from server.services.asr_interrupt import get_asr_interrupt_module
from server.services.agent_interrupt_user import get_agent_interrupt_module
from server.services.voice_context import reset_active_client_id, set_active_client_id

if TYPE_CHECKING:
    from server.core.websocket.manager import WebSocketManager

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# 弹幕反馈 fire-and-forget 信号量（无界 create_task 限流）
# 超限时非阻塞丢弃，防止实录弹幕流下任务无限堆积；按事件循环缓存避免跨 loop 错环。
# --------------------------------------------------------------------------- #
_danmaku_sem: Optional[asyncio.Semaphore] = None
_danmaku_sem_loop: Optional[asyncio.AbstractEventLoop] = None


def _get_danmaku_sem() -> asyncio.Semaphore:
    """获取模块级弹幕反馈并发信号量（可配置大小）。"""
    global _danmaku_sem, _danmaku_sem_loop
    loop = asyncio.get_running_loop()
    if _danmaku_sem is None or _danmaku_sem_loop is not loop:
        from server.config import get_config

        size = max(1, get_config().executor.danmaku_concurrency)
        _danmaku_sem = asyncio.Semaphore(size)
        _danmaku_sem_loop = loop
    return _danmaku_sem


async def _acquire_danmaku_slot() -> bool:
    """非阻塞申请一个弹幕反馈并发槽；已满返回 False（本次丢弃，防任务无限堆积）。"""
    sem = _get_danmaku_sem()
    if sem.locked():  # 已满直接丢弃，不排队
        return False
    await sem.acquire()
    return True


def _release_danmaku_slot() -> None:
    """归还弹幕反馈并发槽（须在事件循环线程内调用）。"""
    _get_danmaku_sem().release()


# fire-and-forget 反馈任务强引用集（仿 vad_processor._track_background_task）：
# 裸 create_task 的任务在完成前若失去所有引用，可能被 GC 提前回收而静默中断。
_feedback_tasks: set = set()


# --------------------------------------------------------------------------- #
# R9-03: live 打断判定后台任务并发信号量（无界 fire-and-forget 限流）
# 同构接入 vad_processor._get_interrupt_sem 护栏模式：按事件循环缓存，
# 超限非阻塞丢弃，防任务无限堆积；配置与 vad_processor 同源
# （executor.interrupt_concurrency）。
# --------------------------------------------------------------------------- #
_interrupt_sem: Optional[asyncio.Semaphore] = None
_interrupt_sem_loop: Optional[asyncio.AbstractEventLoop] = None


# --------------------------------------------------------------------------- #
# Task 3: 弹幕模型审核（firewall_v3）后台任务并发信号量
# 同构 _get_interrupt_sem 护栏：按事件循环缓存、超限非阻塞丢弃、防任务无限堆积。
# --------------------------------------------------------------------------- #
_moderation_sem: Optional[asyncio.Semaphore] = None
_moderation_sem_loop: Optional[asyncio.AbstractEventLoop] = None

# 恶意弹幕拉黑默认时长（秒）；v3 配置缺席时兜底（与 suspect.escalate_block_sec 默认一致）
_DEFAULT_MODERATION_BLOCK_SEC = 1800

# 模型审核后台任务强引用集（防 GC 提前回收）
_moderation_tasks: set = set()

# --------------------------------------------------------------------------- #
# firewall_stats 帧广播节流（模块级时间戳，≥1.0s 才下发一次）
# 高频弹幕/处置下逐条广播统计会刷屏，故对齐「增量刷新」语义做节流；
# 失败由 `_safe_channel_send` 兜底，不影响主流程。
# --------------------------------------------------------------------------- #
_STATS_BROADCAST_MIN_INTERVAL = 1.0
_last_stats_broadcast: float = float("-inf")


def _reset_stats_broadcast_throttle() -> None:
    """重置 `firewall_stats` 广播节流时间戳（测试用；下次调用立即下发）。"""
    global _last_stats_broadcast
    _last_stats_broadcast = float("-inf")


# 独立模型通道预热任务强引用集（防 GC 提前回收）
_warmup_tasks: set = set()


def _get_moderation_sem() -> asyncio.Semaphore:
    """获取模块级弹幕模型审核并发信号量（大小取 executor.danmaku_concurrency，缺省 4）。"""
    global _moderation_sem, _moderation_sem_loop
    loop = asyncio.get_running_loop()
    if _moderation_sem is None or _moderation_sem_loop is not loop:
        from server.config import get_config

        try:
            size = int(get_config().executor.danmaku_concurrency)
        except Exception:  # 配置不可读时兜底，不得阻断弹幕热路径
            size = 4
        _moderation_sem = asyncio.Semaphore(max(1, size))
        _moderation_sem_loop = loop
    return _moderation_sem


# --------------------------------------------------------------------------- #
# Task 3: 审核流水线幂等接线（落库钩子 / 可疑升级回调 / 运行期配置）
# --------------------------------------------------------------------------- #
# 内容防火墙可热应用的规则键（与 FirewallService.set_config 认识的键一一对应）；
# live.firewall 里的 llm/blocking/decision/rules 等非内容防火墙语义键忽略。
_FIREWALL_RULE_KEYS = (
    "enabled",
    "max_messages_per_second",
    "max_messages_per_minute",
    "duplicate_threshold",
    "duplicate_window_seconds",
    "min_message_length",
    "max_message_length",
    "blocked_patterns",
    "blocked_users",
    "rate_limit_enabled",
    "duplicate_filter_enabled",
    "length_filter_enabled",
    "user_filter_enabled",
    "pattern_filter_enabled",
)

# 幂等标记：装配只执行一次（进程内首个 live 连接建立时触发）
_WIRED = False


def _persist_disposition(entry: dict) -> bool:
    """处置留痕落库实现：写入 MemoryManager 的 rejected_content 表。

    延迟导入 `server.dependencies.get_memory_manager`（全局 ServiceState），
    避免 firewall ↔ memory 的循环依赖；服务未就绪或写入失败时抛异常，
    由 `FirewallService.record_disposition` 捕获并累加 `stats["persist_skipped"]`
    （不静默谎报成功）。
    """
    from server.dependencies import get_memory_manager

    manager = get_memory_manager()
    decision = {
        "location": "rejected",
        "reason": entry.get("reason") or "firewall_drop",
        "quality_score": 0.0,
        "decision_point": "D6_REJECT",
        "session_id": entry.get("msg_id") or "",
        "rubric_snapshot": {"retention_days": 30},
    }
    return bool(manager.write_with_decision(entry.get("content", ""), decision, metadata=dict(entry)))


def _escalate_block(user_id: str, block_sec: int, reason: str) -> bool:
    """可疑升级回调（firewall_v3.suspect 达阈值时调用）：拉黑 + 处置留痕。

    C3c 补齐：除 `add_block` 外必须写一条处置记录（`decision="block"` /
    `action="block"` / `reason="suspect_escalation"` / `source="moderation"`），
    否则 `/api/firewall/rejected` 中查不到升级痕迹（证据链断裂）。
    `count_block` 保持默认 False——升级拉黑不是「本批次内容被拦截」，不并入
    `blocked` 分桶，避免与模型层拦截重复记账。
    """
    firewall = get_firewall_service()
    try:
        firewall.add_block(
            user_id, reason=reason, duration_sec=block_sec
        )
        logger.warning(
            "可疑弹幕累计升级拉黑: user=%s 时长=%ss 原因=%s", user_id, block_sec, reason
        )
    except Exception as e:  # 拉黑失败不得影响审核主路径（firewall_v3 侧已兜底）
        logger.warning(f"可疑升级拉黑失败 user={user_id}: {e}")
        return False
    try:
        firewall.record_disposition(
            FilterResult(
                allowed=False,
                reason="suspect_escalation",
                filtered_content="",
                original_content="",
                risk=100,
                decision="block",
                action="block",
            ),
            source="moderation",
            user_id=user_id,
            username="",
        )
    except Exception as e:  # 留痕失败不得影响审核主路径
        logger.warning(f"可疑升级处置留痕失败 user={user_id}: {e}")
    return True


def _content_gate_moderation(user_id: str, content: str):
    """autonomy 闸门（ContentGate）的模型层复核钩子：复用同一审核服务。

    D4 三入口口径对齐：`(user_id, content)` 直接交给
    `firewall_v3.judge_many`，与 `/ws/live`、互动房间入口共用同一模型审核实现，
    从而「规则未命中但模型判恶意」的内容在三入口得到一致判定。
    返回协程由 ContentGate 调度；服务不可用时异常由调用方吞掉（只跳过不阻断）。
    """
    from server.services.firewall_v3 import get_firewall_v3_service

    return get_firewall_v3_service().judge_many([(user_id or "", content or "")])


def _wire_firewall_services() -> None:
    """装配防火墙运行期依赖（幂等，`_WIRED` 防重复）。

    1) `firewall.set_persist_hook`：处置留痕落到 rejected_content 表；
    2) `firewall_v3.set_escalate_callback`：可疑风险分达阈值时拉黑 + 留痕；
    3) `content_gate.set_default_moderation_hook`：autonomy 闸门复用同一模型审核；
    4) `firewall_v3.apply_config` / `firewall.set_config`：把当前配置节应用到
       运行实例（保持既有限值初始化不变，只补 `limits.firewall` 与运行时属性）。
    任何一步失败仅日志，不得阻断 live 连接建立。
    """
    global _WIRED
    if _WIRED:
        return
    _WIRED = True

    from server.services import firewall as firewall_mod

    try:
        firewall_mod.set_persist_hook(_persist_disposition)
    except Exception as e:  # 钩子注入失败只降级为内存留痕
        logger.warning(f"防火墙落库钩子注入失败（降级为内存留痕）: {e}")

    try:
        from server.services.firewall_v3 import set_escalate_callback

        set_escalate_callback(_escalate_block)
    except Exception as e:
        logger.warning(f"可疑升级回调注入失败: {e}")

    try:
        from server.autonomy.safety.gate import content_gate as content_gate_mod

        content_gate_mod.set_default_moderation_hook(_content_gate_moderation)
    except Exception as e:  # 闸门钩子注入失败时闸门仍以规则层工作（不放宽拒绝）
        logger.warning(f"内容闸门模型复核钩子注入失败: {e}")

    try:
        from server.config import get_config

        cfg = get_config()
    except Exception as e:
        logger.warning(f"防火墙运行期配置读取失败，沿用单例默认值: {e}")
        return

    try:
        from server.services.firewall_v3 import get_firewall_v3_service

        raw = getattr(cfg, "firewall_v3", None)
        if raw is None:
            raw = {}
        elif hasattr(raw, "model_dump"):
            raw = raw.model_dump()
        get_firewall_v3_service().apply_config(raw)
    except Exception as e:
        logger.warning(f"firewall_v3 运行期配置应用失败，沿用内置默认值: {e}")

    # 独立模型通道尽力预热：httpx 首次构造在本机约 8.5s（同步开销），
    # 不预热则首条弹幕的模型复核必然超时降级。预热异步进行且失败静默。
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # 无运行事件循环（同步调用/测试）：跳过预热
        loop = None
    if loop is not None:
        try:
            from server.services.firewall_v3 import get_firewall_v3_service as _get_v3

            warmup_task = loop.create_task(_get_v3().warmup())
            _warmup_tasks.add(warmup_task)
            warmup_task.add_done_callback(_warmup_tasks.discard)
        except Exception as e:
            logger.debug(f"独立模型通道预热未启动（忽略）: {e}")

    try:
        rules: dict = {}
        limits = getattr(getattr(cfg, "limits", None), "firewall", None)
        for key in _FIREWALL_RULE_KEYS:
            value = getattr(limits, key, None)
            if value is not None:
                rules[key] = value
        runtime_rules = getattr(cfg, "firewall", None)
        if isinstance(runtime_rules, dict):
            for key in _FIREWALL_RULE_KEYS:
                if key in runtime_rules:
                    rules[key] = runtime_rules[key]
            ignored = [k for k in runtime_rules if k not in _FIREWALL_RULE_KEYS]
            if ignored:
                logger.debug(
                    "live.firewall 含非内容防火墙语义键，已忽略: %s", ignored
                )
        if rules:
            get_firewall_service().set_config(rules)
    except Exception as e:
        logger.warning(f"防火墙运行期规则应用失败，沿用已初始化阈值: {e}")


def _get_interrupt_sem() -> asyncio.Semaphore:
    """获取模块级打断判定并发信号量（可配置大小，超限丢弃，防任务无限堆积）。"""
    global _interrupt_sem, _interrupt_sem_loop
    loop = asyncio.get_running_loop()
    if _interrupt_sem is None or _interrupt_sem_loop is not loop:
        from server.config import get_config

        size = max(1, get_config().executor.interrupt_concurrency)
        _interrupt_sem = asyncio.Semaphore(size)
        _interrupt_sem_loop = loop
    return _interrupt_sem


# --------------------------------------------------------------------------- #
# W5: live 会话 AI 回复链路（stream/response）与字幕播报同步（tts_sync/tick/end）
# --------------------------------------------------------------------------- #
# live 文本回复使用默认 agent（live 连接无 agent_id 概念，对齐 chat 处理器回退口径）
_LIVE_REPLY_AGENT_ID = "default"
# live 回复 token 上限：直播互动场景控制单轮生成时长（防御性，低于常规聊天默认值）
_LIVE_REPLY_MAX_TOKENS_CAP = 512
# 字幕播报近似参数：live 路径无真实 TTS 播放与音频下行通道（前端 useLiveWebSocket
# 忽略二进制帧），无真实时长源，按中文 TTS 常速（约 5 字/秒）估算；tick 为进度心跳间隔。
_LIVE_TTS_MS_PER_CHAR = 200
_LIVE_TTS_MIN_DURATION_MS = 800
_LIVE_TTS_TICK_INTERVAL = 0.2

# fire-and-forget 回复任务强引用集（仿 _feedback_tasks，防 GC 提前回收）
_reply_tasks: set = set()

# fire-and-forget 字幕播报任务强引用集（仿 _reply_tasks，防 GC 提前回收）
_announce_tasks: set = set()

# 回复分句正则：按句末标点（含换行）零宽切分，标点保留在前句
_REPLY_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;\n])")


def _split_reply_sentences(text: str) -> list:
    """把回复文本按句切分（保留标点），用于逐句字幕播报同步。"""
    parts = [p.strip() for p in _REPLY_SENTENCE_SPLIT_RE.split(text or "") if p.strip()]
    if not parts and text and text.strip():
        parts = [text.strip()]
    return parts


class LiveClientHandler:
    """直播客户端处理器——处理直播弹幕、礼物、进入等实时消息与音频流。"""

    def __init__(self, manager: "WebSocketManager", client_id: str, client_config: dict):
        self.manager = manager
        self.client_id = client_id
        self.client_config = client_config
        self.marker_adapter = MarkerAdapter()
        self.context_manager = get_context_manager()
        self.firewall = get_firewall_service()
        self.frontend_marker = get_frontend_marker()
        self.feedback_tracker: LiveFeedbackTracker = get_live_feedback_tracker()
        self._session_id: Optional[str] = None
        # W5: 在途回复生成任务引用（in-flight 守卫 + 强引用跟踪）
        self._reply_task: Optional["asyncio.Task"] = None
        # R9-03: utterance 代际（新一段语音 speech_start 时推进）——
        # 打断判定后台任务提交时捕获代际，执行时比对，过期判定丢弃，
        # 防旧判定结果作用新 utterance（对齐 vad_processor 代际护栏语义）
        self._utterance_epoch: int = 0
        # R9-03: 打断判定后台任务强引用集（防 GC 提前回收）
        self._interrupt_tasks: set = set()
        # R9-05: 字幕播报 per-client 锁——多轮回复的播报任务串行排队，
        # 防双任务同时推同一字幕队列
        self._announce_lock: asyncio.Lock = asyncio.Lock()
        # R9-05: 在途播报任务引用（供测试/观测；fire-and-forget 主引用在
        # 模块级 _announce_tasks 强引用集）
        self._announce_task: Optional["asyncio.Task"] = None
        # Task 3: 首个连接建立时幂等装配审核流水线（落库钩子/升级回调/运行期配置）
        try:
            _wire_firewall_services()
        except Exception as e:  # 装配失败不得阻断连接建立
            logger.warning(f"审核流水线装配失败（降级为内存审核）: {e}")

    async def handle_message(self, websocket, message: dict, client_id: str):
        msg_type = message.get("type")

        try:
            if msg_type == "init":
                await self._handle_init(websocket, message)
            elif msg_type == "danmaku":
                await self._handle_danmaku(websocket, message)
            elif msg_type == "gift":
                await self._handle_gift(websocket, message)
            elif msg_type == "enter":
                await self._handle_enter(websocket, message)
            elif msg_type == "config":
                await self._handle_config(websocket, message)
            elif msg_type == "text":
                await self._handle_text(websocket, message)
            elif msg_type == "interrupt":
                await self._handle_interrupt(websocket, message)
            elif msg_type == "stop_tts":
                await self._handle_stop_tts(websocket, message)
            else:
                logger.warning(f"Unknown live message type: {msg_type}")
        except Exception as e:
            # E1 修复：8 种消息分派异常不再向上穿透断连 /ws/live——留痕后向
            # 该连接回发 error 帧（与 manager type 路由 error 回发格式一致），
            # 连接保持存活，由调用方收帧循环继续。
            logger.warning(
                f"Live message handling failed type={msg_type} client={client_id}: {e}"
            )
            try:
                await self.manager.send_message(
                    self.client_id,
                    {"type": "error", "error": f"处理消息失败: {str(e)}"},
                )
            except Exception as send_err:
                logger.debug(f"live error 帧回发失败 client={self.client_id}: {send_err}")

    async def handle_audio(self, websocket, audio_data: bytes, client_id: str):
        # 注入当前语音会话 client_id 到 contextvars（工具执行读取）
        token = set_active_client_id(self.client_id)
        try:
            # per-client 并发化：按 client_id 取独立处理器实例（会话间 VAD/ASR 不串扰）
            stream_processor = ensure_stream_processor_configured(self.client_id)
            result = await stream_processor.process_audio_chunk(audio_data)

            vad_result = result.get("vad", {})
            asr_result = result.get("asr")

            if vad_result.get("state_changed"):
                status = "speech_start" if vad_result["is_speaking"] else "speech_end"
                if status == "speech_start":
                    # R9-03: 新 utterance 开始 → 推进代际，使上一句仍在排队/
                    # 执行中的打断判定过期丢弃（防旧判定结果作用新 utterance）
                    self._utterance_epoch += 1
                await self.manager.send_message(self.client_id, {
                    "type": "vad_status",
                    "data": {
                        "status": status,
                        "speech_duration_ms": vad_result.get("speech_duration_ms", 0)
                    }
                })

            if asr_result:
                text = asr_result.get("text", "")
                if text:
                    # 声纹说话人（仅注册命中带名；未注册 spk_N 伪名不外发）
                    _spk_name = asr_result.get("speaker_name") or (asr_result.get("speaker_id") if asr_result.get("speaker_registered") else "")
                    _payload = {
                        "text": text,
                        "is_final": not vad_result.get("is_speaking", False),
                    }
                    if _spk_name:
                        _payload["speaker_id"] = _spk_name
                        _payload["speaker_name"] = _spk_name
                    await self.manager.send_message(self.client_id, {
                        "type": "asr_result",
                        "data": _payload
                    })

                    # per-client 并发化：使用当前 client 打断模块（TTS 播放状态隔离）
                    interrupt_module = get_asr_interrupt_module(self.client_id)
                    if interrupt_module.enabled and interrupt_module._tts_playing:
                        # R9-03: 打断判定移出收帧热路径——on_asr_result 内部走
                        # LLM 判定（可达秒级），await 会阻塞 handle_audio 收帧
                        # 循环。改由后台任务执行（同构 vad_processor 护栏：
                        # 信号量限流 + utterance 代际校验），判定命中后走既有
                        # live 打断动作（回发 interrupt 帧）。
                        self._dispatch_interrupt_check(
                            interrupt_module,
                            text,
                            not vad_result.get("is_speaking", False),
                        )

            await self.manager.send_message(self.client_id, {
                "type": "vad_frame",
                "data": {
                    "is_speaking": vad_result.get("is_speaking", False),
                    "speech_probability": vad_result.get("speech_probability", 0),
                    "speech_duration_ms": vad_result.get("speech_duration_ms", 0)
                }
            })

        except Exception as e:
            logger.error(f"Live audio processing error: {e}")
        finally:
            # 复位 contextvars，避免异常路径下 client_id 残留串扰
            reset_active_client_id(token)

    def _dispatch_interrupt_check(self, interrupt_module, text: str, is_final: bool) -> None:
        """调度打断判定后台任务（R9-03，同构 vad_processor 护栏）。

        - 提交时捕获 utterance 代际（闭包显式传参——直接引用
          self._utterance_epoch 会在任务执行时读到最新值，失去比对意义）；
        - 模块级信号量限流（超限非阻塞丢弃，防任务无限堆积）；
        - 任务引用登记强引用集，防 GC 提前回收。
        """
        epoch_at_dispatch = self._utterance_epoch
        task = asyncio.create_task(
            self._deferred_interrupt_check(interrupt_module, text, is_final, epoch_at_dispatch)
        )
        self._interrupt_tasks.add(task)
        task.add_done_callback(self._interrupt_tasks.discard)

    async def _deferred_interrupt_check(
        self, interrupt_module, text: str, is_final: bool, epoch: int
    ) -> None:
        """后台打断判定：信号量限流 + 代际校验后执行 LLM 判定。

        判定命中打断时走既有 live 打断动作（向该客户端回发 interrupt 帧，
        与原同步路径行为一致）；整个判定异常吞掉并留痕，不影响收帧主循环。
        """
        sem = _get_interrupt_sem()
        if sem.locked():  # 超限丢弃，防任务无限堆积
            return
        await sem.acquire()
        try:
            # 代际校验：排队/等待期间已开启新 utterance → 本次判定过期，
            # 丢弃，不回发打断（防旧判定结果作用新 utterance）
            if epoch != self._utterance_epoch:
                logger.debug(
                    "过期打断判定丢弃（epoch %s != %s）", epoch, self._utterance_epoch
                )
                return
            decision, should_interrupt = await interrupt_module.on_asr_result(
                text, is_final=is_final
            )
            # 二次代际校验：LLM 判定可达秒级，判定期间新 utterance 可能已
            # 开始（speech_start 推进代际）——过期判定丢弃，防旧判定结果
            # 作用新 utterance
            if epoch != self._utterance_epoch:
                logger.debug(
                    "判定期间 utterance 已更替，过期打断判定丢弃（epoch %s != %s）",
                    epoch, self._utterance_epoch,
                )
                return
            if should_interrupt:
                # 既有 live 打断动作：回发 interrupt 帧（对齐原同步路径）
                await self.manager.send_message(self.client_id, {
                    "type": "interrupt",
                    "data": {
                        "source": "asr",
                        "text": text,
                        "decision": decision
                    }
                })
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"live 打断判定后台任务失败 client={self.client_id}: {e}")
        finally:
            sem.release()

    async def _handle_init(self, websocket, message: dict):
        data = message.get("data", {})
        self.client_config.update(data)
        self._session_id = data.get("session_id", self.client_id)

        # H1 注入校正：live 路径的真实会话 id（init 消息可自定义，缺省为 client_id）
        # 注入打断模块，保证 final 判定写回上下文落在正确 session。
        _asr_interrupt = get_asr_interrupt_module(self.client_id)
        _asr_interrupt.set_session_id(self._session_id)
        _agent_interrupt = get_agent_interrupt_module(self.client_id)
        _agent_interrupt.set_session_id(self._session_id)

        logger.info(f"Live client initialized: {self.client_id}, config: {data}")

        await self.manager.send_message(self.client_id, {
            "type": "init_ack",
            "data": {"status": "ok", "session_id": self._session_id}
        })

        # 首帧统计快照：连接建立即下发一次 firewall_stats（节流放行），
        # 供前端角标 / G3 增量刷新拿到基线。
        await self._maybe_broadcast_stats()

    async def _handle_danmaku(self, websocket, message: dict):
        # E1 修复：data:null / user 非字典时安全降级为空值，防 AttributeError
        # 断连 /ws/live（此前 data 为 None 时 data.get 直接崩溃）。
        data = message.get("data", {})
        if not isinstance(data, dict):
            logger.warning(f"弹幕 data 非字典，已降级为空对象: {type(data).__name__}")
            data = {}
        user = data.get("user", {})
        if not isinstance(user, dict):
            logger.warning(f"弹幕 user 非字典，已降级为空对象: {type(user).__name__}")
            user = {}
        content = data.get("content", "")
        user_id = user.get("uid", "")
        username = user.get("username", "")

        filter_result = self.firewall.filter_message(content, user_id, username, source="live")
        if not filter_result.allowed:
            logger.debug("Danmaku filtered: %s", filter_result.reason)
            # 规则拒即实际拦截：把最新统计（blocked / 分桶）增量推给前端（节流）
            await self._maybe_broadcast_stats()
            return
        # Task 3 帧契约：服务端生成稳定 msg_id（供 danmaku_removed 撤回引用）
        # 与风险分（规则层 risk，模型复核后另有判定），随 danmaku 帧下发。
        msg_id = uuid.uuid4().hex[:16]
        risk = int(getattr(filter_result, "risk", 0) or 0)
        # T12 接入点：放行弹幕作为观测事件入库（只记事件，不注入表达；失败静默）
        self._record_live_affect("live_danmaku", content)
        # 弹幕反馈：过滤放行后喂给隐式反馈追踪器（fire-and-forget，不阻断主路径）
        await self._safe_feedback_danmaku(content, user_id)

        if self._session_id:
            # 伴生C3：上下文写入移出事件循环直调路径（run_io 包裹；
            # 当前 services.context_manager 为内存实现，此包裹统一异步
            # 调用口径，绑定切换至 sqlite 实现时无需再改调用方）
            await run_io(self.context_manager.add_danmaku_message, self._session_id, data)

        marker_data = self.marker_adapter.process_danmaku(data)
        marker_data["msg_id"] = msg_id
        marker_data["risk"] = risk
        frontend_data = self.frontend_marker.format_for_frontend(marker_data)

        # 弹幕回显改为全房间广播：观众消息投递到 live 频道，所有订阅者（观众）彼此可见弹幕
        # B3：先广播再送审——收帧热路径不等待模型返回（低延迟优先）
        await self.manager.broadcast_to_channel(
            "live", {"type": "danmaku", "data": frontend_data}
        )

        # Task 3：模型复核后台任务（信号量限流，超限丢弃；异常吞掉不影响连接）
        self._dispatch_moderation(msg_id, content, user_id, username, risk)

        # 弹幕转发互动房间：装配了互动协调器且房间开启观众席时，弹幕进入回应引擎
        await self._forward_danmaku_to_meeting(content, user_id, username)

    def _dispatch_moderation(
        self, msg_id: str, content: str, user_id: str, username: str, risk: int
    ) -> None:
        """调度弹幕模型复核后台任务（fire-and-forget，含强引用跟踪）。

        直播弹幕已广播后才复核：复核不通过 → 撤回 + 反击 + 拉黑；因此不阻塞收帧。
        任务引用登记模块级强引用集（仿 _feedback_tasks），防 GC 提前回收。
        """
        task = asyncio.create_task(
            self._deferred_moderation(msg_id, content, user_id, username, risk)
        )
        _moderation_tasks.add(task)
        task.add_done_callback(_moderation_tasks.discard)

    def _note_moderation_drop(self, reason: str) -> None:
        """上报一次审核侧丢弃（firewall_v3 不可用/无该入口时静默跳过）。"""
        try:
            from server.services.firewall_v3 import get_firewall_v3_service

            get_firewall_v3_service().note_drop(reason)
        except Exception as e:  # 计数失败不得影响收帧主路径
            logger.debug("审核丢弃计数跳过: %s", e)

    async def _deferred_moderation(
        self, msg_id: str, content: str, user_id: str, username: str, risk: int
    ) -> None:
        """弹幕模型复核主体（蜜獾处置落地）。

        判定 `malicious` 或金丝雀判定注入 → 拉黑 + 撤回（`danmaku_removed`）+
        反击（`danmaku_bite`）+ 处置留痕；`suspect` → 记风险分（达阈值由
        escalate 回调拉黑）；`allow` → 仅计数；`unknown`（当前不可判定）→
        不撤回已广播内容，但留痕 + 告警 + 计风险分（不静默放行）。
        整个复核异常吞掉并留痕，不影响连接与收帧主循环。
        """
        sem = _get_moderation_sem()
        if sem.locked():  # 超限丢弃，防任务无限堆积
            logger.debug("弹幕审核并发已满，丢弃本次模型复核 msg_id=%s", msg_id)
            # B5：丢弃必须落账（统一走 firewall_v3 的 _count_drop 分桶）
            self._note_moderation_drop("semaphore")
            return
        await sem.acquire()
        try:
            from server.services.firewall_v3 import get_firewall_v3_service

            v3 = get_firewall_v3_service()
            decisions = await v3.judge_many([(user_id, content)])
            decision = decisions[0] if decisions else None
            if decision is None:
                return
            if decision.reason == "llm_timeout":
                # 模型复核超时降级：计入 firewall 统计（此前 note_llm_timeout 无调用方）
                try:
                    self.firewall.note_llm_timeout()
                except Exception as e:
                    logger.warning(f"弹幕审核超时计数失败 msg_id={msg_id}: {e}")
            if decision.injected:
                # 模型 / 金丝雀层判注入：计入 injection_detected，并由本路径统一留痕
                # 与 blocked 分桶记账（_handle_malicious 不再重复留痕）
                try:
                    self.firewall.record_injection(
                        decision.reason,
                        source="live",
                        user_id=user_id,
                        username=username,
                        msg_id=msg_id,
                        content=content,
                        risk=int(getattr(decision, "score", 0) or 0),
                    )
                except Exception as e:
                    logger.warning(f"注入检出计数失败 msg_id={msg_id}: {e}")
            if decision.level == "malicious" or decision.injected:
                await self._handle_malicious(
                    msg_id, content, user_id, username, decision, v3,
                    record_evidence=not decision.injected,
                )
                # 处置（malicious / withdraw）后把最新统计增量推给前端（节流）
                await self._maybe_broadcast_stats()
            elif decision.level == "suspect":
                v3.record_suspect(user_id, decision.score)
            elif decision.level == "allow":
                logger.debug("弹幕模型复核放行 msg_id=%s", msg_id)
            else:
                # 当前不可判定：已广播的内容不撤回（避免误伤），但必须留痕 + 告警 + 计风险
                logger.warning(
                    "弹幕审核当前不可判定 msg_id=%s user=%s reason=%s",
                    msg_id, user_id, decision.reason,
                )
                self.firewall.record_suspect(
                    content,
                    source="live",
                    user_id=user_id,
                    username=username,
                    msg_id=msg_id,
                    risk=10,
                    reason=decision.reason or "inconclusive",
                )
                v3.record_suspect(user_id, 10)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"弹幕模型复核失败（不影响直播主流程）msg_id={msg_id}: {e}")
        finally:
            sem.release()

    async def _handle_malicious(
        self, msg_id: str, content: str, user_id: str, username: str, decision, v3,
        record_evidence: bool = True,
    ) -> None:
        """蜜獾处置：拉黑 → 撤回 → 反击 → 取证留痕（单步失败不影响其余步骤）。

        `record_evidence=False` 表示留痕与 `blocked` 分桶已由注入路径
        （`FirewallService.record_injection`）统一记账，此处跳过第 4 步避免重复。
        """
        reason = decision.reason or "malicious"
        # 1) 拉黑（时长取 v3 suspect.escalate_block_sec，缺省 1800s）
        block_sec = _DEFAULT_MODERATION_BLOCK_SEC
        try:
            configured = v3.get_config().get("suspect", {}).get("escalate_block_sec")
            if isinstance(configured, int) and not isinstance(configured, bool):
                block_sec = configured
        except Exception:  # 配置读取失败沿用默认时长
            pass
        try:
            self.firewall.add_block(user_id, reason=reason, duration_sec=block_sec)
        except Exception as e:
            logger.warning(f"恶意弹幕拉黑失败 user={user_id}: {e}")
        # 2) 撤回已下发的弹幕（前端按 msg_id 定位移除）
        await self._broadcast_removed(msg_id, reason)
        # 3) 反击：bite.enabled 且文案非空才广播（空/异常时 v3 已给静态兜底）
        try:
            bite_text = await v3.compose_bite(username, content)
        except Exception as e:
            logger.warning(f"蜜獾反击文案生成失败 msg_id={msg_id}: {e}")
            bite_text = ""
        if bite_text:
            await self._broadcast_bite(bite_text, username)
        # 4) 取证留痕（firewall 内部再落库/内存环形）
        if not record_evidence:
            return
        try:
            self.firewall.record_disposition(
                FilterResult(
                    allowed=True,
                    reason=reason,
                    filtered_content=content,
                    original_content=content,
                    risk=int(getattr(decision, "score", 0) or 0),
                    decision="block",
                    action="withdraw",
                    msg_id=msg_id,
                ),
                source="live",
                user_id=user_id,
                username=username,
                msg_id=msg_id,
                # 模型层实际拦截：blocked / blocked_by_reason / blocked_by_source 各 +1
                count_block=True,
            )
        except Exception as e:
            logger.warning(f"恶意弹幕处置留痕失败 msg_id={msg_id}: {e}")

    async def _broadcast_removed(self, msg_id: str, reason: str) -> bool:
        """广播弹幕撤回帧（`danmaku_removed`，前端按 msg_id 定位移除）。"""
        return await self._safe_channel_send({
            "type": "danmaku_removed",
            "data": {"msg_id": msg_id, "reason": reason},
        })

    async def _broadcast_bite(self, text: str, target_user: str) -> bool:
        """广播蜜獾反击帧（`danmaku_bite`，ts 为毫秒时间戳）。"""
        return await self._safe_channel_send({
            "type": "danmaku_bite",
            "data": {
                "text": text,
                "target_user": target_user,
                "ts": int(time.time() * 1000),
            },
        })

    async def _broadcast_firewall_stats(self, stats: dict) -> bool:
        """广播防火墙统计帧（`firewall_stats`，供管理面/角标增量刷新）。"""
        return await self._safe_channel_send({
            "type": "firewall_stats",
            "data": {"stats": stats},
        })

    async def _maybe_broadcast_stats(self) -> bool:
        """按 ≥1.0s 节流广播防火墙统计帧（首帧快照 / 规则拒 / 模型处置后触发）。

        节流时间戳为模块级（跨连接共享），1 秒内的多次触发只下发首帧；
        统计读取与广播的异常均吞掉（`_safe_channel_send` 已兜底），
        不得影响弹幕收帧与处置主流程。
        """
        global _last_stats_broadcast
        now = time.monotonic()
        if now - _last_stats_broadcast < _STATS_BROADCAST_MIN_INTERVAL:
            return False
        _last_stats_broadcast = now
        try:
            stats = self.firewall.get_stats()
        except Exception as e:
            logger.warning(f"防火墙统计读取失败: {e}")
            return False
        return await self._broadcast_firewall_stats(stats)

    async def _forward_danmaku_to_meeting(self, content: str, user_id: str, username: str) -> None:
        """把弹幕投递给互动协调器（process_audience_message）。

        通过模块级 get_meeting_coordinator 读取已装配协调器（延迟导入避免循环依赖）；
        房间未开启观众席 / 无活跃房间时由协调器静默返回 None，此处 try/except 兜底。
        """
        try:
            from server.api.routers.meeting import get_meeting_coordinator

            coord = get_meeting_coordinator()
            if coord is not None:
                await coord.process_audience_message(content, userid=user_id, username=username)
        except Exception as e:  # 互动房间未装配/异常时静默跳过，不影响弹幕主路径
            logger.debug("弹幕转发互动房间跳过: %s", e)

    async def _safe_feedback_danmaku(self, content: str, user_id: str) -> None:
        """将过滤放行后的弹幕喂给隐式反馈追踪器（fire-and-forget，静默降级）。

        后台任务独立调度，不阻塞 danmaku 主路径；非阻塞申请并发槽，
        已满则丢弃本次反馈，防任务无限堆积；追踪器内部异常被吞掉。
        任务引用保存进模块级集合（仿 vad_processor._track_background_task），
        防止裸 create_task 无强引用被 GC 提前回收。
        """
        if not await _acquire_danmaku_slot():
            logger.debug("live_feedback 弹幕反馈并发已满，丢弃本次反馈")
            return
        try:
            task = asyncio.create_task(
                self.feedback_tracker.on_danmaku(
                    text=content,
                    user_id=user_id,
                    session_id=self._session_id or "",
                )
            )
        except Exception as e:  # 调度失败静默降级并归还并发槽
            _release_danmaku_slot()
            logger.warning(f"live_feedback 弹幕反馈调度降级: {e}")
            return

        def _on_feedback_done(done_task: "asyncio.Task") -> None:
            _feedback_tasks.discard(done_task)
            _release_danmaku_slot()

        _feedback_tasks.add(task)
        task.add_done_callback(_on_feedback_done)

    def _record_live_affect(self, channel: str, text: str) -> None:
        """T12 接入点：直播观测事件单点入库（失败静默，不影响直播主流程）。

        只记事件、不注入表达：弹幕（E35 排除注入）与文本帧（E19-A）都只作为
        观测源参与状态推进；动机通道不可用时异常被吞掉。
        """
        body = (text or "").strip()
        if not body:
            return
        try:
            from server.services.emotion_instruction_service import record_affect_event

            record_affect_event(
                channel,
                agent_id=self.client_config.get("agent_id") or _LIVE_REPLY_AGENT_ID,
                session_id=self._session_id or self.client_id,
                text=body,
            )
        except Exception as e:  # noqa: BLE001 - 动机通道绝不阻断直播
            logger.debug("动机 v2 直播事件入库降级: %s", e)

    def record_ai_response(self, text: str, prompt: str = "", ts: Optional[float] = None) -> None:
        """记录一轮 AI 回复，供后续弹幕窗口判定隐性反馈（增量接入点）。"""
        import time as _time

        self.feedback_tracker.record_ai_response(text, ts=ts if ts is not None else _time.time(), prompt=prompt)

    async def _handle_gift(self, websocket, message: dict):
        data = message.get("data", {})
        # 每礼物事件触发；实录弹幕流下高频，降级 DEBUG 并惰性格式化避免热路径 eager f-string
        logger.debug("Gift received: %s", data)

        if self._session_id:
            # 伴生C3：上下文写入 run_io 包裹（口径同上）
            await run_io(self.context_manager.add_message, self._session_id, {
                "role": "gift",
                "content": json.dumps(data, ensure_ascii=False)
            })

        await self.manager.send_message(self.client_id, {
            "type": "gift_ack",
            "data": {"status": "ok"}
        })

        # W5: 礼物事件回显广播给 live 频道全部连接（对齐 danmaku :212 广播口径）。
        # 平台适配层（danmaku_connector）无 gift 事件源，此处以 C→S 入站事件为源
        # 回显广播；单用户场景下发送方自身的前端 onGift 亦被触发，界面可工作。
        await self._safe_channel_send({"type": "gift", "data": data})

    async def _handle_enter(self, websocket, message: dict):
        data = message.get("data", {})
        # 每进入事件触发；实录弹幕流下高频，降级 DEBUG 并惰性格式化避免热路径 eager f-string
        logger.debug("User entered: %s", data)

        await self.manager.send_message(self.client_id, {
            "type": "enter_ack",
            "data": {"status": "ok"}
        })

        # W5: 进入事件回显广播给 live 频道全部连接（对齐 danmaku :212 广播口径；
        # 平台适配层无 enter 事件源，以 C→S 入站事件为源回显广播）
        await self._safe_channel_send({"type": "enter", "data": data})

    async def _handle_config(self, websocket, message: dict):
        data = message.get("data", {})
        logger.info(f"Config update: {data}")

        if "firewall" in data:
            self.firewall.set_config(data["firewall"])

        if "interrupt" in data:
            interrupt_module = get_asr_interrupt_module(self.client_id)
            interrupt_module.set_config(data)

        if "agent_interrupt" in data:
            agent_interrupt = get_agent_interrupt_module(self.client_id)
            agent_interrupt.set_config(data)

        await self.manager.send_message(self.client_id, {
            "type": "config_ack",
            "data": {"status": "ok"}
        })

    async def _handle_text(self, websocket, message: dict):
        data = message.get("data", {})
        text = data.get("text", "")
        # T12 接入点：直播文本帧（E19-A 入口）作为观测事件入库（失败静默）
        self._record_live_affect("live_text", text)
        # 内存历史管理器直接取快照；不向 SQLite 版本的历史读取接口传递此实例。
        history = [dict(item) for item in self.context_manager.get_context(self._session_id)] if self._session_id else []

        if self._session_id:
            # 伴生C3：上下文写入 run_io 包裹（口径同上）
            await run_io(self.context_manager.add_message, self._session_id, {
                "role": "user",
                "content": text
            })

        await self.manager.send_message(self.client_id, {
            "type": "text_ack",
            "data": {"status": "ok"}
        })

        # W5: 补出直播回复链路（C→S text → LLM → stream/response 下发）。
        # fire-and-forget 不阻塞连接消息循环；text_ack 已先行返回，生成失败仅日志。
        self._schedule_reply(text, history=history)

    async def _handle_interrupt(self, websocket, message: dict):
        data = message.get("data", {})
        source = data.get("source", "user")
        logger.info(f"Interrupt request from {source}")

        interrupt_module = get_asr_interrupt_module(self.client_id)
        interrupt_module.reset_interrupt()

        await self.manager.send_message(self.client_id, {
            "type": "interrupt_ack",
            "data": {"status": "ok"}
        })

    async def _handle_stop_tts(self, websocket, message: dict):
        logger.info(f"Stop TTS request from {self.client_id}")

        from server.handlers.audio import set_tts_playing
        await set_tts_playing(self.client_id, False)

        await self.manager.send_message(self.client_id, {
            "type": "stop_tts_ack",
            "data": {"status": "ok"}
        })

    # ------------------------------------------------------------------ #
    # W5: live 回复链路（stream/response）与字幕播报同步（tts_sync/tick/end）
    # ------------------------------------------------------------------ #
    async def _safe_channel_send(self, message: dict) -> bool:
        """向 live 频道广播消息；失败仅日志不阻断直播主流程，返回是否成功。"""
        try:
            await self.manager.broadcast_to_channel("live", message)
            return True
        except Exception as e:
            logger.warning(f"live 频道广播失败（type={message.get('type')}）: {e}")
            return False

    def _schedule_reply(self, text: str, history=None) -> None:
        """调度一轮 AI 回复生成（fire-and-forget，含强引用跟踪与在途守卫）。

        在途守卫：上一轮回复未完成时丢弃本轮生成（对齐弹幕反馈的丢弃式限流），
        避免直播弹幕流下 LLM 生成任务无限堆积。
        """
        if not (text and text.strip()):
            return
        if self._reply_task is not None and not self._reply_task.done():
            logger.debug("live 回复生成进行中，丢弃本轮 text 生成请求")
            return
        pipeline = self._reply_pipeline(text) if history is None else self._reply_pipeline(text, history=history)
        self._reply_task = asyncio.create_task(pipeline)
        _reply_tasks.add(self._reply_task)
        self._reply_task.add_done_callback(_reply_tasks.discard)

    async def _reply_pipeline(self, text: str, history=None) -> None:
        """W5: live 会话 AI 回复链路——LLM 流式生成 → stream 逐块/response 终稿
        下发 → 上下文回写 → 隐式反馈记录 → 字幕播报同步。

        装配对齐 server/handlers/chat.py 主聊天链路同型（agent 配置 →
        build_messages → stream_chat），经 record_ai_response 打通既有
        「增量接入点」（此前无调用方）；整个管线异常均吞掉，不阻断直播主流程。
        """
        full = ""
        try:
            from server.chat_helpers import get_agent_config_async, get_llm_client_for_agent
            from server.prompt_builder import build_messages

            agent_config = await get_agent_config_async(_LIVE_REPLY_AGENT_ID)
            if not agent_config:
                logger.warning("live 回复生成跳过：默认 agent 不可用（%s）", _LIVE_REPLY_AGENT_ID)
                return
            llm = get_llm_client_for_agent(agent_config)
            session_id = self._session_id or self.client_id
            if history is None:
                history = [dict(item) for item in self.context_manager.get_context(session_id)]
            messages = build_messages(agent_config, self.context_manager, session_id, text, history=history)
            try:
                max_tokens = int(agent_config.get("max_tokens", _LIVE_REPLY_MAX_TOKENS_CAP))
            except (TypeError, ValueError):
                max_tokens = _LIVE_REPLY_MAX_TOKENS_CAP
            max_tokens = max(1, min(max_tokens, _LIVE_REPLY_MAX_TOKENS_CAP))

            async for chunk in llm.stream_chat(
                messages=messages,
                temperature=agent_config.get("temperature", 0.7),
                max_tokens=max_tokens,
            ):
                content = ""
                if isinstance(chunk, dict):
                    if chunk.get("type") == "error":
                        await self._safe_channel_send({"type": "error", "error": "模型请求失败，请稍后重试"})
                        return
                    if chunk.get("type") == "content":
                        content = chunk.get("content", "")
                elif isinstance(chunk, str):
                    content = chunk
                if not content:
                    continue
                full += content
                await self._safe_channel_send({"type": "stream", "data": {"content": content}})

            if full.strip():
                await self._safe_channel_send({"type": "response", "data": {"content": full}})
                if self._session_id:
                    # 伴生C3：回复回写 run_io 包裹（口径同上）
                    await run_io(self.context_manager.add_message, self._session_id, {
                        "role": "assistant", "content": full
                    })
                try:
                    self.record_ai_response(full, prompt=text)
                except Exception as e:
                    logger.warning(f"live_feedback 回复记录降级: {e}")
                # R9-05: 字幕播报改后台独立任务——不再 await 阻塞回复管线，
                # _reply_task 在途守卫因此仅覆盖生成阶段，长播报不再丢弃新回复
                self._schedule_announce(full)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"live 回复生成失败（text_ack 已回，不影响直播主流程）: {e}")

    async def _announce_reply_subtitles(self, text: str) -> None:
        """W5: 回复字幕播报同步——按句串行广播 tts_sync / tts_tick / tts_end。

        live 路径无真实 TTS 播放与音频下行通道，本方法仅广播字幕同步信号
        （设计参照 git fa2be0f 版被删除的 LiveTTSSyncBroadcaster，字段契约
        playback_id/server_ts/text/duration/position 与前端 useLiveWebSocket
        一致）；时长按常速近似估算（_LIVE_TTS_MS_PER_CHAR）。广播通道失效
        （房间空/已断连）时停止播报推进。
        """
        for sentence in _split_reply_sentences(text):
            duration_ms = max(
                _LIVE_TTS_MIN_DURATION_MS, len(sentence) * _LIVE_TTS_MS_PER_CHAR
            )
            playback_id = uuid.uuid4().hex[:12]
            if not await self._safe_channel_send({"type": "tts_sync", "data": {
                "playback_id": playback_id,
                "server_ts": int(time.time() * 1000),
                "text": sentence,
                "duration": duration_ms,
            }}):
                return
            start = time.monotonic()
            while True:
                await asyncio.sleep(_LIVE_TTS_TICK_INTERVAL)
                elapsed_ms = int((time.monotonic() - start) * 1000)
                if elapsed_ms >= duration_ms:
                    break
                await self._safe_channel_send({"type": "tts_tick", "data": {
                    "playback_id": playback_id,
                    "server_ts": int(time.time() * 1000),
                    "position": min(elapsed_ms, duration_ms),
                }})
            await self._safe_channel_send({"type": "tts_end", "data": {
                "playback_id": playback_id,
                "server_ts": int(time.time() * 1000),
            }})

    # ------------------------------------------------------------------ #
    # R9-02/R9-05: 字幕播报后台化与 live TTS 播放状态置位
    # ------------------------------------------------------------------ #
    def _schedule_announce(self, text: str) -> None:
        """调度字幕播报后台任务（R9-05，fire-and-forget，含强引用跟踪）。

        播报脱离 _reply_pipeline 串行 await 后，回复生成任务不再被长播报
        占住，_reply_task 在途守卫仅覆盖生成阶段，长播报期间新回复照常受理。
        """
        task = asyncio.create_task(self._announce_pipeline(text))
        self._announce_task = task
        _announce_tasks.add(task)
        task.add_done_callback(_announce_tasks.discard)

    async def _announce_pipeline(self, text: str) -> None:
        """播报任务主体：per-client 播报锁串行化 + live TTS 播放状态置位/复位。

        - 播报锁（R9-05 并发安全）：新一轮回复的播报任务与旧播报任务并发
          时在锁上串行排队（旧任务保留不打断），确保不会双任务同时推同一
          字幕队列；
        - TTS 状态置位（R9-02）：live 路径的"TTS 播放"即字幕播报——播报
          开始时 set_tts_playing(client_id, True)，结束/异常/取消时 finally
          置 False，使 handle_audio 的打断判定门控真正生效（此前 live 侧
          从未置位，`_tts_playing` 恒为 False，打断判定成死路径）。
          置位/复位均在锁内，避免排队任务的 finally 提前清掉后任任务的
          播放状态。
        """
        async with self._announce_lock:
            await self._set_tts_playing(True)
            try:
                await self._announce_reply_subtitles(text)
            finally:
                await self._set_tts_playing(False)

    async def _set_tts_playing(self, playing: bool) -> None:
        """live 侧 TTS 播放状态置位（per-client，复用 audio.set_tts_playing）。

        audio.set_tts_playing 内部按 client_id 定位该客户端独立的打断模块
        并同步 _tts_playing_clients 集合；失败静默降级（状态仅影响打断
        判定门控，不应拖垮播报主流程）。
        """
        try:
            from server.handlers.audio import set_tts_playing
            await set_tts_playing(self.client_id, playing)
        except Exception as e:
            logger.debug(f"live TTS 播放状态置位失败 client={self.client_id}: {e}")
