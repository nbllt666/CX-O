"""
音频处理器 (ASR/TTS)
"""
from __future__ import annotations

import base64
import json
import logging
import asyncio
import time
from typing import TYPE_CHECKING, Optional

from server.protocol.message import create_response, create_error, create_stream
from server.protocol.actions import ASRActions, TTSActions, EmotionActions, EffectActions, VoiceActions
from server.services.emotion_parser import get_supported_emotions, extract_emotions_with_text
from server.services.effect_parser import EffectParser
from server.services.voice_context import reset_active_client_id, set_active_client_id
# 语音链路延迟采集（spec Task 4）：record 内部吞异常，埋点零阻断主链路
from server.core.metrics.voice_latency import get_voice_latency_tracker
# 模块级导入实时语音访问器：vad_processor 无对 audio 的反向依赖（无循环导入），
# 消除双流式/流式 ASR handler 每帧重复执行函数级 import（16.7 帧/s 热路径）。
# per-client 并发化：ensure_stream_processor_configured 按 client_id 取独立实例。
from server.services.vad_processor import get_audio_stream_processor, ensure_stream_processor_configured

if TYPE_CHECKING:
    from server.core.websocket.manager import WebSocketManager
    from server.services.asr_service import ASRService
    from server.services.tts_service import TTSService

logger = logging.getLogger(__name__)

_tts_playing_clients: set = set()
_tts_playing_lock = asyncio.Lock()

# 【停顿续接确认窗口】Feature B 的 is_final 由 VAD speech_end 驱动，长句内部停顿
# 也会产生中段 final。若立即 ensure_reply，会把"还没说完的停顿"当"说完"触发回复
# （停顿即说完误判，长句被腰斩回复）。路由侧延迟该窗口：用户停顿后继续说时，新
# partial 已启动主管线（基于完整文本），ensure_reply 因 _has_triggered_this_utterance
# 守卫 no-op；确认说完后才兜底启动。仅影响 Feature B 兜底路径（主管线未启动时），
# 不引入 partial 驱动主管线的额外延迟。
REPLY_CONFIRM_S = 0.5


async def route_agent_interrupt_result(session, res: dict) -> None:
    """按打断/回复独立标签路由 AI 插话判定结果（标签解耦核心路由）。

    - should_interrupt=True（真打断）：→ interrupt_and_reply（停 TTS/让位，带内容则直接播报）
    - should_reply=True 且未打断（Feature B 回复）：→ 停顿续接确认后 ensure_reply
      （主管线产出回复，不打断；窗口内用户继续说则 no-op，防"停顿即说完"误判）
    - 二者皆真（LLM INTERRUPT 带内容）：先打断再播 reply_content
    """
    if res.get("should_interrupt"):
        # LLM 选择 INTERRUPT：本轮不再走 VAD 兜底，并开启 300ms 人类不可打断窗口
        _note_agent_decision(session, "INTERRUPT")
        _arm_bargein_block(session, 300)
        await session.interrupt_and_reply(res.get("reply_content", ""))
    elif res.get("should_reply"):
        _note_agent_decision(session, "REPLY")
        # 【并行 VAD 停判拦截】见 spec add-parallel-vad-endpoint-veto Task 3：
        # should_reply 仍判为"用户已说完"但并行 VAD 证据显示用户仍在说话（长句
        # 内部停顿）→ 否决停判，跳过 ensure_reply，避免回复腰斩。veto 单次生效，
        # 不写持久状态；should_interrupt 分支不受影响。
        if session.user_speech_active():
            session._stop_veto_count += 1
            # 每 utterance 首次 veto 记一行（含最近静默时长）；后续仅累计计数，避免刷屏。
            if not getattr(session, "_stop_veto_logged", False):
                session._stop_veto_logged = True
                evidence = getattr(session, "_last_vad_evidence", None) or {}
                logger.info(
                    "[PARALLEL-VAD] veto llm stop: client=%s silence_ms=%.0f is_speaking=%s veto_count=%d",
                    getattr(session, "client_id", "-"),
                    float(evidence.get("parallel_silence_ms", float("inf"))),
                    bool(evidence.get("is_speaking")),
                    session._stop_veto_count,
                )
            return
        # 【停顿续接确认】见 REPLY_CONFIRM_S 注释：延迟窗口让"停顿后继续说"的
        # partial 先启动主管线，ensure_reply 随后因已触发守卫 no-op。
        try:
            await asyncio.sleep(REPLY_CONFIRM_S)
            await session.ensure_reply()
        except asyncio.CancelledError:
            # 任务已取消（连接断开/会话终止），无需继续 ensure_reply 兜底回复
            return
    else:
        # CONTINUE（继续等待）/ SILENT（说完不回复）——均不触发回复
        _note_agent_decision(session, res.get("decision", "CONTINUE"))


def _note_agent_decision(session, decision: str, text: str = "") -> None:
    """记录四态判定；兼容测试/旧对象（无该方法时直接写属性）。"""
    fn = getattr(session, "note_agent_decision", None)
    if callable(fn):
        fn(decision, text)
        return
    normalized = (decision or "").strip().upper()
    if normalized == "IGNORE":
        normalized = "SILENT"
    session._last_agent_decision = normalized
    session._last_agent_decision_text = text or ""
    if normalized == "SILENT":
        session._silent_utterance = True
        session._no_fallback_this_utterance = True
    elif normalized == "INTERRUPT":
        session._no_fallback_this_utterance = True
        session._silent_utterance = False
    elif normalized == "REPLY":
        session._silent_utterance = False


def _arm_bargein_block(session, ms: float = 300.0) -> None:
    """开启人类不可打断窗口；兼容无该方法的测试/旧对象。"""
    fn = getattr(session, "arm_bargein_block", None)
    if callable(fn):
        fn(ms)
        return
    session._bargein_block_until = max(
        getattr(session, "_bargein_block_until", 0.0),
        time.monotonic() + max(0.0, ms) / 1000.0,
    )


def _is_continuation(prev: str, cur: str) -> bool:
    """判断 cur 是否为 prev 的延续（同句复现 / 累积扩展）。

    SenseVoice 流式对同一语音段会连续复现相同文本或递增扩展
    （如 '你好' → '你好。'，'今天' → '今天天'），而音频起始边缘的幻觉
    （如 'Yeah。'）只闪现一次即被后续真实文本替换、与前后无延续关系。
    据此用"文本延续性"而非字符类型/长度区分真实输入与边缘幻觉：
    真实输入（含 '好'、'how are you' 等短句/英文/单字）会被下一帧复现或
    延续而确认；孤立无延续的片段判为幻觉丢弃，不误杀任何真实内容。
    """
    prev, cur = prev.strip(), cur.strip()
    if not prev or not cur:
        return False
    return cur.startswith(prev) or prev.startswith(cur)

# 双流式会话存储：client_id -> DualStreamSession
# 每个客户端独立维护流水线状态，避免跨客户端干扰
_dual_stream_sessions: dict[str, "DualStreamSession"] = {}

# 模块级最近注册说话人记录：client_id -> 最近一次识别到的注册说话人名。
# 供会议等外部模块查询（Task 7.2）。未识别/未注册的伪名（spk_N）绝不记录。
_latest_speaker_by_client: dict[str, str] = {}


def _registered_speaker_from(asr_result: Optional[dict]) -> str:
    """从 asr_result dict 提取注册说话人名（未注册/缺字段返回空串）。

    仅 speaker_registered 命中时返回 speaker_name（受控 fallback 到 speaker_id），
    未注册的伪名（spk_N，registered=False）绝不外发。
    """
    if not asr_result:
        return ""
    if not asr_result.get("speaker_registered"):
        return ""
    return (asr_result.get("speaker_name") or asr_result.get("speaker_id") or "").strip()


def _speaker_label_from(asr_result: Optional[dict]) -> str:
    """根据 asr_result 返回前端气泡说话人标签。

    - speaker_status=="pending" → "识别中"（临时态，不归属名字）
    - 注册命中 → 注册名（与 _registered_speaker_from 一致）
    - 其它 → ""
    """
    if not asr_result:
        return ""
    status = asr_result.get("speaker_status", "ready")
    if status == "pending":
        return "识别中"
    registered = asr_result.get("speaker_registered")
    if registered:
        return (asr_result.get("speaker_name") or asr_result.get("speaker_id") or "").strip()
    return ""


def latest_registered_speaker_by_client(client_id: str) -> str:
    """返回指定客户端最近一次识别到的注册说话人名（未命中返回空串）。"""
    return _latest_speaker_by_client.get(client_id, "")


async def set_tts_playing(client_id: str, playing: bool):
    """更新指定客户端的 TTS 播放状态，并同步到该客户端的 ASR 打断模块。

    per-client 并发化：A 播 TTS 只将该 client_id 对应的 ASR 打断模块置位，
    不影响其它会话的打断判定（A 播 TTS 不触发 B 的打断）。
    _tts_playing_clients 集合保留，供 DualStreamSession 的全双工打断检查使用。
    """
    from server.services.asr_interrupt import get_asr_interrupt_module
    interrupt_module = get_asr_interrupt_module(client_id)

    async with _tts_playing_lock:
        if playing:
            _tts_playing_clients.add(client_id)
        else:
            _tts_playing_clients.discard(client_id)

    interrupt_module.set_tts_playing(playing)


async def cleanup_dual_stream_session(client_id: str) -> None:
    """WS 断开时清理双流式会话，取消正在运行的 LLM+TTS 流水线

    根治孤儿会话泄漏：客户端断开后若不清理，pipeline 会持续占用
    LLM/TTS 资源并向空连接推流，多轮累积导致 TTS 服务被并发打爆。
    """
    session = _dual_stream_sessions.pop(client_id, None)
    # 一并清理模块级最近说话人记录，避免陈旧说话人跨连接泄漏到会议等下游
    _latest_speaker_by_client.pop(client_id, None)
    if session:
        try:
            await session.finish()
            logger.info(f"WS 断开，已清理双流式会话: client_id={client_id}")
        except Exception as e:
            logger.warning(f"清理双流式会话失败 {client_id}: {e}")


