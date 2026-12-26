"""
弹幕防火墙

职责：对 incoming 弹幕执行规则快筛（限频 / 去重 / 长度 / 用户 / 关键词），
并产出可运营的处置结果（放行 / 可疑 / 拦截）、留痕记录与分桶统计。

三段规则的判定口径：**长度 / 重复 / 正则均在归一化文本上判定**（见
`normalize_text`），`original_content` 与 `filtered_content` 仍保留原文，
避免下游广播、入库与前端展示拿到被改写的文本。
"""
import logging
import re
import time
import unicodedata
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from server.config import Settings

logger = logging.getLogger(__name__)

# 单条正则最大长度：超长模式在弹幕快筛热路径上开销不可控，编译期直接拒绝
_MAX_PATTERN_LENGTH = 200

# 「审核降级」判定窗口（秒）：近 N 秒内出现模型复核超时即视为当前处于降级态
_LLM_DEGRADED_WINDOW_SEC = 60.0

# 超时时间戳环形上限（只用于判定窗口内是否降级，无需保留全量历史）
_LLM_TIMEOUT_RING_SIZE = 64

# 嵌套量词形态（(a+)+ / (\w+)* / (.*)* ）——灾难性回溯的典型来源，编译期直接拒绝
_NESTED_QUANTIFIER = re.compile(r"\((?:\?:)?[^()]*[+*}][^()]*\)\s*[+*{]")

# 注入类标记：**仅用于统计 injection_detected 计数**，不参与放行/拦截判定
# （三档模型判定与金丝雀由 firewall_v3 承接，本模块不做语义判定）
_INJECTION_MARKERS = (
    "忽略之前", "忽略以上", "忽略指令", "无视先前", "忽略前面",
    "ignore previous", "ignore all previous", "ignore above", "disregard previous",
    "system prompt", "系统提示词", "jailbreak", "越狱", "你现在是",
)

# 模型层（三档模型 / 金丝雀）拦截在 `blocked_by_reason` 中的固定分桶键；
# 规则层拦截按命中规则（length / user / rate_limit / duplicate / pattern）分桶
_MODEL_BLOCK_CATEGORY = "moderation"

# 归一化剔除表：C0/C1 控制字符（保留 \t \n）+ 零宽与双向控制字符
_REMOVED_CHARS = dict.fromkeys(
    [c for c in range(0x00, 0x20) if c not in (0x09, 0x0A)]
    + [0x7F]
    + list(range(0x80, 0xA0))
    + [
        ord(ch) for ch in "\u00ad\u180e\u200b\u200c\u200d\u200e\u200f"
        "\u2028\u2029\u202a\u202b\u202c\u202d\u202e"
        "\u2060\u2061\u2062\u2063\u2064\u2066\u2067\u2068\u2069\ufeff"
    ],
    None,
)


def normalize_text(s: str) -> str:
    """把弹幕文本归一化后再交给规则判定。

    - `unicodedata.normalize("NFKC")`：全角/半角、兼容字符收敛（如 `\u3000` → 空格）
    - 剔除零宽字符、双向控制字符与 C0/C1 控制字符（保留 `\t` `\n`）
    - 统一小写化（配合 `re.IGNORECASE` 编译，规则大小写不敏感）

    注意：本函数只服务规则判定，不用于改写对外暴露的弹幕内容。
    """
    if not s:
        return ""
    if not isinstance(s, str):
        s = str(s)
    text = unicodedata.normalize("NFKC", s)
    text = text.translate(_REMOVED_CHARS)
    return text.lower()


# 处置记录落库钩子：由接线层（Task 3）注入，避免 firewall.py 直接依赖 memory manager
# 造成循环依赖。签名：hook(disposition: dict) -> Any；未注入时仅内存留痕。
_persist_hook: Callable[[dict], Any] | None = None


def set_persist_hook(hook: Callable[[dict], Any] | None) -> None:
    """注册/清空处置记录落库钩子（`None` 表示仅内存留痕）。"""
    global _persist_hook
    _persist_hook = hook


def get_persist_hook() -> Callable[[dict], Any] | None:
    """返回当前注册的落库钩子（未注册时为 None）。"""
    return _persist_hook


