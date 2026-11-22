"""DreamTalkService 预生成 Mock 实现。

对应接口契约: public/interface_stub/dreamtalk_service.pyi
对应数据契约: public/schema/dreamtalk.schema.json
对应配置契约: public/config_template/dreamtalk_config.json

Mock 策略（rules-3 §四 Mock 机制三原则）:
- 预生成：返回符合梦境数据契约的确定性样例（id 以 mock-dreamtalk- 前缀，
  时间戳固定，便于断言），覆盖 memory / wild / dreamless 三种模式。
- 零等待：下游分支无需等待 server/autonomy/dreamtalk 真实实现即可联调
  入睡 / 插话 / 醒来 / 摘要读取。
- 可覆盖：需要特殊场景时在 public/global_mock/ 提供同名实现覆盖默认值。

替换边界：真实实现就位后，把
    from public.pre_generated_mock.mock_dreamtalk_service import MockDreamTalkService
改为导入 server/autonomy/dreamtalk/ 下的 DreamTalkService 门面即可，
调用方代码无需其他改动（方法名与参数名同 .pyi 契约一致）。

边界约束：本 Mock 不导入 server / dreamtalk 实现包，不依赖 jsonschema，
不修改 public/pre_generated_mock/__init__.py（消费方按模块路径直接导入）。

@version 1.0.0
"""

CONTRACT_VERSION = "1.0"

# 固定时间戳：保证 Mock 返回完全确定，便于下游断言。
_NOW = "2026-11-22T22:00:00+00:00"

_MODE_LABELS = {
    "memory": "记忆梦",
    "wild": "天马行空",
    "dreamless": "一夜无梦",
}

_ALLOWED_MODES = ("auto", "memory", "wild", "dreamless")

_DIRECTOR_TEXT = {
    "memory": "你昨天走过的那条路，在梦里又亮了一次。",
    "wild": "重力忽然松开，屋顶向星空翻了过去。",
}

_DREAMER_TEXT = {
    "memory": "我看见白天的窗子浮在半空，玻璃上映着没说完的话。",
    "wild": "我踩着倒着下的雨往上走，口袋里的钥匙在唱歌。",
}

_DREAMLESS_SUMMARY = "没有画面，也没有声音。今夜没有记忆碎片，你在黑暗里安静地沉下去。"
_WAKE_TITLE = "无名之梦"
_WAKE_SUMMARY = "梦醒时只剩下一点潮湿的光，走廊尽头还亮着一盏没熄的灯。"
_WAKE_RESIDUE = {"valence": 0.2, "arousal": 0.3}


