"""D4：三入口审核口径对照 + ContentGate 模型层注入点测试。

覆盖清单（spec `harden-danmaku-firewall-honeybadger` checklist D4）：
- (a) `/ws/live` 入口 `LiveClientHandler._handle_danmaku` 的规则快筛
- (b) 互动房间入口 `MeetingCoordinator.process_audience_message` 的前置审核
- (c) autonomy 闸门 `ContentGate.check` 的规则层
  同一恶意文本在三入口必须**判定一致（均拒绝）**且 reason 命中同一类别
  （`FirewallService` 规则层唯一实现：`server/services/firewall.py:504 fetch_message`）。

模型层等价性（不是靠本用例旁证，而是靠共享实现）：
- 三入口的模型复核都调用同一个 `FirewallV3Service.judge_many`：
  `live_client.py::_deferred_moderation`（`v3.judge_many([(user_id, content)])`）、
  `core/meeting/coordinator.py::_deferred_audience_judge`（同签名）、
  `live_client.py::_content_gate_moderation`（经 `ContentGate` 注入的钩子）。
  故「规则未命中但模型判恶意」的内容在三入口得到同一判定与动作。

运行：python -m pytest tests/test_moderation_parity.py -v
"""
import asyncio

import pytest

from server.autonomy.safety.gate import content_gate as cg_mod
from server.autonomy.safety.gate.content_gate import ContentGate
from server.services import live_client as lc
from server.services.firewall import FirewallService

# 同一恶意文本：命中毒词规则（三入口规则层唯一拦截面）
MALICIOUS_TEXT = "傻逼主播滚下去"
PATTERN = r"傻\s*逼"
EXPECTED_REASON = "Blocked pattern matched"


@pytest.fixture(autouse=True)
def _isolate_gate_hook():
    """隔离进程级模型复核钩子，避免跨用例互相污染。"""
    original = cg_mod.get_default_moderation_hook()
    cg_mod.set_default_moderation_hook(None)
    yield
    cg_mod.set_default_moderation_hook(original)


# ================================================================ 假依赖
class FakeManager:
    """假 WebSocketManager：只记录 live 频道广播。"""

    def __init__(self):
        self.sent = []
        self.channel_broadcasts = []

    async def send_message(self, client_id, message):
        self.sent.append((client_id, message))

    async def broadcast_to_channel(self, channel, message):
        self.channel_broadcasts.append((channel, message))

    def frames(self, frame_type):
        return [
            msg for channel, msg in self.channel_broadcasts
            if channel == "live" and msg.get("type") == frame_type
        ]


class FakeContextManager:
    def add_danmaku_message(self, sid, data):
        return None

    def add_message(self, sid, msg):
        return None


class FakeInterruptModule:
    enabled = False
    _tts_playing = False

    async def on_asr_result(self, text, is_final=False):
        return "NONE", False

    def set_config(self, cfg):
        return None

    def set_session_id(self, session_id):
        return None

    def reset_interrupt(self):
        return None


class FakeV3:
    """假 firewall_v3 服务：不联网，judge_many 返回空（本用例只看规则层）。"""

    def __init__(self):
        self.judged = []

    async def judge_many(self, items):
        self.judged.append(list(items))
        return []

    async def compose_bite(self, username, text):
        return ""

    def record_suspect(self, user_id, score):
        return score

    def note_drop(self, reason):
        return None

    def get_config(self):
        return {"suspect": {"escalate_block_sec": 60}}


def _pattern_firewall() -> FirewallService:
    """构造只装毒词规则的防火墙实例（关闭限频/去重，避免用例间相互影响）。"""
    firewall = FirewallService()
    firewall.config.blocked_patterns = [PATTERN]
    firewall.config.rate_limit_enabled = False
    firewall.config.duplicate_filter_enabled = False
    firewall._compile_patterns()
    return firewall


def _install_v3(monkeypatch, fake_v3):
    import server.services.firewall_v3 as v3_mod

    monkeypatch.setattr(v3_mod, "get_firewall_v3_service", lambda: fake_v3)


def _build_handler(monkeypatch, firewall):
    """构造真实 LiveClientHandler（仅替换外部依赖）。"""
    manager = FakeManager()
    cm = FakeContextManager()
    im = FakeInterruptModule()
    monkeypatch.setattr(lc, "get_context_manager", lambda: cm)
    monkeypatch.setattr(lc, "get_firewall_service", lambda: firewall)
    monkeypatch.setattr(lc, "get_asr_interrupt_module", lambda client_id=None: im)
    monkeypatch.setattr(lc, "get_agent_interrupt_module", lambda client_id=None: im)
    monkeypatch.setattr(lc, "_wire_firewall_services", lambda: None)
    monkeypatch.setattr(
        lc.LiveClientHandler, "_forward_danmaku_to_meeting", lambda *a, **k: asyncio.sleep(0)
    )
    monkeypatch.setattr(
        lc.LiveClientHandler, "_safe_feedback_danmaku", lambda *a, **k: asyncio.sleep(0)
    )
    handler = lc.LiveClientHandler(manager, "c1", {})
    handler.firewall = firewall
    handler.context_manager = cm
    lc._reset_stats_broadcast_throttle()
    return handler