class DualStreamSession:
    """双流式语音会话状态管理器（per-client）

    核心设计：ASR Partial Result 是主驱动器，VAD 仅作兜底。
    - Partial Result 立即触发 LLM Speculative Prefill，省去等待 VAD on_end 的 ~500ms 静默判定
    - VAD on_end 仅修正 Final 文本用于上下文记录，不重启已由 Partial 启动的 LLM 流程
    - 用户开口（VAD speech_start）时立即打断 TTS 播放，实现毫秒级全双工打断

    上下文整合策略（避免上下文爆炸）：
    - 未触发 LLM 回复的 utterance 合并到 _pending_user_text
    - 触发回复的 utterance 记为完整轮次（user+assistant 对）
    - 上下文记录数 = 实际对话轮次数，不因 Partial 数量增加而膨胀
    """

    def __init__(
        self,
        client_id: str,
        agent_id: str,
        request_id: str,
        manager: "WebSocketManager",
        tts_service: "TTSService",
        ref_audio_path: Optional[str] = None,
        ref_text: Optional[str] = None,
        # Qwen3 统一编排：参考音频资产 ID（ref_ 前缀）与多参考音频列表
        ref_asset_id: Optional[str] = None,
        refs: Optional[list] = None,
    ):
        self.client_id = client_id
        self.agent_id = agent_id
        self.request_id = request_id
        self.manager = manager
        self.tts_service = tts_service
        self._ref_audio_path = ref_audio_path
        self._ref_text = ref_text
        # Qwen3 统一编排状态
        self._ref_asset_id = ref_asset_id
        self._refs = refs

        # 上下文管理 session_id（与 chat.py 保持一致）
        self.session_id = f"agent-{agent_id}"

        # ---- 上下文整合状态 ----
        # 累积未触发 LLM 回复的 utterance 文本，供下一轮合并为单条 user 上下文
        self._pending_user_text: str = ""
        # 当前触发 LLM 的用户文本（Partial 驱动）
        self._current_user_text: str = ""
        # 当前 LLM 回复累积文本
        self._current_assistant_text: str = ""
        # VAD on_end 修正后的 Final 文本（比 Partial 更准确）
        self._final_user_text: str = ""

        # ---- 流水线状态 ----
        self._pipeline_task: Optional[asyncio.Task] = None
        self._tts_chunk_index: int = 0
        # 语音延迟埋点（spec Task 4）：主管线 TTS 首块待打点标志。
        # 仅 _run_pipeline 置 True，_play_reply（AI 插话回复）显式置 False——
        # 插话回复不属于用户语音轮次，不计入 tts_first_chunk 延迟。
        self._tts_first_chunk_pending: bool = False
        # 当前 utterance 是否已触发 LLM（避免同一 utterance 内重复触发）
        self._has_triggered_this_utterance: bool = False
        # 当前 utterance 是否已由 LLM 插话打断（interrupt_and_reply 置位，
        # 供 speech_end_fallback 抑制 VAD speech_end 兜底触发、避免双路 TTS 并发）
        self._agent_interrupt_triggered: bool = False
        # 流水线是否正常完成（区分完成 vs 被打断）
        self._pipeline_completed: bool = False
        self._is_active: bool = True

        # 触发阈值：Partial 文本达到此字数才触发 LLM Speculative Prefill
        # 设为 2：用户说出 2 个字即触发，省去等待 VAD on_end 的 ~500ms 静默判定
        self._trigger_char_threshold: int = 2

        # ---- 首帧延续性确认状态（边缘幻觉防护）----
        # _pending_partial: 未确认的候选 partial（延迟一拍等下一帧确认）
        self._pending_partial: str = ""
        # _partial_confirmed: 当前 utterance 是否已确认首帧真实；确认后直通，
        # 后续 partial 不再做延续性校验，避免对稳定流引入额外延迟。
        self._partial_confirmed: bool = False

        # ---- 首 partial 逐阶段被动埋点（2026-09-19，定位 EvalKit turn0 间歇性异常）----
        # 客户端可见的 voice.partial 是"确认后"的 partial：候选会被扣留一拍（边缘幻觉
        # 防护），未被延续则继续扣留。故客户端测得的 asr_first_partial 可能远晚于容器
        # 首个 partial。此处被动累计，每 utterance 仅在首个可见 partial 时输出一行 INFO，
        # 用于区分"容器侧首 partial 晚"与"确认机制扣留churn"，常态开销仅两个计数自增。
        self._diag_utt_t0: Optional[float] = None       # utterance 起点（VAD speech_start）
        self._diag_first_candidate_ts: Optional[float] = None  # 首个非空 partial 到达时刻
        self._diag_partial_seen: int = 0                # 本 utterance 收到的候选 partial 数
        self._diag_partial_withheld: int = 0            # 其中被确认机制扣留的次数
        self._diag_first_visible_logged: bool = False   # 本 utterance 是否已输出该行

        # ---- VAD 打断保护状态 ----
        # 用户语音结束时间（VAD speech_end 记录）。语音结束后短窗口内的 speech_start
        # 多为 VAD 处理用户语音尾部残留帧的滞后误判（voice_e2e 实测：TTS 刚启动即被
        # 假 speech_start 打断，回复输出为 0B）。该窗口内不打断，覆盖残留处理滞后；
        # 窗口外（用户真正再次开口）仍正常打断。
        self._last_speech_end_time: float = 0.0
        # speech_end 后忽略 speech_start 打断的保护窗口（毫秒）
        self._speech_end_guard_ms: float = 1000.0

        # ---- 并行 VAD 停判证据（spec add-parallel-vad-endpoint-veto Task 3）----
        # 每帧 VAD 结果快照（主 VAD is_speaking / 并行 is_speech / 并行静默时长），
        # 供 LLM 停判（should_reply）拦截使用：用户仍在说话时否决 ensure_reply，
        # 防止长句内部停顿被当作"说完"而腰斩回复。
        self._last_vad_evidence: Optional[dict] = None
        # 证据写入时刻（time.monotonic，与 _last_speech_end_time 同源时钟）
        self._last_vad_ts: float = 0.0
        # 停判否决累计次数（只读属性 stop_veto_count 暴露，便于观测/测试）
        self._stop_veto_count: int = 0
        # 本 utterance 是否已记录过停判否决日志（每 utterance 限流一行；speech_start 复位）
        self._stop_veto_logged: bool = False
        # ---- 四态判定 / SILENT 上下文保留 / AI 打断保护窗（2026-11-07）----
        # 最近一次 LLM 判定（CONTINUE/INTERRUPT/REPLY/SILENT）与其依据文本
        self._last_agent_decision: str = ""
        self._last_agent_decision_text: str = ""
        # 本轮 SILENT：不回复、不兜底、保留 ASR 上下文并写入历史
        self._silent_utterance: bool = False
        # 本轮 LLM 选择 INTERRUPT：不再走 VAD speech_end 兜底（防双路 TTS）
        self._no_fallback_this_utterance: bool = False
        # 人类不可打断窗口（AI 打断 / TTS 首块后 300ms，给人反应停止说话的时间）
        self._bargein_block_until: float = 0.0
        # 本轮 TTS 是否已置过打断保护窗（首块音频只置一次）
        self._tts_bargein_block_armed: bool = False

        # 后台任务引用集合：防止 _finalize_turn / _maybe_agent_interrupt 等长任务
        # 被 GC 提前回收（asyncio 不持有裸 create_task 的引用）。
        self._background_tasks: set = set()

        # B3: "AI 打断人"判定在途标记——同一会话同一时刻最多 1 个打断判定任务，
        # 在途期间新帧触发的判定直接丢弃（非阻塞、不排队）。
        self._interrupt_judging: bool = False

        # B7: 在途 finalize 任务及其对应的 pipeline 任务——
        # 同一轮上下文只调度一次 _finalize_turn，防重复记录上下文。
        self._finalizing: Optional[asyncio.Task] = None
        self._finalizing_pipeline: Optional[asyncio.Task] = None

        # 最近一次注册说话人名（Task 7.1）。由接收 asr_result 的入口更新；
        # 仅 registered 命中时非空，未注册伪名（spk_N）永不记录。
        self._last_speaker_name: str = ""

        # 最近一次说话人标签（Task 说话人标签外发）：pending 态为"识别中"，
        # 注册命中为注册名，缺字段为空串。由 _store_speaker 同步更新，
        # 供 _send_partial 的 speaker_label 参数取用。
        self._last_speaker_label: str = ""

    def _store_speaker(self, asr_result: Optional[dict]) -> None:
        """接收 asr_result 的入口统一调用：把注册说话人名存入 session 最近状态。

        未注册/缺字段时不改（保留最近一次注册说话人，与"最近一次注册说话人"
        语义一致）。供 _send_partial / _record_context 取用。
        """
        name = _registered_speaker_from(asr_result)
        if name:
            self._last_speaker_name = name
        # 说话人标签永远按当前 asr_result 刷新（含 pending 态"识别中"/空串）
        self._last_speaker_label = _speaker_label_from(asr_result)

    def _record_asr_affect(self, text: str, asr_result: Optional[dict]) -> None:
        """T12 接入点：ASR 终稿与**已授权**声学事件各入库一次（单点，失败静默）。

        不新增常驻采集：只消费 ASR 已产出的 final 结果；声学通道仅在声纹命中
        （``speaker_registered`` 为真＝该声学特征已获用户授权）时记录。
        动机通道不可用时异常被吞掉，ASR/LLM/TTS 主路径不受影响。
        """
        try:
            from server.services.emotion_instruction_service import record_affect_event

            asr_result = asr_result if isinstance(asr_result, dict) else {}
            common = {
                "agent_id": self.agent_id,
                "session_id": self.session_id,
                "text": text,
                "turn_id": self.request_id,
                "lang": asr_result.get("lang"),
                "confidence": asr_result.get("confidence"),
                "duration_ms": asr_result.get("duration_ms"),
            }
            record_affect_event("asr_final", is_final=True, **common)
            if asr_result.get("speaker_registered"):
                # 授权声学事件：只有注册说话人（显式授权声纹）才产生
                record_affect_event("asr_acoustic", is_final=False, authorized=True, **common)
        except Exception as e:  # noqa: BLE001 - 动机通道绝不阻断语音主路径
            logger.debug("动机 v2 ASR 事件入库降级: %s", e)

    @staticmethod
    async def _inject_tts_affect_instruction(stream, instruction: dict):
        """T12 接入点：把动机情绪指令前置注入 TTS token 流（仅 enabled 且开关打开时调用）。

        注入的是既有 ``<tts_instruction>`` 协议块，由 TTS 侧解析并剥离，因此
        文本内容与上下文记录不受影响；``shadow``/关闭/失败时调用方根本不走本函数。
        """
        payload = {
            "text": instruction.get("text"),
            "intensity": instruction.get("intensity"),
            "confidence": instruction.get("confidence"),
        }
        yield f"<tts_instruction>{json.dumps(payload, ensure_ascii=False)}</tts_instruction>"
        async for chunk in stream:
            yield chunk

    def _tts_affect_stream(self, stream):
        """T12 接入点：按 TTS 独立开关决定是否给 token 流加情绪指令前缀。

        通道关闭/无 episode/shadow/失败一律原样返回 ``stream``（不复制、不改内容），
        保证 shadow 与基线的 TTS payload 逐字节一致（TR-12.2）。
        """
        try:
            from server.services.emotion_instruction_service import resolve_affect_tts

            result = resolve_affect_tts(None, agent_id=self.agent_id, session_id=self.session_id)
            if result.applied and isinstance(result.instruction, dict) and result.instruction.get("text"):
                return self._inject_tts_affect_instruction(stream, result.instruction)
        except Exception as e:  # noqa: BLE001 - TTS 通道失败不影响文本与 STEER
            logger.debug("动机 v2 TTS 通道降级（沿用基线）: %s", e)
        return stream

    def _track_background_task(self, task: asyncio.Task) -> asyncio.Task:
        """追踪后台任务，防止被 GC 回收；任务完成后自动从集合中移除。"""
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def _schedule_finalize_turn(self, pipeline_task: asyncio.Task) -> None:
        """调度 _finalize_turn 后台任务（B7 防重复调度护栏）。

        同一轮对话内 VAD speech_end / final 可能触发多次，若每次都新建
        _finalize_turn，会并发等待同一 pipeline 并重复写同一轮上下文。护栏规则：
        - 已有在途 finalize 且其对应**同一** pipeline → 跳过（单轮上下文只写一次）；
        - 已有在途 finalize 但对应**旧** pipeline（本轮已换新 pipeline）→ 不跳过，
          否则新轮次上下文将无人记录（旧 finalize 醒来后因 pipeline 不匹配会跳过记录）。
        """
        fin = self._finalizing
        if fin is not None and not fin.done() and self._finalizing_pipeline is pipeline_task:
            return
        self._finalizing_pipeline = pipeline_task
        self._finalizing = self._track_background_task(
            asyncio.create_task(self._finalize_turn(pipeline_task))
        )

    async def on_vad_speech_start(self) -> None:
        """VAD 检测到用户开始说话 —— 全双工打断触发点

        用户开口即立即停止 TTS 播放，无需等待 ASR 识别出完整文本，
        省去 ASR 识别延迟（~200ms），实现毫秒级全双工打断。
        """
        # 仅当本客户端 TTS 确实在播放（Agent 正在说话）时才打断流水线。
        # LLM 预填充/尚未出声阶段（_tts_playing_clients 未标记）触发打断会误伤
        # 刚启动的回复——VAD 对语音尾部/静音边缘的假 speech_start 实测会取消
        # 尚未输出的回复，导致双流无 TTS 输出（2026-08-19 复现）。
        bargein_blocked = self.is_bargein_blocked()
        if self.client_id in _tts_playing_clients:
            # 打断保护窗口：VAD 处理用户语音尾部残留帧存在滞后，用户语音结束
            # （speech_end）后短窗口内的 speech_start 多为残留误判，跳过打断，
            # 避免 TTS 刚启动即被取消（voice_e2e 实测回复 0B）。
            in_guard_window = (
                self._last_speech_end_time
                and (time.monotonic() - self._last_speech_end_time) * 1000 < self._speech_end_guard_ms
            )
            if bargein_blocked:
                # AI 打断后 / TTS 首次出声后 300ms：人类可能还在收尾说话，
                # 此窗口内不反打断 AI（"继续说完比撤回好"），但仍继续复位本轮状态。
                logger.info(
                    "[BARGEIN] 300ms 保护窗内忽略 speech_start（client=%s remain=%.0fms）",
                    self.client_id,
                    max(0.0, (self._bargein_block_until - time.monotonic()) * 1000),
                )
            elif not in_guard_window and self._pipeline_task and not self._pipeline_task.done():
                await self._interrupt_pipeline()
        # 重置当前 utterance 的触发标志，允许新 utterance 触发 LLM
        self._has_triggered_this_utterance = False
        # 重置 LLM 插话打断标记（新 utterance 开始，speech_end_fallback 互斥失效）
        self._agent_interrupt_triggered = False
        # 新 utterance 复位四态判定 / SILENT / 不兜底 / 保护窗状态
        self._last_agent_decision = ""
        self._last_agent_decision_text = ""
        self._silent_utterance = False
        self._no_fallback_this_utterance = False
        self._tts_bargein_block_armed = False
        # 新 utterance 允许再记一行停判否决日志（限流窗口复位，累计计数保留）
        self._stop_veto_logged = False
        # 重置首帧延续性确认状态（新 utterance 重新做边缘幻觉确认）
        self._pending_partial = ""
        self._partial_confirmed = False
        # 重置首 partial 被动埋点（新 utterance 重新计时）
        self._diag_utt_t0 = time.monotonic()
        self._diag_first_candidate_ts = None
        self._diag_partial_seen = 0
        self._diag_partial_withheld = 0
        self._diag_first_visible_logged = False

    @property
    def stop_veto_count(self) -> int:
        """停判否决累计次数（只读，供观测与测试断言）。"""
        return self._stop_veto_count

    def update_vad_evidence(self, vad_result: dict) -> None:
        """每帧刷新 VAD 证据快照（供停判拦截 user_speech_active 判定）。

        入参非 dict / 空 → 直接返回（不改动既有证据，避免半双工路径清空全双工证据）。
        时间戳统一用 time.monotonic，与 on_vad_speech_start 的
        _last_speech_end_time 同源时钟，避免混用 time.time 造成窗口判定错乱。
        """
        if not isinstance(vad_result, dict) or not vad_result:
            return
        parallel = vad_result.get("parallel")
        parallel_present = isinstance(parallel, dict)
        parallel_silence_ms = float("inf")
        if parallel_present:
            raw_silence = parallel.get("silence_duration_ms")
            if isinstance(raw_silence, (int, float)) and not isinstance(raw_silence, bool):
                parallel_silence_ms = float(raw_silence)
        self._last_vad_evidence = {
            "is_speaking": bool(vad_result.get("is_speaking")),
            # parallel 缺失（半双工/配置回退）时不得用"静默 0ms"推断用户仍在说话，
            # 否则 user_speech_active 恒真、should_reply 被永久否决（EC-1 回滚开关失效）。
            "parallel_present": parallel_present,
            "parallel_is_speech": bool(parallel.get("is_speech")) if parallel_present else False,
            "parallel_silence_ms": parallel_silence_ms,
        }
        self._last_vad_ts = time.monotonic()

    def is_bargein_blocked(self) -> bool:
        """AI 打断后 / TTS 首次出声后 300ms 内人类不可反打断。"""
        return time.monotonic() < self._bargein_block_until

    def arm_bargein_block(self, ms: float = 300.0) -> None:
        """开启人类不可打断窗口（取当前与目标的较晚者，不缩短已有窗口）。"""
        self._bargein_block_until = max(
            self._bargein_block_until, time.monotonic() + max(0.0, ms) / 1000.0
        )

    def note_agent_decision(self, decision: str, text: str = "") -> None:
        """记录 LLM 四态判定，并同步 SILENT / INTERRUPT 的本轮语义。"""
        normalized = (decision or "").strip().upper()
        if normalized == "IGNORE":
            normalized = "SILENT"
        self._last_agent_decision = normalized
        self._last_agent_decision_text = text or ""
        if normalized == "SILENT":
            self._silent_utterance = True
            self._no_fallback_this_utterance = True
        elif normalized == "INTERRUPT":
            # LLM 选择打断 → 本轮不再走 VAD speech_end 兜底（无论 reply_content 是否为空）
            self._no_fallback_this_utterance = True
            self._silent_utterance = False
        elif normalized == "REPLY":
            self._silent_utterance = False

    def should_preserve_asr_context(self) -> bool:
        """SILENT 且尚未触发主管线时，保留流式 ASR 上下文（不发送 is_last / 不 reset）。"""
        return self._silent_utterance and not self._has_triggered_this_utterance

    async def record_silent_turn(self, text: str) -> None:
        """SILENT：把用户文本写入会话历史（仅 user，无 assistant），保留上下文。"""
        text = (text or "").strip()
        if not text:
            return
        try:
            from server.dependencies import get_context_manager

            context_mgr = get_context_manager()
            await context_mgr.ensure_session_async(
                self.session_id,
                workspace_id="agent-chats",
                title="双流式对话",
                metadata={"agent_id": self.agent_id},
            )
            user_metadata = None
            if self._last_speaker_name:
                user_metadata = {"speaker": self._last_speaker_name}
            await context_mgr.add_message_async(
                session_id=self.session_id, role="user", content=text,
                metadata=user_metadata,
            )
            logger.info(
                "[SILENT] 保留上下文：client=%s text=%r（不回复）",
                self.client_id,
                text[:40],
            )
        except Exception as e:
            logger.error(f"SILENT 上下文记录失败: {e}")

    def user_speech_active(self, window_ms: Optional[int] = None) -> bool:
        """用户当前是否仍在说话（停判拦截判据）。

        - window_ms 缺省时取并行 VAD 配置的 consistency_window_ms（默认 500）；
        - 无证据 → False（未接入/单测旧路径放行 ensure_reply）；
        - 先做新鲜度判定：证据早于窗口 → False（陈旧证据放行，不误拦）；
        - 主 VAD 判有声 → True；
        - 仅当证据携带并行 VAD（parallel_present）时，才用并行"有声/最近静默<窗口"
          作为补充判据；parallel 缺失（半双工或 parallel.enabled=false）时只看主 VAD，
          保证回滚开关与变更前等价。
        """
        if window_ms is None:
            # 函数内 import 避免 audio ↔ vad_processor 的模块级循环依赖
            from server.services.vad_processor import get_parallel_config

            window_ms = int(get_parallel_config().get("consistency_window_ms", 500) or 500)
        evidence = self._last_vad_evidence
        if evidence is None:
            return False
        if (time.monotonic() - self._last_vad_ts) * 1000 > window_ms:
            return False
        if evidence.get("is_speaking"):
            return True
        if not evidence.get("parallel_present"):
            return False
        return bool(
            evidence.get("parallel_is_speech")
            or evidence.get("parallel_silence_ms", float("inf")) < window_ms
        )

    async def on_partial_result(self, asr_result: dict) -> None:
        """ASR Partial Result 主驱动：立即触发 LLM Speculative Prefill

        这是双流式模式的核心：Partial Result（is_final=False）产出即触发 LLM，
        不等 VAD on_end 的 500ms 静默判定，可省下约 500ms 端到端延迟。
        每个 utterance 仅触发一次（由 _has_triggered_this_utterance 控制），
        避免同一 utterance 内多个 Partial 重复触发 LLM。

        边缘幻觉防护（首帧延续性确认，2026-08-19 重构）：
        音频起始边缘的首个 partial 可能是 SenseVoice 幻觉（如 'Yeah。'），
        但 'Yeah。'/'二？'/'好'/'how are you' 也可能是真实输入，不能按
        字符类型/长度一刀切。改为延续性确认：未确认的候选 partial 延迟一拍，
        若下一帧延续/复现它则确认为真实输入（推送+触发），否则丢弃
        （幻觉只闪现一次即被真实内容替换、无延续关系）。已确认后直通，
        对稳定流不引入额外延迟。
        """
        text = asr_result.get("text", "").strip()
        # 诊断日志：确认 on_partial_result 被调用及其参数
        logger.debug("[DIAG-PARTIAL] on_partial_result called, text='%s' (len=%d), is_final=%s, has_triggered=%s, confirmed=%s, threshold=%s", text, len(text), asr_result.get('is_final'), self._has_triggered_this_utterance, self._partial_confirmed, self._trigger_char_threshold)
        if not text:
            return

        # ---- 首 partial 被动埋点：累计候选数与首候选到达时刻（零阻断）----
        self._diag_partial_seen += 1
        if self._diag_first_candidate_ts is None:
            self._diag_first_candidate_ts = time.monotonic()

        # ---- 首帧延续性确认（仅未确认时启用，已确认后直通）----
        if not self._partial_confirmed:
            if not self._pending_partial:
                # 尚无候选：暂存当前帧，等下一帧确认；不推送前端、不触发
                self._pending_partial = text
                self._diag_partial_withheld += 1
                logger.debug("[DIAG-PARTIAL] cache candidate partial for confirmation: %r", text)
                return
            if not _is_continuation(self._pending_partial, text):
                # 候选未被延续/复现 → 判定为音频边缘幻觉，丢弃（不推送、不触发）
                logger.debug("[DIAG-PARTIAL] drop unconfirmed edge partial: %r (replaced by %r)", self._pending_partial, text)
                self._pending_partial = text
                self._diag_partial_withheld += 1
                return
            # 候选被下一帧延续/复现 → 确认为真实输入，用较完整的一帧继续
            prev = self._pending_partial
            self._partial_confirmed = True
            self._pending_partial = ""
            text = text if len(text) >= len(prev) else prev
            logger.debug("[DIAG-PARTIAL] confirmed real input: %r (continued by %r)", prev, text)

        # ---- 首个可见 partial 打点：一行 INFO 区分"容器侧晚"与"确认扣留churn" ----
        if not self._diag_first_visible_logged:
            self._diag_first_visible_logged = True
            _now = time.monotonic()
            _t0 = self._diag_utt_t0
            logger.info(
                "[DIAG-FIRST-PARTIAL] 首候选=%.0fms 确认+%.0fms 可见=%.0fms 候选数=%d 扣留=%d text=%r",
                (self._diag_first_candidate_ts - _t0) * 1000 if _t0 else -1.0,
                (_now - self._diag_first_candidate_ts) * 1000,
                (_now - _t0) * 1000 if _t0 else -1.0,
                self._diag_partial_seen,
                self._diag_partial_withheld,
                text[:30],
            )

        # 推送 Partial 文本给前端（实时显示用户正在说什么）
        logger.debug("[DIAG-PARTIAL] before _send_partial")
        self._store_speaker(asr_result)
        await self._send_partial(text, speaker=self._last_speaker_name, speaker_label=self._last_speaker_label)
        logger.debug("[DIAG-PARTIAL] after _send_partial")

        # 同一 utterance 内仅触发一次 LLM，避免 Partial 增量导致重复 Prefill
        if self._has_triggered_this_utterance:
            return

        # 触发条件：文本达到阈值字数（2 字），避免单字误触发
        if len(text) < self._trigger_char_threshold:
            return

        self._has_triggered_this_utterance = True

        # 上下文整合：合并未触发 LLM 的 pending 文本 + 当前 Partial 文本
        # 这样前几句未触发回复的话不会丢失，也不会膨胀上下文轮次数
        if self._pending_user_text:
            full_user_text = f"{self._pending_user_text} {text}"
            self._pending_user_text = ""
        else:
            full_user_text = text

        self._current_user_text = full_user_text

        # 通知前端 LLM Prefill 已启动（前端可显示"正在思考"状态）
        logger.debug("[DIAG-PARTIAL] before _send_prefill_started")
        await self._send_prefill_started(full_user_text)
        logger.debug("[DIAG-PARTIAL] after _send_prefill_started, creating pipeline task")

        # 异步启动 LLM → TextSmoother → TTS 流水线，不阻塞音频帧接收
        # 覆盖槽位前回收旧流水线，防 prefill 窗口内新 utterance 使旧 pipeline 成为孤儿（双路 TTS）
        await self._cancel_stale_pipeline()
        self._pipeline_task = asyncio.create_task(self._run_pipeline(full_user_text))

    async def on_vad_speech_end(self, asr_result: Optional[dict]) -> None:
        """VAD 兜底：修正 Final 文本并兜底触发未启动的 pipeline

        双流式模式下主流程由 ASR Partial Result 驱动，此处做收尾：
        - 已触发：用 VAD on_end 后的 Final 文本修正上下文记录（比 Partial 更准确）
        - 未触发：兜底触发 pipeline（2026-08-19 新增）
          实测 SenseVoice 对短音频常只产出 final（无 partial），且 final 可能在
          VAD speech_end **之前**到达（此时 on_final_result 因 is_speaking=True
          判定"final 迟到"而拦截触发，仅累积 pending）。若不在此兜底，该 utterance
          的 pipeline 永不启动（无回复，voice_e2e 偶发复现）。VAD speech_end 是
          语音结束的可靠信号，据此用 pending+final 兜底触发。
        """
        final_text = ""
        if asr_result:
            final_text = asr_result.get("text", "").strip()

        # 记录本段落最近注册说话人（供上下文记录/最终输出取用）
        self._store_speaker(asr_result)

        # 记录语音结束时间：供 on_vad_speech_start 的打断保护窗口使用
        self._last_speech_end_time = time.monotonic()

        # 语音延迟埋点（spec Task 4）：speech_end 开新轮（record 内部吞异常，零阻断）
        get_voice_latency_tracker().record(self.client_id, "speech_end")

        if self._has_triggered_this_utterance:
            # 当前 utterance 已触发 LLM：用 Final 文本修正上下文记录
            # Final 文本比 Partial 更准确（VAD on_end 后 ASR 有完整上下文）
            self._final_user_text = final_text or self._current_user_text

            # 调度后台任务：等待流水线完成后记录上下文
            # 不阻塞音频帧接收，流水线可能仍在生成 TTS
            # B7: 经 _schedule_finalize_turn 调度，防同一轮重复调度重复记录
            pipeline_task = self._pipeline_task
            if pipeline_task is not None:
                self._schedule_finalize_turn(pipeline_task)
            return

        # ---- 未触发：VAD speech_end 兜底触发 ----
        # LLM 本轮已选择 INTERRUPT（无论是否带插话内容）：不再兜底，避免双路 TTS。
        # SILENT（说完不回复）：同样不兜底，尊重"判定说完不回复"。
        if self._no_fallback_this_utterance or self._silent_utterance:
            logger.info(
                "[NO-FALLBACK] 跳过 VAD 兜底：decision=%s silent=%s client=%s",
                self._last_agent_decision or "-",
                self._silent_utterance,
                self.client_id,
            )
            return

        # 若本 utterance 已由 LLM 插话打断（interrupt_and_reply 置位），则跳过 VAD
        # 兜底触发：插话回应（_play_reply）已作为新 pipeline 在播，此刻再兜底触发
        # 主 pipeline 会形成双路 TTS 并发。LLM 选择打断即不兜底（不再依赖配置开关）。
        if self._agent_interrupt_triggered:
            return

        # final 若已在 speech_end 前到达，会被 on_final_result 以 is_speaking=True
        # 累积进 pending；此处合并 pending + final 触发（文本过短则留待合并）。
        # B12 方向性修复：子串包含改双向判定取较长者——旧实现单向
        # `final not in pending` 会在 pending ⊂ final 时拼接出重复文本
        # （如 "你好" + "你好今天" → "你好 你好今天"）。
        candidate = final_text or self._pending_user_text
        if len(candidate) < self._trigger_char_threshold:
            return

        if self._pending_user_text and final_text:
            if final_text in self._pending_user_text:
                # final 是 pending 的子串/复现 → 取更完整的 pending
                full_user_text = self._pending_user_text
            elif self._pending_user_text in final_text:
                # pending 是 final 的子串/前缀 → 取更完整的 final
                full_user_text = final_text
            else:
                # 互不包含 → 拼接
                full_user_text = f"{self._pending_user_text} {final_text}"
        elif final_text:
            full_user_text = final_text
        else:
            full_user_text = self._pending_user_text
        self._pending_user_text = ""

        self._has_triggered_this_utterance = True
        self._current_user_text = full_user_text
        self._final_user_text = final_text or full_user_text

        logger.debug("[DIAG-PARTIAL] on_vad_speech_end fallback trigger, text='%s'", full_user_text)
        await self._send_prefill_started(full_user_text)
        await self._cancel_stale_pipeline()
        self._pipeline_task = asyncio.create_task(self._run_pipeline(full_user_text))
        self._schedule_finalize_turn(self._pipeline_task)

        # 注意：不在此处重置 _has_triggered_this_utterance。
        # final 结果在 speech_end 之后才到达，on_final_result 需要凭此 flag
        # 判断该 utterance 是否已触发 pipeline；flag 由下一次 speech_start 重置。

    async def on_final_result(self, asr_result: dict, is_speaking: bool = False) -> None:
        """ASR Final Result 兜底驱动：短语音无 partial 时的 pipeline 触发入口

        VAD 门控下语音段常被切到 <1.5s，短句可能全程无 partial（说话即结束），
        若仅依赖 on_partial_result 触发，短语音永远得不到 LLM 响应（2026-08-05
        实测：4 轮测试 pipeline 零启动）。此处兜底：
        - 已触发：仅修正 Final 文本用于上下文记录（比 Partial 准确）
        - 未触发且文本达阈值：合并 pending + final 直接触发 pipeline
        - 未触发且文本过短：累积 pending，留待下一 utterance 合并
        - is_speaking=True（final 迟到，用户已开说下一句）：仅合并 pending，
          不得触发过时 pipeline 抢话（2026-08-05 实测 pending 重复合并复现）
        """
        text = asr_result.get("text", "").strip()
        if not text:
            return

        self._store_speaker(asr_result)
        # T12：ASR 终稿/授权声学事件单点入库（失败静默，不影响语音主路径）
        self._record_asr_affect(text, asr_result)
        # 推送 Final 转写文本给前端（语音识别的最终确认）
        await self._send_partial(text, is_final=True, speaker=self._last_speaker_name, speaker_label=self._last_speaker_label)
        # 语音延迟埋点（spec Task 4）：asr_final（final 文本产生处，零阻断）
        get_voice_latency_tracker().record(self.client_id, "asr_final")

        if self._has_triggered_this_utterance:
            # 已由 Partial 触发：仅修正 Final 文本
            self._final_user_text = text
            return

        # 未触发：文本过短（<2 字）或 final 迟到（用户已在说下一句），
        # 均只累积 pending，不单独触发
        if len(text) < self._trigger_char_threshold or is_speaking:
            if self._pending_user_text:
                self._pending_user_text = f"{self._pending_user_text} {text}"
            else:
                self._pending_user_text = text
            return

        # 本轮已判定 SILENT / LLM 选择 INTERRUPT：不启动兜底回复
        if self._no_fallback_this_utterance or self._silent_utterance:
            self._final_user_text = text
            logger.info(
                "[NO-FALLBACK] on_final_result 跳过兜底：decision=%s client=%s",
                self._last_agent_decision or "-",
                self.client_id,
            )
            return

        # 兜底触发：合并 pending + final，直接启动 pipeline
        self._has_triggered_this_utterance = True
        if self._pending_user_text:
            full_user_text = f"{self._pending_user_text} {text}"
            self._pending_user_text = ""
        else:
            full_user_text = text

        self._current_user_text = full_user_text
        self._final_user_text = text  # Final 即最准确文本，直接用于上下文记录

        logger.debug("[DIAG-PARTIAL] on_final_result fallback trigger, text='%s'", full_user_text)
        await self._send_prefill_started(full_user_text)

        # 异步启动 LLM → TextSmoother → TTS 流水线，不阻塞音频帧接收
        await self._cancel_stale_pipeline()
        self._pipeline_task = asyncio.create_task(self._run_pipeline(full_user_text))
        # 兜底路径 speech_end 已过，无人调度 _finalize_turn，此处自行调度记录上下文
        self._schedule_finalize_turn(self._pipeline_task)

    async def ensure_reply(self) -> None:
        """回复兜底（Feature B should_reply=True 专用）：确保主管线产出回复。

        与 interrupt_and_reply 解耦：**不** cancel 主管线、**不**置
        _agent_interrupt_triggered、**不**外发打断事件（voice.interrupted 已删除）——回复由主
        LLM 管线（LLM→TextSmoother→TTS）产出，保持 low-latency partial 驱动路径。
        - 主管线已启动（_has_triggered_this_utterance=True）：no-op，防重复管线
        - 未启动且候选文本达阈值：启动主管线（合并 pending/final 文本）
        """
        if self._has_triggered_this_utterance:
            return
        candidate = self._current_user_text or self._pending_user_text or self._final_user_text
        if not candidate or len(candidate) < self._trigger_char_threshold:
            return
        self._has_triggered_this_utterance = True
        self._current_user_text = candidate
        self._final_user_text = candidate
        await self._send_prefill_started(candidate)
        await self._cancel_stale_pipeline()
        self._pipeline_task = asyncio.create_task(self._run_pipeline(candidate))
        self._schedule_finalize_turn(self._pipeline_task)

    async def _run_pipeline(self, user_text: str) -> None:
        """运行 LLM → TextSmoother → TTS 全链路流水线

        数据流向：
          LLM stream_chat() → TextSmoother.smooth() → TTS synthesize_stream_fine()
          → voice.tts_chunk 流式返回前端

        每一环都是 async generator，形成流水线并行：
        LLM 吐出第一个 token 即开始平滑缓冲，平滑缓冲输出第一个词组即开始 TTS 合成，
        TTS 合成出第一个音频块即推送给前端。全链路首包音频延迟 < 300ms。
        """
        # 注入当前语音会话 client_id 到 contextvars（工具执行读取）。
        # token 保存 set 的返回值，供 finally 中复位，避免引用未定义变量抛 NameError。
        token = set_active_client_id(self.client_id)
        try:
            # 延迟导入避免循环依赖
            from server.chat_helpers import (
                get_agent_config,
                get_llm_client_for_agent,
                retrieve_memory_context,
            )
            from server.prompt_builder import build_messages, load_history_snapshot, REALTIME_VOICE_HISTORY_LIMIT
            from server.dependencies import get_context_manager, get_memory_manager
            from server.services.text_smoother import TextSmoother

            # 1. 获取 Agent 配置
            agent_config = get_agent_config(self.agent_id)
            if not agent_config:
                await self.manager.send_message(self.client_id, create_error(
                    request_id=self.request_id,
                    action=VoiceActions.DUAL_STREAM,
                    code="AGENT_NOT_FOUND",
                    message=f"Agent '{self.agent_id}' 不存在"
                ))
                return

            context_mgr = get_context_manager()

            # 2. 记忆策略：voice_memory_fast 决定「每轮预检索」还是「仅工具触发」
            #   - 默认(auto，voice_memory_fast=False)：每轮调用 retrieve_memory_context
            #     （MemoryRouter 完整检索）预注入记忆——记忆强、首字微延迟（用户已裁定接受）。
            #   - 快速模式(fast，voice_memory_fast=True)：不预检索，LLM 通过记忆工具按需召回，
            #     省去每轮 Embedding 检索与大量记忆 token；代价是仅当用户话题触及历史时才触发检索。
            fast_mode = bool(agent_config.get("voice_memory_fast", False))
            memory_context = None
            if not fast_mode:
                try:
                    memory_mgr = get_memory_manager()
                    if memory_mgr is not None:
                        memory_context = await retrieve_memory_context(
                            agent_config, memory_mgr, user_text, self.session_id
                        )
                except Exception as _mem_e:
                    logger.warning(f"双流式记忆检索失败，降级为无记忆: {_mem_e}")

            # 3. 构建 messages（实时语音模式）
            # 保留：核心 System Prompt(padded) + 记忆(auto 预注入) + 最近 2 轮对话
            # 跳过：重型隐藏提示词、技能注入（控制 token 膨胀，维持语音低延迟）
            history = await load_history_snapshot(context_mgr, self.session_id, REALTIME_VOICE_HISTORY_LIMIT)
            messages = build_messages(
                agent_config, context_mgr, self.session_id,
                user_text, memory_context=memory_context, is_realtime_voice=True,
                history=history,
            )

            # 4. 获取 LLM client
            llm = get_llm_client_for_agent(agent_config)

            # 5. LLM 流式输出（vLLM 90 tokens/s, TTFT ~80ms）
            # 实时语音回复应为短口语（2~3 句），max_tokens 限制 150：
            # 阻断多轮上下文污染后 LLM 进入长文总结模式（实测单轮 370+ chunk），
            # 避免单 pipeline 长时间占用 TTS 导致并发排队、端到端延迟暴涨
            # 语音注入与普通模式一致的完整工具（get_tools_for_agent），使语音链路具备
            # 相同的工具能力；工具调用经 _voice_stream_with_tools 执行并二次生成文本。
            # 两种模式的工具能力相同，差异仅在记忆获取方式：
            #   - auto：每轮预注入记忆 + 也可工具调用
            #   - fast：不预检索，靠工具按需召回
            # 语音延迟埋点（spec Task 4）：发起 LLM 请求前打 llm_start（零阻断）
            get_voice_latency_tracker().record(self.client_id, "llm_start")
            llm_stream = llm.stream_chat(
                messages=messages,
                temperature=agent_config.get("temperature", 0.7),
                max_tokens=min(agent_config.get("max_tokens", 4096), 150),
                tools=self._resolve_voice_tools(),
            )
            llm_stream = self._voice_stream_with_tools(
                llm_stream, messages, llm,
                temperature=agent_config.get("temperature", 0.7),
                max_tokens=min(agent_config.get("max_tokens", 4096), 150),
            )
            llm_stream = self._mark_llm_first_token(llm_stream)

            # 6. TextSmoother 平滑缓冲（30ms 滑动窗口聚合碎片 Token）
            # LLM 吐出的 token 往往只有 1~2 字，直接喂 TTS 会导致发音诡异。
            # TextSmoother 以 30ms 窗口聚合为 3~5 字词组块，用 ~40ms 延迟换取音质提升。
            # ~40ms 远小于 300ms 总预算，且 TTS 合成与播放可流水线并行，用户无感。
            # C4 P50<600ms 优化：window_ms 40 → 30（TextSmoother 内部 clamp 到 30~50ms）
            # 节省 ~10ms 首块输出延迟
            # C4 P50<400ms 三轮激进优化：char_threshold 3 → 2（绕过 TextSmoother 默认硬下限 3）
            # 让 LLM 吐 2 字即触发 TTS，省额外 ~30-50ms
            # 注意：2 字切片可能影响音质，TextSmoother 的 30ms 窗口会聚合部分碎片
            smoothed_stream = TextSmoother.smooth(
                llm_stream, window_ms=30, char_threshold=2
            )
            # T12：TTS 情绪通道（独立订阅 episode）——关闭/失败/shadow 时原样保留基线流
            smoothed_stream = self._tts_affect_stream(smoothed_stream)

            # 7. TTS 细粒度流式合成（边收边切边合成）
            # synthesize_stream_fine 接受 token 流，4 字即切片送 TTS，
            # 不必等整句，首包音频延迟压缩数百毫秒
            await set_tts_playing(self.client_id, True)
            self._tts_chunk_index = 0
            # 新一轮 TTS：允许首块音频重新开启 300ms 人类不可打断窗口
            self._tts_bargein_block_armed = False
            # 语音延迟埋点：主管线 TTS 首块打点待命（_send_tts_chunk 消费，零阻断）
            self._tts_first_chunk_pending = True
            self._current_assistant_text = ""

            # 构建 Qwen3 统一编排合成参数（参考音频资产/路径）
            tts_kwargs: dict = self._build_tts_kwargs()

            async for chunk in self.tts_service.synthesize_stream_fine(
                token_stream=smoothed_stream,
                # char_threshold 3→2（2026-08-18 WS 全链路 <800ms 优化）：首个 TTS 片段
                # 在 2 字即触发，减少 LLM 生成等待 ~10-20ms。仅影响首片段触发时机，
                # 后续片段仍按标点/窗口聚合，音质不受影响。
                char_threshold=2,
                **tts_kwargs
            ):
                # 流结束标记
                if chunk.get("is_final"):
                    await self._send_tts_chunk(chunk, is_final=True)
                    break

                # 累积助手回复文本（用于上下文记录）
                text_segment = chunk.get("text_segment", "")
                if text_segment:
                    self._current_assistant_text += text_segment

                # 有音频数据则推送给前端，不等整句合成完毕
                audio_data = chunk.get("audio_data")
                if audio_data:
                    await self._send_tts_chunk(chunk, is_final=False)

            self._pipeline_completed = True

        except asyncio.CancelledError:
            # 被打断（用户开口触发全双工打断）：将当前用户文本累积到 pending
            # 供下一轮合并，不丢失用户已说的内容
            self._pipeline_completed = False
            if user_text:
                if self._pending_user_text:
                    self._pending_user_text = f"{self._pending_user_text} {user_text}"
                else:
                    self._pending_user_text = user_text
            raise
        except Exception as e:
            logger.error(f"双流式流水线错误: {e}", exc_info=True)
            self._pipeline_completed = False
            await self.manager.send_message(self.client_id, create_error(
                request_id=self.request_id,
                action=VoiceActions.DUAL_STREAM,
                code="PIPELINE_ERROR",
                message=str(e)
            ))
        finally:
            # 复位 contextvars，避免 task 复用/异常路径下 client_id 残留串扰
            reset_active_client_id(token)
            try:
                await set_tts_playing(self.client_id, False)
            except Exception as e:
                logger.error(f"重置 TTS 播放状态失败: {e}")

    def _resolve_voice_tools(self) -> Optional[list]:
        """双流式语音的工具集：与普通模式一致的完整工具（get_tools_for_agent）。

        直接透传全部工具（内置 + 主模型工具），使语音链路具备与普通聊天相同的
        工具能力（记忆召回 / 搜索 / 助手 / 插件等）。工具调用经 _voice_stream_with_tools
        执行并二次生成。失败时返回 None（等价于不注入工具，静默降级）。
        """
        from server.chat_helpers import get_tools_for_agent

        try:
            return get_tools_for_agent() or None
        except Exception as e:
            logger.warning(f"双流式工具解析失败: {e}")
            return None

    async def _voice_stream_with_tools(
        self, llm_stream, messages, llm, temperature: float, max_tokens: int
    ):
        """快速模式：透传内容 token，若 LLM 发出记忆工具调用则执行并二次生成纯文本。

        同一轮内内容与工具调用互斥（模型要么流文本、要么调工具），因此工具触发
        时前面不会已有可误喂 TTS 的内容。工具执行后经 llm.chat 二次生成，把最终
        文本作为单个 token 继续交给 TextSmoother 产出语音。
        """
        tool_calls = []
        async for chunk in llm_stream:
            if isinstance(chunk, dict) and chunk.get("tool_calls"):
                tool_calls.extend(chunk["tool_calls"])
                continue
            yield chunk

        if not tool_calls:
            return

        from server.core.tools.builtin import execute_tool_calls_async

        try:
            await execute_tool_calls_async(tool_calls, messages)
        except Exception as e:
            logger.warning(f"双流式快速模式工具执行失败: {e}")

        try:
            resp = await llm.chat(
                messages=messages, stream=False, temperature=temperature, max_tokens=max_tokens
            )
        except TypeError:
            resp = await llm.chat(messages=messages, stream=False)
        text = (getattr(resp, "content", None) or "").strip()
        if text:
            yield text

    async def _cancel_stale_pipeline(self) -> None:
        """取消并回收旧流水线任务（覆盖 _pipeline_task 槽位前调用）

        场景：LLM prefill 窗口（TTS 未标记播放、guard window 外）内新 utterance
        触发新 pipeline 时，旧 pipeline 若仍在途且未被 cancel 将成为孤儿任务，
        与新 pipeline 并发推流导致双路 TTS。覆盖赋值前调用本方法：
        - 旧任务在途 → cancel 并至多等待 0.5s 回收，不抛未捕获异常；
        - 旧任务已结束 → 直接跳过 cancel；
        - 完成后槽位置 None。
        """
        task = self._pipeline_task
        if task and not task.done():
            task.cancel()
            try:
                # asyncio.wait 不向调用方传播任务自身的 CancelledError/异常，
                # 仅等待其终结（至多 0.5s，超时则任务留在取消流程中自行收尾）
                await asyncio.wait([task], timeout=0.5)
            except (asyncio.CancelledError, Exception):
                pass
            if task.done():
                # 主动取回结果，避免 "Task exception was never retrieved" 告警
                try:
                    task.result()
                except (asyncio.CancelledError, Exception):
                    pass
        self._pipeline_task = None

    async def _interrupt_pipeline(self) -> None:
        """打断当前流水线（毫秒级全双工打断）

        用户开口说话时立即取消正在运行的 LLM+TTS 流水线，
        停止 TTS 播放。CancelledError 处理器会将当前用户文本累积到 pending。
        """
        if self._pipeline_task and not self._pipeline_task.done():
            self._pipeline_task.cancel()
            try:
                await self._pipeline_task
            except asyncio.CancelledError:
                pass
        # （voice.interrupted 事件已删除：前端零消费；打断提示由 agent_interrupt_user 承接）

    async def _finalize_turn(self, pipeline_task: asyncio.Task) -> None:
        """等待流水线完成后记录上下文（使用 VAD 修正后的 Final 文本）

        后台任务：不阻塞音频帧接收。等待 _pipeline_task 完成后，
        使用 _final_user_text（VAD on_end 修正后的 Final 文本）记录上下文。
        若流水线被新 utterance 打断（_pipeline_task is not self._pipeline_task），
        则跳过记录（用户文本已由 CancelledError 处理器累积到 pending）。

        B7 原子置位：仅当此 task 仍是当前流水线时，先把 _pipeline_task 置 None
        （在 await _record_context 之前），使并发/重复的 finalize 在 record 的
        await 窗口内立即判定"非当前流水线"，保证单轮上下文只写一次。
        """
        try:
            await pipeline_task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

        # 仅当此 task 仍是当前流水线时才处理（若已被新 utterance 的 pipeline
        # 替换，则跳过，避免覆盖新轮次状态）
        if self._pipeline_task is pipeline_task:
            # 原子置位：先摘除当前流水线引用，再执行上下文记录
            self._pipeline_task = None
            if self._pipeline_completed:
                # 语音延迟埋点（spec Task 4）：一轮回复完成，打 turn_done 结算入缓冲
                get_voice_latency_tracker().record(self.client_id, "turn_done")
                # 使用 VAD 修正后的 Final 文本记录上下文（比 Partial 更准确）
                user_text = self._final_user_text or self._current_user_text
                await self._record_context(user_text, self._current_assistant_text)
            # 重置本轮状态
            self._current_user_text = ""
            self._current_assistant_text = ""
            self._final_user_text = ""
            self._pipeline_completed = False

    def _build_tts_kwargs(self) -> dict:
        """构建 Qwen3 统一编排合成参数：
        优先传 ref_asset_id/refs（参考音频资产），无则回退旧 ref_audio_path/ref_text。
        附带 agent_id，使 TTS 在无显式 refs 时按该 Agent 绑定参考音频选音色（A3）。
        """
        tts_kwargs: dict = {}
        if self._ref_asset_id:
            tts_kwargs["ref_asset_id"] = self._ref_asset_id
        if self._refs:
            tts_kwargs["refs"] = self._refs
        if self._ref_audio_path:
            tts_kwargs["ref_audio_path"] = self._ref_audio_path
        if self._ref_text:
            tts_kwargs["ref_text"] = self._ref_text
        if getattr(self, "agent_id", None):
            tts_kwargs["agent_id"] = self.agent_id
        return tts_kwargs

    async def interrupt_and_reply(self, reply_content: str) -> None:
        """AI 主动插话打断：停止当前 TTS 播放，并（若有 content）立即播一条插话回应。

        由 LLM 打断判定（agent_interrupt_user）命中后调用，是"AI 打断人"的动作执行点。
        【标签解耦】打断与回复独立（用户裁决全量重构）：
        - 有 reply_content（AI 插话回应）：真打断——cancel 主管线 + 置打断标记 +
          _play_reply 直接播报（后续用户开口可再次打断）。
        - 无 reply_content（仅让位，回复由主 pipeline 生成，对应独立 LLM 模式）：
          **不** cancel 主管线、**不**置 _agent_interrupt_triggered。
          避免"空打断"反复摧毁在途回复
          ——paused_long 等长句场景实测根因：LLM 在用户组织语言中反复判 INTERRUPT，
          空打断逐个 cancel 主管线，导致用户实际听不到任何回复。
        （voice.interrupted 事件已删除：前端零消费，打断确认由上方 agent_interrupt_user 承接）
        """
        # W3: 打断确认事件（前端 useWebSocket.ts 监听 agent_interrupt_user，透传 onMessage）。
        # 双流实时语音链路的打断确认点（route_agent_interrupt_result → 本方法）；
        # 发送失败不影响打断主流程。
        try:
            await self.manager.send_message(self.client_id, {
                "type": "agent_interrupt_user",
                "data": {
                    "agent_id": self.agent_id,
                    "session_id": self.session_id,
                    "has_reply": bool(reply_content),
                    "timestamp": time.time(),
                },
            })
        except Exception as e:
            logger.warning(f"发送 agent_interrupt_user 事件失败（不影响打断主流程）: {e}")

        if reply_content:
            # 动作预设展开（Task 4.2）：插话回复文本在播报与 agent_reply 下发前
            # 展开 [action:预设名]，保证语音正文与前端展示/历史一致。
            # 失败静默回退原文本，不影响打断主流程。
            try:
                from server.services.preset_expand import expand_action_presets
                reply_content = expand_action_presets(reply_content, self.agent_id)
            except Exception as e:
                logger.warning(f"动作预设展开失败（原样播报）: {e}")

            # AI 打断人：立即开启 300ms 人类不可打断窗口（给人反应停止说话的时间）
            self.arm_bargein_block(300)

            # 标记当前 utterance 已由 LLM 插话打断（供 speech_end_fallback 互斥使用：
            # on_vad_speech_end 据此跳过 VAD 兜底触发，避免双路 TTS 并发）
            self._agent_interrupt_triggered = True

            # 停止当前正在播放的 TTS（若有），并回收旧 pipeline 槽位
            # （复用 _cancel_stale_pipeline：cancel + 至多 0.5s 回收 + 槽位置 None，
            # 防旧任务孤儿化后与新 _play_reply 并发推流）
            await self._cancel_stale_pipeline()

            logger.debug("[DIAG-INTERRUPT] AI 插话播报: %s", reply_content[:40])
            # 插话回应作为新的 pipeline，后续用户开口可再次打断
            self._pipeline_task = asyncio.create_task(self._play_reply(reply_content))

            # W3: 打断后的 agent 回复下发事件（前端 useWebSocket.ts 监听 agent_reply，
            # 透传 onMessage）。选择"下发时"（而非 TTS 播完）发送：重打打断场景下
            # 在途回复会被 cancel，播完时点可能永不到达；发送失败不影响打断主流程。
            try:
                await self.manager.send_message(self.client_id, {
                    "type": "agent_reply",
                    "data": {
                        "agent_id": self.agent_id,
                        "session_id": self.session_id,
                        "content": reply_content,
                        "timestamp": time.time(),
                    },
                })
            except Exception as e:
                logger.warning(f"发送 agent_reply 事件失败（不影响打断主流程）: {e}")
        # 仅让位（无 reply_content）：不 cancel 主管线、不置打断标记；不外发任何事件。
        # 回复由主 LLM 管线产出（partial/final/ensure_reply 已驱动），不被空打断摧毁。
        # （原 voice.interrupted 发送已删除：前端零消费，打断确认由 agent_interrupt_user 承接）

    async def _play_reply(self, reply_content: str) -> None:
        """直接合成并播报一段固定文本（AI 插话回应），不经过 LLM。

        复用 TextSmoother + TTS 细粒度流式合成链路，与主 pipeline 一致。
        """
        if not reply_content:
            return
        from server.services.text_smoother import TextSmoother

        async def _reply_tokens():
            # 按字符产出，模拟 LLM token 流（TextSmoother 会按窗口聚合）
            for ch in reply_content:
                yield ch

        await set_tts_playing(self.client_id, True)
        self._tts_chunk_index = 0
        # 插话回复同为新一轮 TTS：允许首块音频重新开启 300ms 保护窗
        self._tts_bargein_block_armed = False
        # 语音延迟埋点：AI 插话回复不属用户语音轮次，禁用 tts_first_chunk 打点
        self._tts_first_chunk_pending = False
        self._current_assistant_text = ""
        try:
            async for chunk in self.tts_service.synthesize_stream_fine(
                token_stream=self._tts_affect_stream(TextSmoother.smooth(
                    _reply_tokens(), window_ms=30, char_threshold=2
                )),
                **self._build_tts_kwargs(),
            ):
                if chunk.get("is_final"):
                    await self._send_tts_chunk(chunk, is_final=True)
                    break
                text_segment = chunk.get("text_segment", "")
                if text_segment:
                    self._current_assistant_text += text_segment
                if chunk.get("audio_data"):
                    await self._send_tts_chunk(chunk, is_final=False)
        finally:
            await set_tts_playing(self.client_id, False)

    async def _send_partial(self, text: str, is_final: bool = False, speaker: str = "", speaker_label: str = "") -> None:
        """发送 ASR 识别文本给前端（Partial 实时显示 / Final 最终确认）。

        speaker 唯一来源是注册说话人名（非空）：此时 data 附带
        speaker_id（=注册名）与 speaker_name 供前端气泡打标签；
        未注册/缺字段时（空串）data 不带 speaker 字段，伪名（spk_N）绝不外发。
        speaker_label 用于前端气泡的临时态说话人标签（如 pending 态"识别中"，
        此时 speaker 仍为空串，与 speaker_id/speaker_name 并存互不冲突）；
        默认空串时 data 不带 speaker_label，不改变既有外发行为。
        """
        # W2: data 补 session_id（前端 useWebSocket.ts voice.partial 分支已读 data.session_id）
        data: dict = {"text": text, "is_final": is_final, "session_id": self.session_id}
        if speaker_label:
            data["speaker_label"] = speaker_label
        if speaker:
            data["speaker_id"] = speaker
            data["speaker_name"] = speaker
        await self.manager.send_message(self.client_id, {
            "type": VoiceActions.PARTIAL,
            "data": data,
        })

    def _mark_llm_first_token(self, stream):
        """包装 LLM token 流：首个非空 token 到达时打 ttft 终点，零阻断。"""
        marked = False

        async def _gen():
            nonlocal marked
            async for chunk in stream:
                if not marked:
                    text = chunk if isinstance(chunk, str) else (
                        chunk.get("content") or chunk.get("text") if isinstance(chunk, dict) else None)
                    if text:
                        marked = True
                        get_voice_latency_tracker().record(self.client_id, "llm_first_token")
                yield chunk

        return _gen()

    async def _send_prefill_started(self, text: str) -> None:
        """发送 LLM Prefill 已启动信号给前端

        前端收到此信号可显示"正在思考"状态，并准备接收 TTS 音频流。
        这比等 LLM 第一个 token 到达再通知前端快 ~80ms（TTFT）。
        """
        await self.manager.send_message(self.client_id, {
            "type": VoiceActions.PREFILL_STARTED,
            "data": {
                "partial_text": text,
                "timestamp": time.time(),
                # W2: 补 session_id（前端 useWebSocket.ts voice.prefill_started 分支已读 data.session_id）
                "session_id": self.session_id,
            }
        })

    async def _send_tts_chunk(self, chunk: dict, is_final: bool) -> None:
        """发送 TTS 音频块给前端（流式推送，不等整句）"""
        # 语音延迟埋点（spec Task 4）：主管线首个 TTS 块打 tts_first_chunk（零阻断）
        if self._tts_first_chunk_pending:
            self._tts_first_chunk_pending = False
            get_voice_latency_tracker().record(self.client_id, "tts_first_chunk")
        audio_data = chunk.get("audio_data")
        audio_base64 = None
        if audio_data:
            audio_base64 = base64.b64encode(audio_data).decode("utf-8")
            # TTS 首次真正出声：开启 300ms 人类不可打断窗口（防残留帧误判撤回；
            # 用户裁决仅保护前 300ms，之后恢复可打断）
            if not self._tts_bargein_block_armed:
                self._tts_bargein_block_armed = True
                self.arm_bargein_block(300)

        stream_msg = create_stream(
            request_id=self.request_id,
            action=VoiceActions.TTS_CHUNK,
            chunk_index=self._tts_chunk_index,
            data={
                "text_segment": chunk.get("text_segment", ""),
                "audio_data": audio_base64,
            },
            is_final=is_final
        )

        await self.manager.send_message(self.client_id, stream_msg)
        self._tts_chunk_index += 1

    async def _record_context(self, user_text: str, assistant_text: str) -> None:
        """记录上下文（合并未触发 LLM 的 partial 为单条 user 上下文）

        上下文整合核心逻辑：
        - 一轮对话 = 一条 user + 一条 assistant
        - 未触发 LLM 回复的 utterance 已在 on_partial_result 中合并到 user_text
        - 上下文记录数 = 实际对话轮次数，不因 Partial 数量增加而膨胀
        """
        if not user_text or not assistant_text:
            return

        try:
            from server.dependencies import get_context_manager
            context_mgr = get_context_manager()

            # 动作预设展开（Task 4.2）：语音链路回复文本落库前展开 [action:预设名]，
            # 保证历史恢复展示与前端标签驱动一致（TTS 流式增量已按原样下发）。
            # 失败静默回退原文本，不影响上下文记录。
            try:
                from server.services.preset_expand import expand_action_presets
                assistant_text = expand_action_presets(assistant_text, self.agent_id)
            except Exception as e:
                logger.warning(f"动作预设展开失败（原样落库）: {e}")

            # 确保 session 存在
            # 伴生C3 修复：ensure_session / add_message 同步 sqlite 直调 → 异步变体
            await context_mgr.ensure_session_async(
                self.session_id,
                workspace_id="agent-chats",
                title="双流式对话",
                metadata={"agent_id": self.agent_id},
            )

            # 记录完整轮次：user + assistant
            # 存在注册说话人时，user 消息附 metadata={"speaker": 注册名}，
            # content 正文不动，供下游（会议/上下文）感知说话人身份。
            user_metadata = None
            if self._last_speaker_name:
                user_metadata = {"speaker": self._last_speaker_name}
            await context_mgr.add_message_async(
                session_id=self.session_id, role="user", content=user_text,
                metadata=user_metadata,
            )
            await context_mgr.add_message_async(
                session_id=self.session_id, role="assistant", content=assistant_text
            )
        except Exception as e:
            logger.error(f"记录双流式上下文失败: {e}")

    async def finish(self) -> None:
        """结束会话，清理资源"""
        self._is_active = False
        # 取消正在运行的流水线
        if self._pipeline_task and not self._pipeline_task.done():
            self._pipeline_task.cancel()
            try:
                await self._pipeline_task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                # E2b 兜底：_run_pipeline 内部已自吞普通异常（仅重抛
                # CancelledError），正常不会走到这里；此分支防御 cancel 竞态
                # 窗口（取消送达前任务恰好抛错），确保 finish() 幂等安全。
                logger.warning(f"等待流水线任务结束时捕获非取消异常: {e}")
        # 取消所有追踪中的后台任务（打断判定/finalize 等），
        # 防止断连后在途任务仍启动新的 LLM+TTS pipeline 向已死连接推流。
        for task in list(self._background_tasks):
            if not task.done():
                task.cancel()
        # 重置 TTS 播放状态
        try:
            await set_tts_playing(self.client_id, False)
        except Exception:
            pass


