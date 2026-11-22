"""DreamTalkService 接口契约存根。

CX-O DreamTalk 双 LLM 梦境应用门面接口契约（@version 1.0.0）。
定义 6 个端口协议（LLMClient / MemorySource / SessionStore / RandomSource /
Clock / EventSink）、DreamTalkService 的 9 个公开方法、以及 6 个异常类
（DreamTalkError 基类 + 5 个领域异常）。实现必须严格匹配此存根定义的签名，
否则契约测试不通过（rules-3 §二 signature_match）。

设计边界（冻结，不得扩张）：
- 零实现逻辑，仅声明签名；不得 import 任何真实实现模块。
- 返回类型使用前向引用字符串（SessionView / DreamSession / DreamRecall /
  MemoryMaterial 的真实定义位于 server/autonomy/dreamtalk/core/models.py）。
- 会话存储与随机源/时钟均为同步短操作，由服务层放入线程池执行；
  仅 LLM 调用、记忆采集与事件推送为异步。
- 记忆素材只来自 CX-O 记忆系统采集快照；本契约不提供手工素材入参。

错误码映射：
- DREAMTALK_SESSION_NOT_FOUND → SessionNotFound（HTTP 404）
- DREAMTALK_SESSION_ENDED → SessionEnded（HTTP 409）
- DREAMTALK_NO_MEMORY_MATERIAL → NoMemoryMaterial（HTTP 422）
- DREAMTALK_INVALID_MODE → InvalidMode（HTTP 422）
- DREAMTALK_STORE_ERROR → StoreError（HTTP 500）
- DREAMTALK_VALIDATION_ERROR → API 层 HTTP 422（无异常类）
- DREAMTALK_SERVICE_UNAVAILABLE → API 层 HTTP 503（无异常类）
- DREAMTALK_LLM_UNAVAILABLE → 降级离线文本，不抛异常

@see public/schema/dreamtalk.schema.json
@see public/config_template/dreamtalk_config.json
"""

from datetime import datetime
from typing import Any, Dict, List, Mapping, Protocol, Sequence


CONTRACT_VERSION: str = "1.0"


class Message:
    """发送给 LLM 的一条消息（role 为 system / user / assistant）。"""

    role: str
    content: str


class LLMClient(Protocol):
    """异步 LLM 客户端：输入消息序列，返回纯文本。"""

    async def chat(
        self,
        messages: Sequence[Message],
        *,
        temperature: float = ...,
    ) -> str:
        """调用 LLM 生成一次回复。

        Args:
            messages: 消息序列（含 system 提示与梦内回合）
            temperature: 采样温度

        Returns:
            str: 模型输出文本；失败时由适配器降级为确定性离线文本

        Raises:
            Exception: 实现层内部异常由编排层捕获并降级，不向调用方抛出
        """
        ...


class MemorySource(Protocol):
    """记忆源：入睡时解析一次素材快照；梦境回合期间不再访问。"""

    async def collect(self, agent_id: str = ...) -> "MemoryMaterial":
        """采集一次记忆素材快照。

        Args:
            agent_id: agent 标识

        Returns:
            MemoryMaterial: 只读素材快照（记忆碎片 / 孤立实体 / 情绪基调）

        Raises:
            Exception: 采集失败由服务层降级为空快照，不阻断入睡
        """
        ...


class SessionStore(Protocol):
    """会话与回合存储；方法为同步短操作，由服务层放入线程池执行。"""

    def create_session(self, session: "DreamSession") -> None:
        """持久化新建的梦境会话。"""
        ...

    def get_session(self, session_id: str) -> "DreamSession | None":
        """按会话 ID 读取；不存在返回 None。"""
        ...

    def list_sessions(self, agent_id: str = ..., limit: int = ...) -> List["DreamSession"]:
        """按 agent 过滤，按创建时间倒序列出最近会话。"""
        ...

    def append_turn(
        self,
        session_id: str,
        speaker: str,
        content: str,
        flagged: bool = ...,
        created_at: str = ...,
    ) -> "Turn":
        """追加一个回合；seq 在同一会话内单调递增。"""
        ...

    def end_session(
        self,
        session_id: str,
        *,
        title: str,
        summary: str,
        emotion_residue: Mapping[str, float],
        ended_at: str,
    ) -> None:
        """结束会话并写入醒来摘要。

        Raises:
            StoreError: 存储不可用（由实现层适配为领域异常）
        """
        ...

    def get_turns(self, session_id: str) -> List["Turn"]:
        """按 seq 升序读取某会话的全部回合。"""
        ...

    def last_mode(self, agent_id: str = ...) -> "str | None":
        """返回该 agent 最近一场会话的模式；无会话返回 None。"""
        ...

    def update_summary(
        self,
        session_id: str,
        *,
        title: str,
        summary: str,
        emotion_residue: Mapping[str, float],
    ) -> None:
        """仅更新摘要字段（标题 / 余韵 / 情绪残留），不改会话状态。"""
        ...