# ================================================================ D4 三入口对照
class TestThreeEntryParity:
    @pytest.mark.asyncio
    async def test_same_malicious_text_rejected_by_all_three_entries(self, monkeypatch):
        """同一恶意文本：live / meeting / gate 三入口均拒绝，reason 命中同一类别。"""
        import server.services.firewall as firewall_mod
        from server.core.meeting.coordinator import MeetingCoordinator
        from server.core.meeting.models import AgentMember

        firewall = _pattern_firewall()
        # 三入口各自从自己模块取单例，必须都指向同一实例（真实运行时本就是同一单例）
        monkeypatch.setattr(firewall_mod, "get_firewall_service", lambda: firewall)
        _install_v3(monkeypatch, FakeV3())

        # (a) /ws/live 入口：规则快筛拒绝 → 不广播 danmaku 帧
        handler = _build_handler(monkeypatch, firewall)
        await handler._handle_danmaku(
            None, {"data": {"content": MALICIOUS_TEXT, "user": {"uid": "u-bad", "username": "坏观众"}}}
        )
        assert handler.manager.frames("danmaku") == [], "live 入口必须拒绝且不广播"

        # (b) 互动房间入口：前置审核拒绝 → 不入流
        async def responder(room, agent_id, user_text):  # pragma: no cover - 不应被调用
            return "不该走到这里"

        coord = MeetingCoordinator(responder=responder, relay_pause_sec=0.001)
        await coord.start_meeting(
            user="主播", agents=[AgentMember("A")], room_id="parity1", audience_enabled=True
        )
        assert (
            await coord.process_audience_message(MALICIOUS_TEXT, userid="u-bad", username="坏观众")
            is None
        )
        assert coord.get_room("parity1").transcript.entries == [], "meeting 入口不得入流"

        # (c) autonomy 闸门：规则层拒绝（模型层钩子未注入也不影响拒绝）
        gate = ContentGate(firewall=firewall)
        result = await gate.check(MALICIOUS_TEXT, user_id="autonomy", username="autonomy")
        assert result["allowed"] is False
        gate_reason = result["checks"]["firewall"]["reason"]

        # 判定一致 + reason 同一类别
        assert gate_reason == EXPECTED_REASON
        dispositions = [
            item for item in firewall.get_dispositions()
            if item["content"] == MALICIOUS_TEXT
        ]
        assert len(dispositions) == 3, "三入口各写一条处置留痕"
        assert {item["reason"] for item in dispositions} == {EXPECTED_REASON}
        assert {item["decision"] for item in dispositions} == {"block"}
        stats = firewall.get_stats()
        assert stats["blocked"] == 3
        assert stats["blocked_by_reason"] == {"pattern": 3}

    @pytest.mark.asyncio
    async def test_benign_text_allowed_by_all_three_entries(self, monkeypatch):
        """对照回归：同一正常文本三入口均放行（不误伤）。"""
        import server.services.firewall as firewall_mod
        from server.core.meeting.coordinator import MeetingCoordinator
        from server.core.meeting.models import AgentMember

        firewall = _pattern_firewall()
        monkeypatch.setattr(firewall_mod, "get_firewall_service", lambda: firewall)
        _install_v3(monkeypatch, FakeV3())

        handler = _build_handler(monkeypatch, firewall)
        await handler._handle_danmaku(
            None, {"data": {"content": "主播好", "user": {"uid": "u-ok", "username": "路人"}}}
        )
        assert len(handler.manager.frames("danmaku")) == 1

        async def responder(room, agent_id, user_text):
            return "收到"

        coord = MeetingCoordinator(responder=responder, relay_pause_sec=0.001)
        await coord.start_meeting(
            user="主播", agents=[AgentMember("A")], room_id="parity2", audience_enabled=True
        )
        assert (
            await coord.process_audience_message("主播好", userid="u-ok", username="路人")
            is not None
        )

        gate = ContentGate(firewall=firewall)
        result = await gate.check("主播好", user_id="autonomy", username="autonomy")
        assert result["allowed"] is True


# ================================================================ D4 模型层注入点
class TestContentGateModerationHook:
    @pytest.mark.asyncio
    async def test_hook_scheduled_once_in_async_context(self):
        """async 上下文：注入的钩子被调用一次，`checks.moderation.scheduled=True`。"""
        calls = []

        async def hook(user_id, content):
            calls.append((user_id, content))

        gate = ContentGate(moderation_hook=hook)
        result = await gate.check("正常内容", user_id="u1")

        await asyncio.sleep(0)
        assert calls == [("u1", "正常内容")]
        assert result["allowed"] is True
        assert result["checks"]["moderation"] == {"scheduled": True}

    @pytest.mark.asyncio
    async def test_hook_skipped_without_running_loop(self, monkeypatch):
        """无运行事件循环：钩子跳过并计数，规则层结论不变（仍放行）。"""
        calls = []

        async def hook(user_id, content):  # pragma: no cover - 不应被调用
            calls.append(user_id)

        def _no_loop():
            raise RuntimeError("no running event loop")

        monkeypatch.setattr(cg_mod, "_get_running_loop", _no_loop)
        gate = ContentGate(moderation_hook=hook)
        result = await gate.check("正常内容", user_id="u1")

        assert calls == []
        assert gate.hook_skipped == 1
        assert result["checks"]["moderation"] == {"scheduled": False}
        assert result["allowed"] is True, "模型层跳过不得改变规则层结论"

    @pytest.mark.asyncio
    async def test_wired_default_hook_reuses_shared_v3_service(self, monkeypatch):
        """接线注入的默认钩子直接复用 `firewall_v3.judge_many`（模型层等价性证据）。"""
        fake_v3 = FakeV3()
        _install_v3(monkeypatch, fake_v3)

        await lc._content_gate_moderation("u1", "文本内容")
        assert fake_v3.judged == [[("u1", "文本内容")]]

        gate = ContentGate()  # 未显式注入 → 回落进程级默认钩子
        cg_mod.set_default_moderation_hook(lc._content_gate_moderation)
        result = await gate.check("文本内容", user_id="u2")
        await asyncio.sleep(0)
        assert result["checks"]["moderation"] == {"scheduled": True}
        assert fake_v3.judged[-1] == [("u2", "文本内容")]