def init_interrupt_module():
    """初始化 ASR 打断与 AI 插话打断模块单例，并加载 config.json 配置。

    此前 agent_interrupt 的 set_config 仅在 live_client 的运行时 config 消息中
    被调用，普通 WS 场景下单例保持默认 enabled=True——config.json 的
    agent_interrupt.enabled=false 从未生效（UnifiedConfig 未声明该节，
    config.json 的 agent_interrupt 键被 pydantic 静默丢弃）。此处启动时直接
    读取 config.json 原始内容补齐配置，使禁用/阈值等全局生效。
    """
    import json as _json
    from pathlib import Path

    from server.services.asr_interrupt import get_asr_interrupt_module
    get_asr_interrupt_module()

    from server.services.agent_interrupt_user import get_agent_interrupt_module
    agent_interrupt = get_agent_interrupt_module()

    # UnifiedConfig 未声明 agent_interrupt 节，直接读 config.json 原始内容应用
    try:
        cfg_path = Path(__file__).resolve().parent.parent.parent / "config.json"
        with open(cfg_path, "r", encoding="utf-8") as f:
            raw_cfg = _json.load(f)
        if "agent_interrupt" in raw_cfg:
            agent_interrupt.set_config({"agent_interrupt": raw_cfg["agent_interrupt"]})
            logger.info("已加载 agent_interrupt 配置: %s", raw_cfg["agent_interrupt"])
    except Exception as e:
        logger.warning(f"加载 agent_interrupt 配置失败: {e}")