class MockDreamTalkService:
    """DreamTalk 应用门面预生成 Mock。

    内存 dict 存储；方法名与 public/interface_stub/dreamtalk_service.pyi 的
    DreamTalkService 完全一致（9 个公开方法）。
    """

    def __init__(self, agent_id="default", config=None):
        """初始化 Mock。

        Args:
            agent_id: 默认 agent 标识
            config: 模拟 dreamtalk 配置段（可选，仅用于 get_status）
        """
        self.agent_id = agent_id
        self.config = dict(config or {})
        self._sessions = {}
        self._turns = {}
        self._order = []
        self._seq = 0

    # ------------------------------------------------------------ 内部工具
    def _next_id(self, prefix):
        """生成带 mock-dreamtalk- 前缀的递增标识。"""
        self._seq += 1
        return "mock-dreamtalk-{0}-{1:04d}".format(prefix, self._seq)

    def _session_copy(self, session):
        """返回会话字典的浅拷贝，避免调用方污染内存态。"""
        result = dict(session)
        result["emotion_residue"] = dict(session.get("emotion_residue") or {})
        return result

    def _turn_copy(self, turn):
        """返回回合字典的浅拷贝。"""
        return dict(turn)

    def _require_session(self, session_id):
        """取会话，不存在时抛 ValueError（Mock 不导入领域异常）。"""
        session = self._sessions.get(session_id)
        if session is None:
            raise ValueError("梦境会话不存在: {0}".format(session_id))
        return session

    def _append_turn(self, session_id, speaker, content, flagged=False):
        """追加一个回合并维护 seq 与 turn_count。"""
        turns = self._turns.setdefault(session_id, [])
        turn = {
            "id": self._next_id("turn"),
            "session_id": session_id,
            "seq": len(turns) + 1,
            "speaker": speaker,
            "content": content,
            "flagged": bool(flagged),
            "created_at": _NOW,
        }
        turns.append(turn)
        self._sessions[session_id]["turn_count"] = len(turns)
        return turn

    def _recall_of(self, session):
        """由会话生成符合 dreamtalk_recall 的摘要字典。"""
        return {
            "session_id": session["id"],
            "created_at": session["created_at"],
            "mode": session["mode"],
            "title": session["title"] or _WAKE_TITLE,
            "summary": session["summary"] or _WAKE_SUMMARY,
            "emotion_residue": dict(session.get("emotion_residue") or _WAKE_RESIDUE),
        }

    def _view(self, session, include_recall=True):
        """组装会话视图：session + turns（已结束时可含 recall）。"""
        turns = [self._turn_copy(t) for t in self._turns.get(session["id"], [])]
        view = {"session": self._session_copy(session), "turns": turns}
        if include_recall and session["status"] == "ended":
            view["recall"] = self._recall_of(session)
        return view

    # ------------------------------------------------------------ 公开方法
    async def start_session(self, agent_id="default", mode="auto"):
        """创建一场梦境会话；dreamless 直接结束且不产生回合。"""
        if mode not in _ALLOWED_MODES:
            raise ValueError("未知梦境模式: {0}".format(mode))
        resolved = "memory" if mode == "auto" else mode
        reason = (
            "自动判定：记忆的碎片被悄悄织进梦里"
            if mode == "auto"
            else "手动指定：{0}".format(_MODE_LABELS[resolved])
        )
        session = {
            "id": self._next_id("session"),
            "agent_id": agent_id,
            "created_at": _NOW,
            "mode": resolved,
            "mode_reason": reason,
            "status": "active",
            "title": "",
            "summary": "",
            "emotion_residue": {"valence": 0.0, "arousal": 0.0},
            "ended_at": None,
            "turn_count": 0,
        }
        self._sessions[session["id"]] = session
        self._turns[session["id"]] = []
        self._order.append(session["id"])

        if resolved == "dreamless":
            session["status"] = "ended"
            session["title"] = _MODE_LABELS["dreamless"]
            session["summary"] = _DREAMLESS_SUMMARY[:120]
            session["emotion_residue"] = {"valence": -0.1, "arousal": 0.05}
            session["ended_at"] = _NOW
            return self._view(session)

        self._append_turn(session["id"], "director", _DIRECTOR_TEXT[resolved])
        self._append_turn(session["id"], "dreamer", _DREAMER_TEXT[resolved])
        return self._view(session)

    async def interject(self, session_id, content):
        """醒者插话（内容为空等价于继续做梦）并推进一轮。"""
        session = self._require_session(session_id)
        if session["status"] != "active":
            raise ValueError("梦境已经结束，不能再继续")
        text = (content or "").strip()
        if text:
            self._append_turn(session_id, "awakened", text)
        self._append_turn(session_id, "director", _DIRECTOR_TEXT[session["mode"]])
        self._append_turn(session_id, "dreamer", _DREAMER_TEXT[session["mode"]])
        return self._view(session)

    async def advance(self, session_id):
        """不插话，直接推进一轮。"""
        return await self.interject(session_id, "")

    async def wake(self, session_id):
        """主动醒来：结束会话并生成确定性摘要。"""
        session = self._require_session(session_id)
        if session["status"] != "active":
            raise ValueError("梦境已经结束，不能再继续")
        session["status"] = "ended"
        session["title"] = _WAKE_TITLE
        session["summary"] = _WAKE_SUMMARY[:120]
        session["emotion_residue"] = dict(_WAKE_RESIDUE)
        session["ended_at"] = _NOW
        return self._view(session)

    async def get_session(self, session_id):
        """读取梦境档案（会话 + 全部回合）。"""
        return self._view(self._require_session(session_id))

    async def list_sessions(self, agent_id="default", limit=20):
        """按 agent 过滤，按创建时间倒序列出最近会话（不含回合）。"""
        ids = [sid for sid in reversed(self._order) if self._sessions[sid]["agent_id"] == agent_id]
        return [self._session_copy(self._sessions[sid]) for sid in ids[: max(int(limit), 0)]]

    async def get_recall(self, session_id):
        """读取清醒侧摘要（不含回合）。"""
        session = self._require_session(session_id)
        if session["status"] != "ended":
            raise ValueError("梦境尚未结束，暂时没有醒来摘要")
        return self._recall_of(session)

    async def list_recalls(self, agent_id="default", limit=20):
        """按 agent 过滤，列出已结束会话的摘要（不含回合）。"""
        ids = [
            sid
            for sid in reversed(self._order)
            if self._sessions[sid]["agent_id"] == agent_id
            and self._sessions[sid]["status"] == "ended"
        ]
        return [self._recall_of(self._sessions[sid]) for sid in ids[: max(int(limit), 0)]]

    def get_status(self):
        """返回模拟服务状态（不访问真实依赖）。"""
        return {
            "status": "ok",
            "enabled": bool(self.config.get("enabled", True)),
            "contract_version": CONTRACT_VERSION,
            "mock": True,
            "sessions": len(self._sessions),
        }