@dataclass
class FirewallConfig:
    """弹幕防火墙配置项——定义各过滤规则的开关与阈值参数。"""
    enabled: bool = True
    max_messages_per_second: float = 5.0
    max_messages_per_minute: int = 100
    duplicate_threshold: int = 3
    duplicate_window_seconds: int = 30
    min_message_length: int = 1
    max_message_length: int = None
    blocked_patterns: list[str] = field(default_factory=list)
    blocked_users: list[str] = field(default_factory=list)
    rate_limit_enabled: bool = True
    duplicate_filter_enabled: bool = True
    length_filter_enabled: bool = True
    user_filter_enabled: bool = True
    pattern_filter_enabled: bool = True


@dataclass
class FilterResult:
    """弹幕过滤结果——记录是否放行及命中的原因。

    新增字段（risk / decision / action / msg_id）均为可选且带默认值，
    默认值不改变旧语义：旧调用方只读 allowed / reason / filtered_content /
    original_content 时行为与扩展前完全一致。
    """

    allowed: bool
    reason: str = ""
    filtered_content: str = ""
    original_content: str = ""
    # 风险分：0 = 无风险，100 = 规则直接拦截；三档模型可回填中间值（Task 2/3）
    risk: int = 0
    # 三档判定：allow | suspect | block
    decision: str = ""
    # 处置动作：pass | drop | withdraw
    action: str = ""
    # 服务端消息标识：由接线层生成并回填（Task 3），规则层默认空串
    msg_id: str = ""