def init_audio_stream_processor(asr_client):
    from server.services.vad_processor import get_audio_stream_processor, apply_parallel_config
    from server.services.agent_interrupt_user import get_agent_interrupt_module

    stream_processor = get_audio_stream_processor()
    stream_processor.set_asr_client(asr_client)

    agent_interrupt = get_agent_interrupt_module()
    stream_processor.set_agent_interrupt(agent_interrupt)

    # 并行 VAD 启动配置（change-id: add-parallel-vad-endpoint-veto）：
    # 网关启动时仅取 services.vad.parallel 子节写入模块级缓存，后续 per-client
    # 实例懒创建时由 VADProcessor.__init__ 自动继承；services.vad 的其他键
    # 不在此处传入（主 VAD 配置仍走既有 set_config 路径）。
    import json as _json
    from pathlib import Path

    try:
        settings_path = Path(__file__).resolve().parent.parent.parent / "config" / "settings.json"
        with open(settings_path, "r", encoding="utf-8") as f:
            raw_settings = _json.load(f)
    except Exception as e:
        logger.warning(f"读取 settings.json 失败，并行 VAD 使用默认配置: {e}")
        return

    services = raw_settings.get("services") if isinstance(raw_settings, dict) else None
    vad_cfg = services.get("vad") if isinstance(services, dict) else None
    parallel_cfg = vad_cfg.get("parallel") if isinstance(vad_cfg, dict) else None
    if not isinstance(parallel_cfg, dict):
        logger.warning("settings.json 缺少 services.vad.parallel 或结构不符，并行 VAD 使用默认配置")
        return
    apply_parallel_config(parallel_cfg)


