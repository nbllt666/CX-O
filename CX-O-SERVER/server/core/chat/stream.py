"""
server/core/chat/stream.py
==========================
CX-O 流式聊天管线（含工具调用循环）。

供 HTTP SSE、action-based WebSocket 和 ACP 自动回复复用。
对外契约：
  - ``ChatStreamState``：聚合状态对象（accumulated_response / tool_calls / ...）
  - ``generate_chat_stream(...)``：异步生成器，逐步产出内容 chunk，
    并把聚合结果写入传入的 ``state``。

设计要点：
  - 与 ``server.handlers.chat`` 的工具调用循环语义一致：内置工具 + 注册表工具，
    工具调用后的二次生成不再注入工具列表。
  - 产出 chunk 格式与 ``server.core.llm.client`` 的 ``stream_chat`` 一致：
    {"type": "content"|"thinking"|"tool_calls"|"error", ...} 或裸 str（兼容）。
"""
from __future__ import annotations

import inspect
import logging
import json
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Mapping, Optional

from server.core.llm.client import STEER_FORBIDDEN_INNER_FIELDS

logger = logging.getLogger(__name__)

# 工具调用最大轮数（防止 LLM 无限循环调用工具）
MAX_TOOL_ROUNDS = 5

#: 四个注入开关缺省值（与 motivation_v2_config.schema.json 逐字段一致：默认全关）
DEFAULT_GRANTS: Dict[str, bool] = {
    "prompt_context": False,
    "tts": False,
    "steer": False,
    "visual_influence": False,
}


@dataclass
class ChatStreamState:
    """流式聊天聚合状态。"""

    accumulated_response: str = ""
    thinking: str = ""
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    chunk_count: int = 0
    llm_rounds: int = 0
    done: bool = False
    error: Optional[str] = None
    #: 当前生成轮编号（与 ``llm_rounds`` 同义，单独暴露给动机 v2 作为 generation_round）
    generation_round: int = 0


# ====================================================================== 动机 v2 轮次编排
def load_motivation_settings() -> Dict[str, Any]:
    """读取 CX-O 侧动机 v2 配置快照（缺省全关；任何异常按关闭降级，绝不阻断聊天）。"""
    try:
        from server.config import get_settings

        autonomy = getattr(get_settings().config, "autonomy", None)
        section = getattr(autonomy, "motivation_v2", None)
        return {
            "enabled": bool(getattr(autonomy, "enabled", False)),
            "auto_start": bool(getattr(autonomy, "auto_start", False)),
            "mode": str(getattr(section, "mode", "shadow")),
            "grants": {
                "prompt_context": bool(getattr(section, "prompt_context_enabled", False)),
                "tts": bool(getattr(section, "tts_enabled", False)),
                "steer": bool(getattr(section, "steer_enabled", False)),
                "visual_influence": bool(
                    getattr(section, "visual_influence_enabled", False)
                ),
            },
            "cx_agent_mapping": dict(getattr(section, "cx_agent_mapping", {}) or {}),
            "cx_s_base_url": str(
                getattr(section, "cx_s_base_url", "http://127.0.0.1:8082")
            ),
        }
    except Exception as exc:  # 配置缺失/损坏一律视为关闭（fail-closed）
        logger.warning("动机 v2 配置读取降级为全部关闭: %s", exc)
        return {
            "enabled": False,
            "auto_start": False,
            "mode": "off",
            "grants": dict(DEFAULT_GRANTS),
            "cx_agent_mapping": {},
            "cx_s_base_url": "",
        }