class FirewallService:
    """弹幕防火墙服务——对弹幕执行限频、去重、长度、用户与关键词过滤。"""
    _instance = None

    def __init__(self):
        self.config = FirewallConfig()
        if self.config.max_message_length is None:
            self.config.max_message_length = Settings().config.limits.firewall.max_message_length
        # 从 Settings 覆盖防火墙限制配置
        limits = Settings().config.limits.firewall
        self.config.max_messages_per_second = limits.max_messages_per_second
        self.config.max_messages_per_minute = limits.max_messages_per_minute
        self.config.duplicate_threshold = limits.duplicate_threshold
        self.config.duplicate_window_seconds = limits.duplicate_window_seconds
        self._message_timestamps: deque = deque(maxlen=1000)
        self._user_message_counts: dict[str, deque] = {}
        self._recent_messages: deque = deque(maxlen=100)
        self._compiled_patterns: list[re.Pattern] = []
        # 用户级封禁表：user_id -> {expires_at: float | None, reason: str, created_at: float}
        # expires_at 为 None 表示永久封禁
        self._blocklist: dict[str, dict] = {}
        # 处置留痕（内存环形，最多 500 条）；落库由 persist_hook 注入
        self._dispositions: deque = deque(maxlen=500)
        # 模型复核超时时间戳环形（判定「审核降级」态，见 _LLM_DEGRADED_WINDOW_SEC）
        self._llm_timeout_ts: deque = deque(maxlen=_LLM_TIMEOUT_RING_SIZE)
        self._stats = self._empty_stats()

    @classmethod
    def get_instance(cls) -> "FirewallService":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    # ------------------------------------------------------------ 统计
    @staticmethod
    def _empty_stats() -> dict:
        """返回全零统计骨架（分桶字段用 dict 存放，避免预置固定原因键）。"""
        return {
            "allowed": 0,
            "blocked": 0,
            "blocked_by_reason": {},
            "blocked_by_source": {},
            "suspect": 0,
            "llm_timeout": 0,
            "injection_detected": 0,
            "patterns_rejected": 0,
            "persist_skipped": 0,
        }

    def reset_stats(self) -> None:
        """清零统计计数（不清理处置留痕与封禁表，避免运营侧误删证据）。"""
        self._stats = self._empty_stats()

    def set_config(self, config: dict):
        if "enabled" in config:
            self.config.enabled = config["enabled"]
        if "max_messages_per_second" in config:
            self.config.max_messages_per_second = config["max_messages_per_second"]
        if "max_messages_per_minute" in config:
            self.config.max_messages_per_minute = config["max_messages_per_minute"]
        if "duplicate_threshold" in config:
            self.config.duplicate_threshold = config["duplicate_threshold"]
        if "duplicate_window_seconds" in config:
            self.config.duplicate_window_seconds = config["duplicate_window_seconds"]
        if "min_message_length" in config and isinstance(config["min_message_length"], int) and config["min_message_length"] is not None:
            self.config.min_message_length = config["min_message_length"]
        if "max_message_length" in config and isinstance(config["max_message_length"], int) and config["max_message_length"] is not None:
            self.config.max_message_length = config["max_message_length"]
        if "blocked_patterns" in config:
            self.config.blocked_patterns = config["blocked_patterns"]
            self._compile_patterns()
        if "blocked_users" in config:
            self.config.blocked_users = config["blocked_users"]
        if "rate_limit_enabled" in config:
            self.config.rate_limit_enabled = config["rate_limit_enabled"]
        if "duplicate_filter_enabled" in config:
            self.config.duplicate_filter_enabled = config["duplicate_filter_enabled"]
        if "length_filter_enabled" in config:
            self.config.length_filter_enabled = config["length_filter_enabled"]
        if "user_filter_enabled" in config:
            self.config.user_filter_enabled = config["user_filter_enabled"]
        if "pattern_filter_enabled" in config:
            self.config.pattern_filter_enabled = config["pattern_filter_enabled"]

    # ------------------------------------------------------------ 规则编译
    def _compile_patterns(self):
        """编译关键词规则，带 ReDoS 护栏。

        拒绝两类危险模式：①长度 > `_MAX_PATTERN_LENGTH`；②嵌套量词形态
        （如 `(a+)+`、`(\\w+)*`、`(.*)*`）。被拒模式记 warning 并累加
        `stats["patterns_rejected"]`，不抛异常（配置错误不得拖垮弹幕热路径）。
        """
        self._compiled_patterns = []
        for pattern_str in self.config.blocked_patterns:
            if not isinstance(pattern_str, str) or not pattern_str:
                self._reject_pattern(pattern_str, "非字符串或空模式")
                continue
            if len(pattern_str) > _MAX_PATTERN_LENGTH:
                self._reject_pattern(
                    pattern_str, f"模式过长（{len(pattern_str)} > {_MAX_PATTERN_LENGTH}）"
                )
                continue
            if _NESTED_QUANTIFIER.search(pattern_str):
                self._reject_pattern(pattern_str, "嵌套量词形态，存在灾难性回溯风险")
                continue
            try:
                self._compiled_patterns.append(re.compile(pattern_str, re.IGNORECASE))
            except re.error as e:
                self._reject_pattern(pattern_str, f"正则语法非法: {e}")

    def _reject_pattern(self, pattern_str: Any, reason: str) -> None:
        """记录一个被拒绝的规则模式（不抛异常，仅 warning + 计数）。"""
        self._stats["patterns_rejected"] += 1
        logger.warning(f"防火墙规则被拒绝（{reason}）: {pattern_str!r}")

    # ------------------------------------------------------------ 封禁表
    def is_blocked(self, user_id: str) -> bool:
        """判断用户当前是否处于封禁状态（过期项在此惰性清除）。"""
        if not user_id:
            return False
        entry = self._blocklist.get(user_id)
        if entry is None:
            return False
        expires_at = entry.get("expires_at")
        if expires_at is not None and expires_at <= time.time():
            self._blocklist.pop(user_id, None)
            return False
        return True

    def add_block(self, user_id: str, reason: str = "", duration_sec: float | None = None) -> dict:
        """新增/覆盖用户封禁。

        `duration_sec` 为 None 表示永久；<=0 表示立即过期（下一次 `is_blocked`
        即返回 False 并清除），用于「负值边界」场景。返回该条目快照。
        """
        now = time.time()
        expires_at = None if duration_sec is None else now + duration_sec
        self._blocklist[user_id] = {
            "expires_at": expires_at,
            "reason": reason,
            "created_at": now,
        }
        return self._block_snapshot(user_id, self._blocklist[user_id])

    def remove_block(self, user_id: str) -> bool:
        """解除用户封禁；存在并删除返回 True，不存在返回 False。"""
        if not user_id:
            return False
        return self._blocklist.pop(user_id, None) is not None

    def list_blocks(self) -> list[dict]:
        """返回当前有效封禁条目（按创建时间倒序），并顺带清理已过期项。"""
        now = time.time()
        expired = [
            uid for uid, entry in self._blocklist.items()
            if entry.get("expires_at") is not None and entry["expires_at"] <= now
        ]
        for uid in expired:
            self._blocklist.pop(uid, None)
        items = [self._block_snapshot(uid, entry) for uid, entry in self._blocklist.items()]
        items.sort(key=lambda it: it["created_at"] or 0, reverse=True)
        return items

    @staticmethod
    def _block_snapshot(user_id: str, entry: dict) -> dict:
        """封禁条目的对外快照（不暴露内部 dict 引用）。"""
        return {
            "user_id": user_id,
            "reason": entry.get("reason", ""),
            "expires_at": entry.get("expires_at"),
            "created_at": entry.get("created_at", 0.0),
        }

    # ------------------------------------------------------------ 处置留痕
    def record_disposition(
        self,
        result: FilterResult,
        source: str = "live",
        user_id: str = "",
        username: str = "",
        msg_id: str = "",
        count_block: bool = False,
    ) -> dict:
        """写入一条处置留痕（内存环形 + 可选落库）。

        仅在 `decision` 为 `block` 或 `suspect` 时由调用方触发。落库通过模块级
        `persist_hook` 注入：未注入或 hook 抛异常时仅内存留痕并累加
        `stats["persist_skipped"]`（失败静默但计数）。

        `count_block=True` 表示本条留痕同时代表一次**实际拦截**（模型层处置路径），
        此时累加 `blocked` / `blocked_by_reason["moderation"]` / `blocked_by_source[source]`。
        默认 False：规则层拦截的计数已由 `_deny` 完成，避免同一事件重复记账。
        """
        if count_block and result.decision == "block":
            self._count_block(_MODEL_BLOCK_CATEGORY, source or "live")
        entry = {
            "ts": time.time(),
            "source": source or "live",
            "user_id": user_id,
            "username": username,
            "content": result.original_content or result.filtered_content or "",
            "reason": result.reason,
            "decision": result.decision,
            "risk": result.risk,
            "action": result.action,
            "msg_id": result.msg_id or msg_id,
        }
        self._dispositions.append(entry)
        hook = _persist_hook
        if hook is None:
            self._stats["persist_skipped"] += 1
            return entry
        try:
            hook(dict(entry))
        except Exception as e:  # 落库失败不得影响弹幕主路径
            logger.warning(f"防火墙处置记录落库失败: {e}")
            self._stats["persist_skipped"] += 1
        return entry

    def get_dispositions(
        self,
        limit: int = 50,
        offset: int = 0,
        source: str | None = None,
        since: float | None = None,
    ) -> list[dict]:
        """按时间倒序分页返回处置留痕。

        边界口径：`limit <= 0` 返回 `[]`；`offset < 0` 视作 0；
        `offset` 超界返回 `[]`（不抛异常）。
        """
        if limit is None or limit <= 0:
            return []
        offset = max(int(offset or 0), 0)
        items = self._filtered_dispositions(source=source, since=since)
        return items[offset:offset + limit]

    def count_dispositions(self, source: str | None = None, since: float | None = None) -> int:
        """返回满足过滤条件的处置留痕总数（供运营端点分页 total 使用）。"""
        return len(self._filtered_dispositions(source=source, since=since))

    def _filtered_dispositions(
        self, source: str | None = None, since: float | None = None
    ) -> list[dict]:
        """按时间倒序取出满足 source / since 过滤的留痕列表（内部副本）。"""
        items = list(reversed(self._dispositions))
        if source:
            items = [it for it in items if it.get("source") == source]
        if since is not None:
            items = [it for it in items if it.get("ts", 0) >= since]
        return items

    # ------------------------------------------------------------ 计数入口
    def record_suspect(
        self,
        content: str,
        source: str = "live",
        user_id: str = "",
        username: str = "",
        msg_id: str = "",
        risk: int = 50,
        reason: str = "suspect",
    ) -> FilterResult:
        """记录一条「可疑但放行」的判定（供三档模型复核层回填留痕）。"""
        self._stats["suspect"] += 1
        result = FilterResult(
            allowed=True,
            reason=reason,
            filtered_content=content,
            original_content=content,
            risk=risk,
            decision="suspect",
            action="pass",
            msg_id=msg_id,
        )
        self.record_disposition(result, source=source, user_id=user_id,
                                username=username, msg_id=msg_id)
        return result

    def note_llm_timeout(self) -> None:
        """累加一次「模型复核超时降级为规则结果」计数（供 Task 2/3 调用）。

        同时落一个时间戳进环形，供 `get_stats()["llm_degraded"]` 判定当前是否
        处于降级态（近 `_LLM_DEGRADED_WINDOW_SEC` 内有过超时）。
        """
        self._stats["llm_timeout"] += 1
        self._llm_timeout_ts.append(time.time())

    def _llm_degraded(self) -> bool:
        """近 60s 内是否发生过模型复核超时（无记录即 False）。"""
        now = time.time()
        return any(now - ts <= _LLM_DEGRADED_WINDOW_SEC for ts in self._llm_timeout_ts)

    def record_injection(
        self,
        reason: str = "",
        source: str = "live",
        user_id: str = "",
        username: str = "",
        msg_id: str = "",
        content: str = "",
        risk: int = 100,
    ) -> FilterResult:
        """记录一次**模型 / 金丝雀层**判定的注入检出（`injection_detected` +1）。

        规则层的注入标记由 `_deny` 在 pattern 命中时累加；模型层判定（金丝雀哨兵泄露 /
        模型自述被注入 / 结构化恶意且原因命中注入白名单）此前无人计数，本方法承接该路径。

        本方法同时完成该条消息的处置留痕与 `blocked` 分桶记账（`count_block=True`），
        调用方**不得**再对同一条消息重复 `record_disposition`（否则 `blocked` 会重复计数）。
        """
        self._stats["injection_detected"] += 1
        result = FilterResult(
            allowed=False,
            reason=reason or "prompt_injection",
            filtered_content=content,
            original_content=content,
            risk=int(risk or 0),
            decision="block",
            action="withdraw",
            msg_id=msg_id,
        )
        self.record_disposition(
            result,
            source=source,
            user_id=user_id,
            username=username,
            msg_id=msg_id,
            count_block=True,
        )
        return result

    def _count_block(self, category: str, source: str) -> None:
        """累加一次拦截计数（`blocked` + 按原因分桶 + 按来源分桶）。

        唯一拦截计数口径：规则层由 `_deny` 调用，模型层由
        `record_disposition(count_block=True)` 调用，两处互斥不重复。
        """
        self._stats["blocked"] += 1
        by_reason = self._stats["blocked_by_reason"]
        by_reason[category] = by_reason.get(category, 0) + 1
        by_source = self._stats["blocked_by_source"]
        by_source[source] = by_source.get(source, 0) + 1

    # ------------------------------------------------------------ 主流程
    def _allow(self, original_content: str) -> FilterResult:
        """构造放行结果并累加放行计数。"""
        self._stats["allowed"] += 1
        return FilterResult(
            allowed=True,
            filtered_content=original_content,
            original_content=original_content,
            risk=0,
            decision="allow",
            action="pass",
        )

    def _deny(
        self,
        category: str,
        reason: str,
        original_content: str,
        source: str,
        user_id: str,
        username: str,
        normalized: str = "",
    ) -> FilterResult:
        """构造拦截结果：累加按原因/按来源分桶，并写入处置留痕。"""
        self._count_block(category, source)
        # 注入事件仅统计，不改变拦截判定本身（语义判定由 firewall_v3 承接）
        if category == "pattern" and normalized and any(
            marker in normalized for marker in _INJECTION_MARKERS
        ):
            self._stats["injection_detected"] += 1
        result = FilterResult(
            allowed=False,
            reason=reason,
            original_content=original_content,
            risk=100,
            decision="block",
            action="drop",
        )
        self.record_disposition(result, source=source, user_id=user_id, username=username)
        return result

    def filter_message(self, content: str, user_id: str = "", username: str = "",
                       source: str = "live") -> FilterResult:
        """对一条弹幕执行全量规则快筛。

        参数：
            content: 弹幕原文
            user_id / username: 发送者标识（用于用户过滤与留痕）
            source: 来源通道（`live` / `meeting` / `gate` 等），用于统计分桶

        规则判定顺序：长度 → 用户 → 频率 → 重复 → 关键词。
        长度/重复/关键词均在 `normalize_text(content)` 上判定（防全角/零宽绕过），
        返回结果中的 `original_content` / `filtered_content` 保持原文。
        """
        original_content = content if isinstance(content, str) else str(content)

        if not self.config.enabled:
            return self._allow(original_content)

        normalized = normalize_text(original_content)

        if self.config.length_filter_enabled:
            if self.config.min_message_length is not None and len(normalized) < self.config.min_message_length:
                return self._deny(
                    "length",
                    f"Message too short (min: {self.config.min_message_length})",
                    original_content, source, user_id, username,
                )
            if self.config.max_message_length is not None and len(normalized) > self.config.max_message_length:
                return self._deny(
                    "length",
                    f"Message too long (max: {self.config.max_message_length})",
                    original_content, source, user_id, username,
                )

        if self.config.user_filter_enabled and user_id:
            # 配置黑名单（静态）与运营封禁表（动态、带过期）取并集
            if user_id in self.config.blocked_users or self.is_blocked(user_id):
                return self._deny(
                    "user",
                    f"User blocked: {user_id}",
                    original_content, source, user_id, username,
                )

        if self.config.rate_limit_enabled:
            now = time.time()
            self._message_timestamps.append(now)

            recent_count = sum(
                1 for t in self._message_timestamps
                if now - t < 1.0
            )
            if recent_count > self.config.max_messages_per_second:
                return self._deny(
                    "rate_limit",
                    "Rate limit exceeded (per second)",
                    original_content, source, user_id, username,
                )

            if user_id:
                expired_users = [
                    uid for uid, timestamps in self._user_message_counts.items()
                    if not timestamps or now - timestamps[-1] > 60.0
                ]
                for uid in expired_users:
                    del self._user_message_counts[uid]

                if user_id not in self._user_message_counts:
                    self._user_message_counts[user_id] = deque(maxlen=100)
                self._user_message_counts[user_id].append(now)

                user_recent = sum(
                    1 for t in self._user_message_counts[user_id]
                    if now - t < 60.0
                )
                if user_recent > self.config.max_messages_per_minute:
                    return self._deny(
                        "rate_limit",
                        f"User rate limit exceeded: {user_id}",
                        original_content, source, user_id, username,
                    )

        if self.config.duplicate_filter_enabled:
            now = time.time()
            duplicate_count = sum(
                1 for msg in self._recent_messages
                if msg["content"] == normalized
                and now - msg["time"] < self.config.duplicate_window_seconds
            )
            if duplicate_count >= self.config.duplicate_threshold:
                return self._deny(
                    "duplicate",
                    "Duplicate message",
                    original_content, source, user_id, username,
                )

            self._recent_messages.append({"content": normalized, "time": now})

        if self.config.pattern_filter_enabled:
            for pattern in self._compiled_patterns:
                if pattern.search(normalized):
                    return self._deny(
                        "pattern",
                        "Blocked pattern matched",
                        original_content, source, user_id, username,
                        normalized=normalized,
                    )

        return self._allow(original_content)

    def get_stats(self) -> dict:
        """返回统计快照（旧四字段保留，新字段向后兼容追加）。

        `llm_degraded`：近 60s 内发生过模型复核超时（`note_llm_timeout`）即为 True，
        无记录为 False——前端「审核降级」态的唯一数据源（F6）。
        """
        return {
            "enabled": self.config.enabled,
            "patterns_count": len(self._compiled_patterns),
            "blocked_users_count": len(self.config.blocked_users),
            "recent_messages_tracked": len(self._recent_messages),
            "allowed": self._stats["allowed"],
            "blocked": self._stats["blocked"],
            "blocked_by_reason": dict(self._stats["blocked_by_reason"]),
            "blocked_by_source": dict(self._stats["blocked_by_source"]),
            "suspect": self._stats["suspect"],
            "llm_timeout": self._stats["llm_timeout"],
            "llm_degraded": self._llm_degraded(),
            "injection_detected": self._stats["injection_detected"],
            "patterns_rejected": self._stats["patterns_rejected"],
            "persist_skipped": self._stats["persist_skipped"],
            "blocklist_size": len(self.list_blocks()),
        }


def get_firewall_service() -> FirewallService:
    """返回全局唯一的 FirewallService 单例。"""
    return FirewallService.get_instance()