def register_audio_handlers(
    manager: "WebSocketManager",
    asr_service: "ASRService",
    tts_service: "TTSService",
    effects_dir: str | None = None
):
    """将全部音频（ASR/TTS/情感/音效/双流式）处理器注册到 WebSocket 管理器。"""
    effect_parser = EffectParser(effects_dir)

    async def handle_asr_recognize(websocket, message, client_id):
        request_id = message.get("request_id", "")
        data = message.get("data", {})

        try:
            audio_base64 = data.get("audio")
            language = data.get("language", "auto")

            if not audio_base64:
                await manager.send_message(client_id, create_error(
                    request_id=request_id,
                    action=ASRActions.RECOGNIZE,
                    code="INVALID_REQUEST",
                    message="Missing audio data"
                ))
                return

            audio_data = base64.b64decode(audio_base64)
            result = await asr_service.recognize(audio_data, language)

            await manager.send_message(client_id, create_response(
                request_id=request_id,
                action=ASRActions.RECOGNIZE,
                data=result
            ))

            asr_text = result.get("text", "")
            if asr_text:
                try:
                    from server.services.asr_interrupt import get_asr_interrupt_module
                    # per-client 并发化：使用当前客户端的独立打断模块实例
                    interrupt_module = get_asr_interrupt_module(client_id)
                    if interrupt_module.enabled:
                        # RECOGNIZE 为一次完整话语（final），显式传 is_final=True，
                        # 保持写回真实上下文；与 live 流式 partial 的 is_final 门控去重兼容。
                        await interrupt_module.on_asr_result(asr_text, is_final=True)
                except Exception as e:
                    logger.error(f"ASR interrupt check error: {e}")
        except Exception as e:
            logger.error(f"ASR recognize error: {e}")
            await manager.send_message(client_id, create_error(
                request_id=request_id,
                action=ASRActions.RECOGNIZE,
                code="ASR_ERROR",
                message=str(e)
            ))

    async def handle_tts_synthesize(websocket, message, client_id):
        request_id = message.get("request_id", "")
        data = message.get("data", {})

        # E2: 临时参考音频文件必须无条件清理——旧实现仅成功路径 unlink，
        # synthesize 抛异常时残留 .wav。统一在函数级 finally 清理。
        _tmp_ref_audio: Optional[str] = None

        try:
            text = data.get("text", "")
            ref_audio_base64 = data.get("ref_audio")
            ref_text = data.get("ref_text", "")
            # Qwen3 统一编排：参考音频资产 ID（ref_ 前缀）与多参考音频列表
            ref_asset_id = data.get("ref_asset_id")
            refs = data.get("refs")

            if not text:
                await manager.send_message(client_id, create_error(
                    request_id=request_id,
                    action=TTSActions.SYNTHESIZE,
                    code="INVALID_REQUEST",
                    message="Missing text"
                ))
                return

            kwargs = {}
            if ref_asset_id:
                kwargs["ref_asset_id"] = ref_asset_id
            if refs:
                kwargs["refs"] = refs if isinstance(refs, list) else [refs]
            if ref_audio_base64:
                import tempfile
                import os
                audio_data = base64.b64decode(ref_audio_base64)
                with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
                    f.write(audio_data)
                    _tmp_ref_audio = f.name
                    kwargs["ref_audio_path"] = _tmp_ref_audio
                if ref_text:
                    kwargs["ref_text"] = ref_text

            audio_bytes = await tts_service.synthesize(text, **kwargs)

            audio_base64 = base64.b64encode(audio_bytes).decode("utf-8")

            await manager.send_message(client_id, create_response(
                request_id=request_id,
                action=TTSActions.SYNTHESIZE,
                data={
                    "audio_data": audio_base64,
                    "format": "wav"
                }
            ))
        except Exception as e:
            logger.error(f"TTS synthesize error: {e}")
            await manager.send_message(client_id, create_error(
                request_id=request_id,
                action=TTSActions.SYNTHESIZE,
                code="TTS_ERROR",
                message=str(e)
            ))
        finally:
            if _tmp_ref_audio is not None:
                try:
                    os.unlink(_tmp_ref_audio)
                except Exception:
                    pass

    async def handle_tts_synthesize_stream(websocket, message, client_id):
        request_id = message.get("request_id", "")
        data = message.get("data", {})

        try:
            text = data.get("text", "")
            ref_audio_base64 = data.get("ref_audio")
            ref_text = data.get("ref_text", "")
            emotion_enabled = data.get("emotion_enabled", False)
            effects_enabled = data.get("effects_enabled", False)
            # Qwen3 统一编排：参考音频资产 ID（ref_ 前缀）与多参考音频列表
            ref_asset_id = data.get("ref_asset_id")
            refs = data.get("refs")

            if not text:
                await manager.send_message(client_id, create_error(
                    request_id=request_id,
                    action=TTSActions.SYNTHESIZE_STREAM,
                    code="INVALID_REQUEST",
                    message="Missing text"
                ))
                return

            kwargs = {}
            if ref_asset_id:
                kwargs["ref_asset_id"] = ref_asset_id
            if refs:
                kwargs["refs"] = refs if isinstance(refs, list) else [refs]
            temp_file = None
            if ref_audio_base64:
                import tempfile
                import os
                audio_data = base64.b64decode(ref_audio_base64)
                with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
                    f.write(audio_data)
                    temp_file = f.name
                    kwargs["ref_audio_path"] = temp_file
                if ref_text:
                    kwargs["ref_text"] = ref_text

            chunk_index = 0
            await set_tts_playing(client_id, True)

            try:
                if emotion_enabled or effects_enabled:
                    async for chunk in tts_service.synthesize_stream_with_emotions(text, **kwargs):
                        audio_base64 = None
                        if chunk.get("audio_data"):
                            audio_base64 = base64.b64encode(chunk["audio_data"]).decode("utf-8")

                        stream_msg = create_stream(
                            request_id=request_id,
                            action=TTSActions.SYNTHESIZE_STREAM,
                            chunk_index=chunk_index,
                            data={
                                "text_segment": chunk.get("text_segment", ""),
                                "audio_data": audio_base64,
                                "emotion": chunk.get("emotion"),
                                "is_effect": chunk.get("is_effect", False),
                                "effect_name": chunk.get("effect_name")
                            },
                            is_final=chunk.get("is_final", False)
                        )

                        await manager.send_message(client_id, stream_msg)
                        chunk_index += 1
                else:
                    async for chunk in tts_service.synthesize_stream(text, **kwargs):
                        audio_base64 = None
                        if chunk.get("audio_data"):
                            audio_base64 = base64.b64encode(chunk["audio_data"]).decode("utf-8")

                        stream_msg = create_stream(
                            request_id=request_id,
                            action=TTSActions.SYNTHESIZE_STREAM,
                            chunk_index=chunk_index,
                            data={
                                "text_segment": chunk.get("text_segment", ""),
                                "audio_data": audio_base64
                            },
                            is_final=chunk.get("is_final", False)
                        )

                        await manager.send_message(client_id, stream_msg)
                        chunk_index += 1
            except Exception as e:
                logger.error(f"TTS stream error: {e}")
                await manager.send_message(client_id, create_error(
                    request_id=request_id,
                    action=TTSActions.SYNTHESIZE_STREAM,
                    code="TTS_ERROR",
                    message=str(e)
                ))
            finally:
                try:
                    await set_tts_playing(client_id, False)
                except Exception as reset_error:
                    logger.error(f"重置 TTS 播放状态失败：{reset_error}")

                if temp_file:
                    try:
                        os.unlink(temp_file)
                    except Exception as cleanup_error:
                        logger.warning(f"清理临时文件失败：{cleanup_error}")

        except Exception as e:
            logger.error(f"TTS synthesize error: {e}")
            try:
                await set_tts_playing(client_id, False)
            except Exception as reset_error:
                logger.error(f"重置 TTS 播放状态失败：{reset_error}")

            # 兼容路径：temp_file 创建后、进入内层 try/finally 前（如 set_tts_playing）
            # 抛错会跳到这里；此处兜底清理，避免临时参考音频文件泄漏。
            if temp_file:
                try:
                    os.unlink(temp_file)
                except Exception as cleanup_error:
                    logger.warning(f"清理临时文件失败：{cleanup_error}")

            await manager.send_message(client_id, create_error(
                request_id=request_id,
                action=TTSActions.SYNTHESIZE_STREAM,
                code="TTS_ERROR",
                message=str(e)
            ))

    async def handle_emotions_list(websocket, message, client_id):
        request_id = message.get("request_id", "")

        try:
            emotions = get_supported_emotions()
            await manager.send_message(client_id, create_response(
                request_id=request_id,
                action=EmotionActions.LIST,
                data={"emotions": emotions}
            ))
        except Exception as e:
            logger.error(f"Emotions list error: {e}")
            await manager.send_message(client_id, create_error(
                request_id=request_id,
                action=EmotionActions.LIST,
                code="EMOTION_ERROR",
                message=str(e)
            ))

    async def handle_emotions_parse(websocket, message, client_id):
        request_id = message.get("request_id", "")
        data = message.get("data", {})

        try:
            text = data.get("text", "")

            if not text:
                await manager.send_message(client_id, create_error(
                    request_id=request_id,
                    action=EmotionActions.PARSE,
                    code="INVALID_REQUEST",
                    message="Missing text"
                ))
                return

            segments = extract_emotions_with_text(text)
            await manager.send_message(client_id, create_response(
                request_id=request_id,
                action=EmotionActions.PARSE,
                data={"segments": segments}
            ))
        except Exception as e:
            logger.error(f"Emotions parse error: {e}")
            await manager.send_message(client_id, create_error(
                request_id=request_id,
                action=EmotionActions.PARSE,
                code="EMOTION_ERROR",
                message=str(e)
            ))

    async def handle_effects_list(websocket, message, client_id):
        request_id = message.get("request_id", "")

        try:
            effects = effect_parser.get_available_effects()
            await manager.send_message(client_id, create_response(
                request_id=request_id,
                action=EffectActions.LIST,
                data={"effects": effects}
            ))
        except Exception as e:
            logger.error(f"Effects list error: {e}")
            await manager.send_message(client_id, create_error(
                request_id=request_id,
                action=EffectActions.LIST,
                code="EFFECT_ERROR",
                message=str(e)
            ))

    async def handle_effects_parse(websocket, message, client_id):
        request_id = message.get("request_id", "")
        data = message.get("data", {})

        try:
            text = data.get("text", "")

            if not text:
                await manager.send_message(client_id, create_error(
                    request_id=request_id,
                    action=EffectActions.PARSE,
                    code="INVALID_REQUEST",
                    message="Missing text"
                ))
                return

            segments = effect_parser.parse_text_with_effects(text)
            await manager.send_message(client_id, create_response(
                request_id=request_id,
                action=EffectActions.PARSE,
                data={"segments": segments}
            ))
        except Exception as e:
            logger.error(f"Effects parse error: {e}")
            await manager.send_message(client_id, create_error(
                request_id=request_id,
                action=EffectActions.PARSE,
                code="EFFECT_ERROR",
                message=str(e)
            ))

    async def handle_asr_stream(websocket, message, client_id):
        request_id = message.get("request_id", "")
        data = message.get("data", {})

        try:
            # per-client 并发化：按 client_id 取独立处理器实例
            stream_processor = ensure_stream_processor_configured(client_id)

            audio_base64 = data.get("audio")
            reset = data.get("reset", False)

            if reset:
                stream_processor.reset()
                await manager.send_message(client_id, create_response(
                    request_id=request_id,
                    action=ASRActions.STATUS,
                    data={"status": "reset"}
                ))
                return

            if not audio_base64:
                # 静默返回改为明确错误，前端可区分"无音频数据"与"处理成功"
                await manager.send_message(client_id, create_error(
                    request_id=request_id,
                    action=ASRActions.STREAM,
                    code="INVALID_REQUEST",
                    message="Missing audio data"
                ))
                return

            audio_data = base64.b64decode(audio_base64)

            result = await stream_processor.process_audio_chunk(audio_data)

            vad_result = result.get("vad", {})
            asr_result = result.get("asr")

            if vad_result.get("state_changed"):
                status = "speech_start" if vad_result["is_speaking"] else "speech_end"
                await manager.send_message(client_id, {
                    "type": "vad_status",
                    "data": {
                        "status": status,
                        "speech_duration_ms": vad_result.get("speech_duration_ms", 0)
                    }
                })

            if asr_result:
                result_data = {
                    "text": asr_result.get("text", ""),
                    "is_final": not vad_result.get("is_speaking", False),
                }
                # 声纹：仅注册命中时附上 4 字段（未注册伪名 spk_N 绝不外发）
                _reg_speaker = _registered_speaker_from(asr_result)
                if _reg_speaker:
                    result_data["speaker_id"] = _reg_speaker
                    result_data["speaker_name"] = _reg_speaker
                    result_data["speaker_registered"] = True
                    result_data["speaker_conf"] = asr_result.get("speaker_conf", 0.0)
                    _latest_speaker_by_client[client_id] = _reg_speaker
                # 说话人标签外发（Task）：pending 态"识别中"随正文外发（与 speaker 并存）；
                # spk 补充消息（text 空、非 final、speaker_status ready 且 speaker_id 非空）
                # 单独推 voice.speaker 事件，把前端临时标签更新为实际说话人。
                _speaker_label = _speaker_label_from(asr_result)
                if _speaker_label and asr_result.get("text"):
                    result_data["speaker_label"] = _speaker_label
                if (
                    not asr_result.get("text")
                    and not asr_result.get("is_final", True)
                    and asr_result.get("speaker_status") == "ready"
                    and asr_result.get("speaker_id")
                ):
                    await manager.send_message(client_id, {
                        "type": "voice.speaker",
                        "data": {
                            "speaker_status": "ready",
                            "speaker_id": asr_result.get("speaker_id"),
                            "speaker_name": asr_result.get("speaker_name", ""),
                            "speaker_registered": asr_result.get("speaker_registered", False),
                            "speaker_conf": asr_result.get("speaker_conf", 0.0),
                        },
                    })
                await manager.send_message(client_id, create_response(
                    request_id=request_id,
                    action=ASRActions.RESULT,
                    data=result_data,
                ))

            await manager.send_message(client_id, {
                "type": "vad_frame",
                "data": {
                    "is_speaking": vad_result.get("is_speaking", False),
                    "speech_probability": vad_result.get("speech_probability", 0),
                    "speech_duration_ms": vad_result.get("speech_duration_ms", 0)
                }
            })

        except Exception as e:
            logger.error(f"ASR stream error: {e}")
            await manager.send_message(client_id, create_error(
                request_id=request_id,
                action=ASRActions.STREAM,
                code="ASR_STREAM_ERROR",
                message=str(e)
            ))

    async def _maybe_agent_interrupt(session, asr_result):
        """非阻塞"AI 打断人"判定：命中后停当前 TTS 并播插话回应。

        内部判定（agent_interrupt_user.on_asr_partial_result）可能调用 LLM（~8s），
        因此必须由调用方以 create_task 异步发起，绝不阻塞音频帧处理。

        B3 在途防护：判定为 fire-and-forget（每帧 ASR 文本都可触发一次），若无
        并发护栏，判定堆积时会并发占用多个 LLM 判定槽。此处加会话级在途标记：
        已有判定在途时新触发直接丢弃（非阻塞、不排队），保证每时刻最多 1 个判定。

        首包窗口护栏（2026-09-26 修复 4）：主回复首包未送出前不发起判定——判定
        请求（~450 tokens prefill）会与主回复 decode 交错抢占，P7 插桩实测使
        "首段补全/派发差"从 9~32ms 涨到 216~339ms（每轮 5~7 次判定，首次多落
        在首包窗口内）。窗口结束（首块送出）即恢复判定。
        """
        if getattr(session, "_tts_first_chunk_pending", False):
            return
        if session._interrupt_judging:
            return
        session._interrupt_judging = True
        try:
            from server.services.agent_interrupt_user import get_agent_interrupt_module
            agent_interrupt = get_agent_interrupt_module(session.client_id)
            text = (asr_result.get("text") or "").strip()
            if not text:
                return
            res = await agent_interrupt.on_asr_partial_result(
                text,
                is_final=bool(asr_result.get("is_final", False)),
            )
            decision = (res.get("decision") or "").strip().upper()
            _note_agent_decision(session, decision, text)
            # SILENT：说完不回复 → 写入历史（仅 user）并保留 ASR 上下文
            if (
                decision == "SILENT"
                and asr_result.get("is_final", False)
                and not session._has_triggered_this_utterance
            ):
                await session.record_silent_turn(text)
            # 【标签解耦】路由决策收敛到 route_agent_interrupt_result：
            # should_interrupt（真打断）→ interrupt_and_reply；
            # should_reply（Feature B 回复）→ ensure_reply 回复兜底（不打断）。
            await route_agent_interrupt_result(session, res)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"AI 插话判定错误: {e}")
        finally:
            session._interrupt_judging = False

    async def handle_voice_dual_stream(websocket, message, client_id):
        """双流式语音 handler：编排 ASR → LLM → TTS 全链路流水线

        消息协议（前端 → 后端，均使用 voice.dual_stream action）：
        - init: {"data": {"init": true, "agent_id": "default", "ref_audio_path": "...", "ref_text": "..."}}
        - audio: {"data": {"audio": "<base64>"}}
        - end:   {"data": {"end": true}}

        消息协议（后端 → 前端）：
        - voice.partial: ASR Partial 识别文本（实时显示）
        - voice.prefill_started: LLM Prefill 已启动信号
        - voice.tts_chunk: TTS 音频块（流式推送）
        - vad_status / vad_frame: VAD 状态（与半双工模式一致）
        """
        request_id = message.get("request_id", "")
        data = message.get("data", {})

        # ---- 初始化会话 ----
        if data.get("init"):
            # 清理同 client_id 的旧会话（避免资源泄漏）
            old_session = _dual_stream_sessions.pop(client_id, None)
            if old_session:
                await old_session.finish()

            # 清理孤儿会话：WS 已断开但 session 仍在的会话
            # 场景：测试脚本每轮用新 WS 连接（新 client_id），上一轮 session 不会主动清理。
            # 若不清理，旧 session 的 _run_pipeline 仍会运行并向已断开的 client_id 发送 TTS chunk，
            # 产生大量 "[DIAG-SEND] connection is None" 警告日志，干扰诊断。
            stale_ids = [
                cid for cid in list(_dual_stream_sessions.keys())
                if cid != client_id and cid not in manager.connections
            ]
            for cid in stale_ids:
                stale = _dual_stream_sessions.pop(cid, None)
                if stale:
                    try:
                        await stale.finish()
                        logger.info(f"清理孤儿会话: client_id={cid}")
                    except Exception as e:
                        logger.warning(f"清理孤儿会话失败 {cid}: {e}")

            agent_id = data.get("agent_id", "default")
            ref_audio_path = data.get("ref_audio_path")
            ref_text = data.get("ref_text")
            # Qwen3 统一编排：参考音频资产 ID（ref_ 前缀）与多参考音频列表
            ref_asset_id = data.get("ref_asset_id")
            refs = data.get("refs")

            session = DualStreamSession(
                client_id=client_id,
                agent_id=agent_id,
                request_id=request_id,
                manager=manager,
                tts_service=tts_service,
                ref_audio_path=ref_audio_path,
                ref_text=ref_text,
                ref_asset_id=ref_asset_id,
                refs=refs,
            )
            _dual_stream_sessions[client_id] = session

            await manager.send_message(client_id, create_response(
                request_id=request_id,
                action=VoiceActions.DUAL_STREAM,
                data={"status": "initialized", "session_id": session.session_id}
            ))
            return

        # 获取会话
        session = _dual_stream_sessions.get(client_id)
        if not session:
            await manager.send_message(client_id, create_error(
                request_id=request_id,
                action=VoiceActions.DUAL_STREAM,
                code="SESSION_NOT_FOUND",
                message="双流式会话未初始化，请先发送 init 信号"
            ))
            return

        # ---- 结束会话 ----
        if data.get("end"):
            _dual_stream_sessions.pop(client_id, None)
            await session.finish()
            await manager.send_message(client_id, create_response(
                request_id=request_id,
                action=VoiceActions.DUAL_STREAM,
                data={"status": "ended"}
            ))
            return

        # ---- 处理音频帧 ----
        audio_base64 = data.get("audio")
        if not audio_base64:
            # 静默返回改为明确错误，前端可区分"无音频数据"与"处理成功"
            await manager.send_message(client_id, create_error(
                request_id=request_id,
                action=VoiceActions.DUAL_STREAM,
                code="INVALID_REQUEST",
                message="Missing audio data"
            ))
            return

        try:
            audio_data = base64.b64decode(audio_base64)

            # per-client 并发化：按 client_id 取独立处理器实例
            stream_processor = ensure_stream_processor_configured(client_id)

            # 诊断计时：定位 WS 端到端延迟瓶颈（DEBUG 模式才计时，热路径不产生开销）
            _diag_enabled = logger.isEnabledFor(logging.DEBUG)
            if _diag_enabled:
                import time as _diag_time
                _t0 = _diag_time.monotonic()

            # 复用现有 AudioStreamProcessor 进行 VAD + ASR 处理
            # 不设置 on_partial_result 回调，避免单例跨客户端干扰
            # 直接从返回值中检查 asr_result 判断是否为 Partial
            # skip_interrupt=True：vad_processor 内部的 agent_interrupt 判定不触发，
            # 由下方 handler 层 _maybe_agent_interrupt 统一接管（可捕获当前 session，
            # 且用非阻塞 create_task，避免主 LLM 判定阻塞帧处理）
            # parallel_vad=True：仅全双工启用并行 VAD 一致判停（半双工/live 保持默认 False）
            result = await stream_processor.process_audio_chunk(
                audio_data, skip_interrupt=True, always_send=True, parallel_vad=True,
                preserve_asr_context=session.should_preserve_asr_context(),
            )

            if _diag_enabled:
                _t1 = _diag_time.monotonic()
                logger.debug("[DIAG] process_audio_chunk took %.1fms, vad_state_changed=%s, has_asr=%s", (_t1-_t0)*1000, result.get('vad',{}).get('state_changed'), result.get('asr') is not None)

            vad_result = result.get("vad", {})
            asr_result = result.get("asr")

            # 每帧刷新 VAD 证据供停判拦截（须在 state_changed 处理之前）
            session.update_vad_evidence(vad_result)

            # 模块级记录最近注册说话人，供会议等外部模块查询（Task 7.2）
            _reg_speaker = _registered_speaker_from(asr_result)
            if _reg_speaker:
                _latest_speaker_by_client[client_id] = _reg_speaker

            # 说话人标签外发（Task）：spk 补充消息（text 空、is_final=False、
            # speaker_status ready 且 speaker_id 非空）不携带正文，单独推一条
            # voice.speaker 事件，用于把前端 pending 态"识别中"更新为实际说话人。
            # 普通 partial/final（text 非空）不额外推：speaker 随正文外发即可。
            if (
                asr_result
                and not asr_result.get("text")
                and not asr_result.get("is_final", True)
                and asr_result.get("speaker_status") == "ready"
                and asr_result.get("speaker_id")
            ):
                await manager.send_message(client_id, {
                    "type": "voice.speaker",
                    "data": {
                        "speaker_status": "ready",
                        "speaker_id": asr_result.get("speaker_id"),
                        "speaker_name": asr_result.get("speaker_name", ""),
                        "speaker_registered": asr_result.get("speaker_registered", False),
                        "speaker_conf": asr_result.get("speaker_conf", 0.0),
                    },
                })

            # VAD 状态变化处理
            if vad_result.get("state_changed"):
                if vad_result["is_speaking"]:
                    # 用户开始说话 → 全双工打断触发点
                    # 用户开口即停止 TTS，省去等待 ASR 识别的 ~200ms
                    await session.on_vad_speech_start()
                    # 通知插话判定模块：用户开始说话（用于正确计算说话时长）
                    # per-client 并发化：使用当前 client_id 的独立模块实例
                    try:
                        from server.services.agent_interrupt_user import get_agent_interrupt_module
                        get_agent_interrupt_module(client_id).on_user_speech_start()
                    except Exception:
                        pass
                else:
                    # 用户说话结束 → VAD 兜底修正 Final 文本
                    # 不重启已由 Partial 启动的 LLM 流程
                    await session.on_vad_speech_end(asr_result)
                    # 通知插话判定模块：用户结束说话
                    # per-client 并发化：使用当前 client_id 的独立模块实例
                    try:
                        from server.services.agent_interrupt_user import get_agent_interrupt_module
                        get_agent_interrupt_module(client_id).on_user_speech_end()
                    except Exception:
                        pass

                # 发送 VAD 状态给前端（与半双工模式格式一致，保持兼容）
                status = "speech_start" if vad_result["is_speaking"] else "speech_end"
                await manager.send_message(client_id, {
                    "type": "vad_status",
                    "data": {
                        "status": status,
                        "speech_duration_ms": vad_result.get("speech_duration_ms", 0)
                    }
                })

            # ASR Partial Result 主驱动：立即触发 LLM Speculative Prefill
            # is_final=False 即为 Partial，不等 VAD on_end，省下 ~500ms
            if asr_result and not asr_result.get("is_final", True):
                await session.on_partial_result(asr_result)
            # ASR Final Result 兜底：短语音（VAD 段 < partial 阈值）全程无 partial，
            # final 是唯一触发机会；已触发时仅修正上下文文本（详见 on_final_result）。
            # 透传当前 VAD 状态：final 迟到且用户已开说下一句时仅合并 pending 不触发
            elif asr_result and asr_result.get("is_final"):
                await session.on_final_result(
                    asr_result,
                    is_speaking=vad_result.get("is_speaking", False),
                )

            # "AI 打断人"：任何时刻，只要 ASR 产出有效文本，就用非阻塞协程判定
            # 是否要插话。判定内部有说话时长(1s)+冷却(3s)保护，频率受限；
            # 命中后停当前 TTS 并播插话回应（主 LLM 模式带 reply_content）。
            # 非阻塞 create_task：判定内部会调 LLM（可能 ~8s），绝不阻塞帧处理。
            if asr_result and asr_result.get("text"):
                session._track_background_task(
                    asyncio.create_task(_maybe_agent_interrupt(session, asr_result))
                )

            # 发送 VAD 帧状态给前端（与半双工模式格式一致）
            await manager.send_message(client_id, {
                "type": "vad_frame",
                "data": {
                    "is_speaking": vad_result.get("is_speaking", False),
                    "speech_probability": vad_result.get("speech_probability", 0),
                    "speech_duration_ms": vad_result.get("speech_duration_ms", 0)
                }
            })

        except Exception as e:
            logger.error(f"双流式音频处理错误: {e}", exc_info=True)
            await manager.send_message(client_id, create_error(
                request_id=request_id,
                action=VoiceActions.DUAL_STREAM,
                code="DUAL_STREAM_ERROR",
                message=str(e)
            ))

    manager.register_action_handler(ASRActions.RECOGNIZE, handle_asr_recognize)
    manager.register_action_handler(ASRActions.RECOGNIZE_BASE64, handle_asr_recognize)
    manager.register_action_handler(TTSActions.SYNTHESIZE, handle_tts_synthesize)
    manager.register_action_handler(TTSActions.SYNTHESIZE_STREAM, handle_tts_synthesize_stream)
    manager.register_action_handler(EmotionActions.LIST, handle_emotions_list)
    manager.register_action_handler(EmotionActions.PARSE, handle_emotions_parse)
    manager.register_action_handler(EffectActions.LIST, handle_effects_list)
    manager.register_action_handler(EffectActions.PARSE, handle_effects_parse)
    manager.register_action_handler(ASRActions.STREAM, handle_asr_stream)
    # 统一 action 注册表：全部 action handlers 一律注册到 _action_handlers，
    # gateway/server.py 的 get_handler(action) 与 manager.handle_action_message 均从该表取；
    # 原 register_handler 写入 message_handlers（type 路由），导致 action 永远找不到
    # 详见 .trae/documents/20260718_模块0_WS端到端ASR阻塞修复.md §1.3 根因3
    manager.register_action_handler(VoiceActions.DUAL_STREAM, handle_voice_dual_stream)