def steer_request_fields(llm: Any, steer: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """返回需并入 provider 调用的额外参数。

    只有 CX-S provider（``supports_steer=True``）才下发 ``extra_request_fields``；
    非 CX-S provider 返回空字典，请求体保持逐字节不变（INV-T2）。
    """
    if not getattr(llm, "supports_steer", False):
        return {}
    return {"extra_request_fields": {"steer": dict(steer) if steer else None}}


async def _call_maybe_async(func: Any, *args: Any, **kwargs: Any) -> Any:
    """统一调用同步/异步回调：同步调用卸载到 IO 池，避免阻塞事件循环。"""
    if inspect.iscoroutinefunction(func):
        return await func(*args, **kwargs)
    from server.core.utils import run_io

    result = await run_io(func, *args, **kwargs)
    return await result if inspect.isawaitable(result) else result


def _first_binding(response: Any) -> Optional[Mapping[str, Any]]:
    """从 precheck 响应信封里取第一条 binding（形状不符返回 None）。"""
    if not isinstance(response, Mapping):
        return None
    bindings = response.get("bindings")
    if isinstance(bindings, list):
        for item in bindings:
            if isinstance(item, Mapping):
                return item
    if isinstance(response.get("binding"), Mapping):
        return response["binding"]
    return None


def _binding_request_id(binding: Mapping[str, Any]) -> Optional[int]:
    """取 binding 上由 CX-S 预检分配的 ``steer_request_id``（CX-O 不得自造）。"""
    for key in ("steer_request_id", "request_id", "steerRequestId"):
        value = binding.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    steer = binding.get("steer")
    if isinstance(steer, Mapping):
        return _binding_request_id(steer)
    return None


def _compose_steer(
    source: Mapping[str, Any], *, request_id: int, agent_id: Optional[int]
) -> Dict[str, Any]:
    """把预检/绑定结果组装成可直接下发的 ``steer`` 体（系数类字段全部剔除）。"""
    raw = source.get("steer") if isinstance(source, Mapping) else None
    body: Dict[str, Any] = {}
    if isinstance(raw, Mapping):
        body = {key: value for key, value in raw.items() if key not in STEER_FORBIDDEN_INNER_FIELDS}
    body["enabled"] = True
    body["request_id"] = int(request_id)
    if agent_id:
        body["agent_id"] = int(agent_id)
    body.setdefault("layers", [])
    return body


@dataclass
class SteerContext:
    """一次 turn 的动机注入上下文（每轮新 ``steer_request_id``，工具结果推进 ``state_version``）。

    语义与 ``contracts/design/t11_provider_entry.md`` §3.2 R1~R8 对齐：

    * R1 每轮调用 :meth:`round` 都向 CX-S 预检申请**新** ``steer_request_id``；
    * R2 工具结果先经 :meth:`on_tool_results` 发布观测并推进 ``state_version``，再预检；
    * R3 同 turn 复用 ``intent_id`` lineage 与 execution hash，但重新仲裁并递增
      ``intent_version``，binding 每轮新签发；
    * R6 预检/仲裁未就绪或失败一律 ``steer=None`` 且照常生成（不阻断聊天）。

    ``state_version`` / ``episode`` / ``needs`` / ``intent`` 由上游状态层（T12）注入；
    未接线时保持缺省，policy 按"证据不足"降级为不出站（``steer=None``）。
    """

    agent_id: str = ""
    session_id: str = ""
    turn_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    entry: Optional[str] = None
    policy: Any = None
    client: Any = None
    event_sink: Any = None
    config: Dict[str, Any] = field(default_factory=dict)
    episode: Optional[Dict[str, Any]] = None
    needs: Any = None
    control: Optional[Dict[str, Any]] = None
    intent: Optional[Dict[str, Any]] = None
    capabilities: Dict[str, Any] = field(default_factory=dict)
    state_version: int = 0
    generation_round: int = 0
    intent_version: int = 0
    execution_hash: Optional[str] = None
    prompt_state: Optional[Dict[str, Any]] = None
    last_steer: Optional[Dict[str, Any]] = None
    request_ids: List[int] = field(default_factory=list)
    binding_ids: List[str] = field(default_factory=list)
    audit: List[Dict[str, Any]] = field(default_factory=list)

    # ---------------------------------------------------------------- 档位/仲裁
    def effective_mode(self) -> tuple[str, str]:
        """求交后的 ``(effective_mode, cause)``（异常按关闭降级）。"""
        try:
            from server.autonomy.core.affect.policy import resolve_effective_mode

            mode, cause, _forced = resolve_effective_mode(
                bool(self.config.get("enabled", False)),
                bool(self.config.get("auto_start", False)),
                str(self.config.get("mode", "off")),
            )
            return mode, cause
        except Exception as exc:  # 配置非法/依赖缺失 → 关闭
            self.audit.append({"event": "mode_resolve_failed", "error": str(exc)})
            return "off", "enabled_false"

    def _intent_snapshot(self) -> Optional[Dict[str, Any]]:
        """本轮仲裁用的 intent 快照：复用 lineage 与 execution hash，仅递增版本。"""
        if not self.intent:
            return None
        snapshot = dict(self.intent)
        snapshot["intent_version"] = self.intent_version
        if self.execution_hash:
            snapshot.setdefault("candidate_execution_hash", self.execution_hash)
        return snapshot

    def _shared_policy(self) -> Any:
        if self.policy is not None:
            return self.policy
        from server.autonomy.core.affect.policy import AffectPolicy

        return AffectPolicy()

    def _shared_client(self) -> Any:
        if self.client is not None:
            return self.client
        from server.autonomy.core.affect.client import AffectClient

        return AffectClient(base_url=str(self.config.get("cx_s_base_url") or "") or "http://127.0.0.1:8082")

    def _arbitrate(self, generation_round: int) -> Optional[Dict[str, Any]]:
        """调用 T8 仲裁（纯函数），异常一律降级为不出站。"""
        mode, cause = self.effective_mode()
        try:
            return self._shared_policy().arbitrate(
                agent_id=self.agent_id,
                session_id=self.session_id,
                turn_id=self.turn_id,
                generation_round=int(generation_round),
                state_version=int(self.state_version),
                episode=self.episode,
                effective_mode=mode,
                mode_cause=cause,
                grants=dict(self.config.get("grants") or {}),
                intent=self._intent_snapshot(),
                needs=self.needs,
                control=self.control or {},
                capabilities=self.capabilities,
                cx_agent_mapping=dict(self.config.get("cx_agent_mapping") or {}),
                entry=self.entry,
            )
        except Exception as exc:
            self.audit.append(
                {"event": "arbitrate_failed", "error": str(exc), "generation_round": generation_round}
            )
            return None

    # ---------------------------------------------------------------- 生命周期
    async def prepare(self) -> Optional[Dict[str, Any]]:
        """turn 开始时的仲裁：产出提示词注入所需状态（shadow/observe/off 返回 None）。"""
        mode, _cause = self.effective_mode()
        if mode != "enabled":
            return None
        decision = self._arbitrate(self.generation_round or 1)
        if not decision or decision.get("delivery") != "sent":
            return None
        patch = decision.get("prompt_patch")
        if not isinstance(patch, Mapping):
            return None
        grants = dict(self.config.get("grants") or {})
        self.prompt_state = {
            "effective_mode": mode,
            "prompt_context": bool(grants.get("prompt_context", False)),
            "emotion": dict(patch.get("affect") or {}),
            "needs": list(patch.get("needs") or []),
            "reason": decision.get("reason_code") or "ok",
        }
        return self.prompt_state

    async def round(self, round_index: int, messages: Optional[List[Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
        """为第 ``round_index`` 次真实生成申请当轮 ``steer``（失败/未就绪返回 None）。"""
        self.generation_round = int(round_index)
        # R3：execution hash 可复用，intent_version 必须每轮递增
        self.intent_version += 1
        decision = self._arbitrate(self.generation_round)
        if not decision or decision.get("delivery") != "sent":
            self.last_steer = None
            return None
        request = decision.get("precheck_request")
        if not isinstance(request, Mapping):
            self.last_steer = None
            return None
        steer = await self._precheck_and_bind(request)
        self.last_steer = steer
        return steer

    async def _precheck_and_bind(self, request: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """向 CX-S 预检申请新 ``steer_request_id`` 并提交 binding（R1/R5/R6）。"""
        try:
            client = self._shared_client()
        except Exception as exc:
            self.audit.append({"event": "affect_client_unavailable", "error": str(exc)})
            return None
        key = f"{self.turn_id}:{self.generation_round}"
        try:
            response = await _call_maybe_async(client.precheck, dict(request), request_key=key)
        except Exception as exc:
            # R6：预检失败 → 当轮 steer=null，照常生成
            self.audit.append(
                {"event": "precheck_failed", "error": str(exc), "generation_round": self.generation_round}
            )
            return None
        binding = _first_binding(response)
        if binding is None:
            self.audit.append({"event": "precheck_empty_binding", "generation_round": self.generation_round})
            return None
        request_id = _binding_request_id(binding)
        if request_id is None:
            # FR-9：steer_request_id 只能由 CX-S 预检分配，CX-O 不得自造
            self.audit.append({"event": "precheck_request_id_missing", "generation_round": self.generation_round})
            return None
        self.request_ids.append(request_id)
        try:
            issued = await _call_maybe_async(client.bind, dict(binding), request_key=f"{key}:bind")
        except Exception as exc:
            # R5：未 committed 的 binding 不得作为注入依据
            self.audit.append(
                {"event": "bind_failed", "error": str(exc), "steer_request_id": request_id}
            )
            return None
        source = issued if isinstance(issued, Mapping) else binding
        agent_id = (self.config.get("cx_agent_mapping") or {}).get(self.agent_id)
        steer = _compose_steer(
            source,
            request_id=request_id,
            agent_id=agent_id if isinstance(agent_id, int) and not isinstance(agent_id, bool) else None,
        )
        self.binding_ids.append(str(source.get("binding_id") or binding.get("binding_id") or ""))
        self.audit.append(
            {
                "event": "steer_bound",
                "steer_request_id": request_id,
                "generation_round": self.generation_round,
                "state_version": self.state_version,
            }
        )
        return steer

    async def on_tool_results(self, results: Optional[List[Any]] = None) -> int:
        """工具结果作为新观测发布并推进 ``state_version``（R2），返回新版本号。"""
        self.state_version += 1
        event = {
            "type": "observation.tool_result",
            "agent_id": self.agent_id,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "generation_round": self.generation_round,
            "state_version": self.state_version,
            "results": list(results or ()),
        }
        self.audit.append(
            {"event": "tool_result_observation", "state_version": self.state_version}
        )
        if self.event_sink is not None:
            try:
                await _call_maybe_async(self.event_sink, event)
            except Exception as exc:  # 事件发布失败不影响主链路
                self.audit.append({"event": "event_sink_failed", "error": str(exc)})
        return self.state_version


def create_steer_context(
    *,
    agent_id: str = "",
    session_id: str = "",
    entry: Optional[str] = None,
    settings: Optional[Dict[str, Any]] = None,
    policy: Any = None,
    client: Any = None,
    event_sink: Any = None,
    snapshot: Optional[Mapping[str, Any]] = None,
) -> SteerContext:
    """为一次用户可见生成构造 :class:`SteerContext`（配置缺省全关，零侵入）。

    Args:
        agent_id / session_id: 调用上下文（仲裁与 lineage 定位）。
        entry: 入口台账编号（``"E01"`` 等）；命中排除清单时 T8 拒绝注入。
        settings: 动机 v2 配置快照；缺省从 ``server.config`` 读取。
        policy / client: T8 仲裁与 CX-S 客户端替身（单测注入）。
        event_sink: 观测事件发布回调（``await sink(event)`` 或同步函数）。
        snapshot: 状态层快照（``state_version`` / ``episode`` / ``needs`` /
            ``intent`` / ``control`` / ``capabilities``），由 T12 状态层注入。
    """
    cfg = dict(settings or load_motivation_settings())
    context = SteerContext(
        agent_id=agent_id,
        session_id=session_id,
        entry=entry,
        policy=policy,
        client=client,
        event_sink=event_sink,
        config=cfg,
    )
    data = dict(snapshot or {})
    context.state_version = int(data.get("state_version") or 0)
    context.episode = data.get("episode")
    context.needs = data.get("needs")
    context.control = data.get("control")
    context.intent = data.get("intent")
    context.capabilities = dict(data.get("capabilities") or {})
    context.execution_hash = data.get("execution_hash")
    return context


async def generate_chat_stream(
    llm: Any,
    messages: List[Dict[str, Any]],
    agent_config: Dict[str, Any],
    tools: Optional[List[Dict[str, Any]]] = None,
    session_id: Optional[str] = None,
    state: Optional[ChatStreamState] = None,
    is_background: bool = False,
    max_tool_rounds: int = MAX_TOOL_ROUNDS,
    emit_events: bool = False,
    steer_ctx: Optional[SteerContext] = None,
) -> AsyncIterator[Dict[str, Any]]:
    """流式聊天管线（含工具调用循环），逐步产出内容 chunk。

    参数语义与 ``server.handlers.chat`` 的流式聊天一致：
      - ``llm``：具备 ``stream_chat`` 的客户端（如 OllamaClient）。
      - ``messages``：可变列表，工具调用结果会就地追加。
      - ``agent_config``：含 temperature / max_tokens。
      - ``tools``：首轮注入的工具列表；工具调用后的二次生成不再注入。
      - ``state``：聚合状态（缺省自建），调用后可读取 accumulated_response / tool_calls。
      - ``session_id``：保留参数，供调用方标记会话（本实现不依赖）。
      - ``is_background``：后台场景异常不打印堆栈。
      - ``emit_events``：HTTP 适配启用时额外产出 thinking/tool_call/tool_start/tool_result。
      - ``steer_ctx``：动机 v2 轮次上下文；缺省时行为逐字节不变。
    """
    state = state or ChatStreamState()
    temperature = agent_config.get("temperature", 0.7)
    max_tokens = agent_config.get("max_tokens", 4096)

    for _ in range(max_tool_rounds):
        state.llm_rounds += 1
        state.generation_round = state.llm_rounds
        # 工具调用后的二次生成不再注入工具（与 handlers.chat 语义一致）
        round_tools = tools if state.llm_rounds == 1 else None
        tool_calls_buffer: List[Dict[str, Any]] = []

        # 动机 v2：每轮新 generation_round → 新 steer_request_id（R1）
        steer = None
        if steer_ctx is not None and getattr(llm, "supports_steer", False):
            steer = await steer_ctx.round(state.llm_rounds, messages)

        try:
            async for chunk in llm.stream_chat(
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                tools=round_tools,
                **steer_request_fields(llm, steer),
            ):
                if not chunk:
                    continue
                if isinstance(chunk, dict):
                    chunk_type = chunk.get("type")
                    if chunk_type == "content":
                        content = chunk.get("content", "")
                        state.accumulated_response += content
                        state.chunk_count += 1
                        yield {"type": "content", "content": content}
                    elif chunk_type == "thinking":
                        state.thinking += chunk.get("content", "")
                        if emit_events:
                            yield chunk
                    elif chunk_type == "tool_calls":
                        tool_calls_buffer.extend(chunk.get("tool_calls", []))
                        if emit_events:
                            for tool_call in chunk.get("tool_calls", []):
                                yield {"type": "tool_call", "tool_call": tool_call}
                    elif chunk_type == "error":
                        state.error = chunk.get("content") or chunk.get("message") or "模型请求失败"
                        state.done = True
                        yield chunk
                        return
                elif isinstance(chunk, str):
                    state.accumulated_response += chunk
                    state.chunk_count += 1
                    yield {"type": "content", "content": chunk}
        except Exception as e:
            logger.error(
                f"流式聊天失败: {e}", exc_info=not is_background
            )
            state.error = str(e)
            yield {"type": "error", "content": str(e)}
            break

        if not tool_calls_buffer:
            break

        state.tool_calls.extend(tool_calls_buffer)
        from server.core.tools.builtin import execute_tool_calls_async

        try:
            for tool_call in tool_calls_buffer:
                name = tool_call.get("name") or tool_call.get("function", {}).get("name")
                if emit_events:
                    yield {"type": "tool_start", "tool_name": name}
                await execute_tool_calls_async([tool_call], messages)
                if emit_events:
                    yield {
                        "type": "tool_result", "tool_name": name,
                        "result": json.loads(messages[-1]["content"]),
                    }
        except Exception as e:
            state.error = str(e)
            yield {"type": "error", "content": str(e)}
            break

        # 动机 v2 R2：工具结果先作为新观测发布并推进 state_version，下一轮预检才用它
        if steer_ctx is not None:
            await steer_ctx.on_tool_results(tool_calls_buffer)

    state.done = True