class RandomSource(Protocol):
    """随机源：模式判定可注入固定值以便测试。"""

    def random(self) -> float:
        """返回 [0, 1) 的随机数。"""
        ...


class Clock(Protocol):
    """时钟：可注入固定时间以便测试。"""

    def now(self) -> datetime:
        """返回当前时间。"""
        ...


class EventSink(Protocol):
    """事件出口：默认空实现；CX-O 装配后接 WebSocket 广播。"""

    async def emit(self, event_type: str, data: Dict[str, Any]) -> None:
        """推送一个梦境事件（dream.session_started / dream.turn_added /
        dream.session_completed）。

        Args:
            event_type: 事件类型
            data: 事件载荷（只含会话状态与回合，不含梦外上下文）
        """
        ...


class DreamTalkService:
    """DreamTalk 应用门面：入睡、共演、插话、醒来与清醒侧读取。"""

    async def start_session(
        self,
        agent_id: str = ...,
        mode: str = ...,
    ) -> "SessionView":
        """创建一场梦境会话。

        记忆素材由注入的 MemorySource 在入睡时采集一次；请求本身不接受素材。

        Args:
            agent_id: agent 标识，默认 default
            mode: auto / memory / wild / dreamless，默认 auto

        Returns:
            SessionView: 会话 + 本场回合（可选醒来摘要）

        Raises:
            NoMemoryMaterial: 显式 memory 模式但采集素材为空（422）
            InvalidMode: 模式不在允许枚举内（422）
            StoreError: 会话存储不可用（500）
        """
        ...

    async def interject(self, session_id: str, content: str) -> "SessionView":
        """醒者插话并推进一轮；内容为空等价于继续做梦。

        Raises:
            SessionNotFound: 会话不存在（404）
            SessionEnded: 会话已结束（409）
        """
        ...

    async def advance(self, session_id: str) -> "SessionView":
        """不插话，直接推进一轮。

        Raises:
            SessionNotFound: 会话不存在（404）
            SessionEnded: 会话已结束（409）
        """
        ...

    async def wake(self, session_id: str) -> "SessionView":
        """主动醒来：结束会话并生成醒来摘要。

        Raises:
            SessionNotFound: 会话不存在（404）
            SessionEnded: 会话已结束（重复醒来，409）
        """
        ...

    async def get_session(self, session_id: str) -> "SessionView":
        """读取梦境档案（会话 + 全部回合）。

        Raises:
            SessionNotFound: 会话不存在（404）
        """
        ...

    async def list_sessions(
        self,
        agent_id: str = ...,
        limit: int = ...,
    ) -> List["DreamSession"]:
        """按 agent 过滤，按创建时间倒序列出最近会话（不含回合）。"""
        ...

    async def get_recall(self, session_id: str) -> "DreamRecall":
        """读取清醒侧摘要（不含回合）。

        Raises:
            SessionNotFound: 会话不存在（404）
            SessionEnded: 会话尚未结束，暂无可读摘要（409）。
                注意：异常名沿用上游命名；本方法仅在「尚未结束」场景抛该异常，
                已结束会话正常返回摘要。
        """
        ...

    async def list_recalls(
        self,
        agent_id: str = ...,
        limit: int = ...,
    ) -> List["DreamRecall"]:
        """按 agent 过滤，列出已结束会话的摘要（不含回合）。"""
        ...

    def get_status(self) -> Dict[str, Any]:
        """返回服务状态（status / enabled / contract_version / 模式权重等），
        供 telemetry 与 /health 消费。"""
        ...


class DreamTalkError(Exception):
    """领域异常基类（HTTP 400）。"""

    status_code: int = 400


class SessionNotFound(DreamTalkError):
    """梦境会话不存在（HTTP 404）。"""

    status_code: int = 404


class SessionEnded(DreamTalkError):
    """梦境会话已结束（HTTP 409）。"""

    status_code: int = 409


class NoMemoryMaterial(DreamTalkError):
    """记忆梦缺少当天记忆素材（HTTP 422）。"""

    status_code: int = 422


class InvalidMode(DreamTalkError):
    """非法的梦境模式（HTTP 422）。"""

    status_code: int = 422


class StoreError(DreamTalkError):
    """梦境会话存储不可用（HTTP 500；CX-O 扩展）。"""

    status_code: int = 500
