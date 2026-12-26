"""弹幕防火墙接口契约存根（配置回显 + 运营端点）。

本存根补齐对账清单表 B-1 / B-2 / B-7（I-03）的契约缺位：防火墙配置回显与运营端点
此前无任何 `.pyi` 载体，形状可被随意改动。实现必须严格匹配此存根定义的签名与形状，
否则契约测试不通过。

端点归属（两条来源，挂载前缀均为 `/api`）：
  - 配置回显：`server/api/routers/config.py`
  - 运营端点：`server/api/routers/firewall.py`

运行期真值口径（与配置回显的关系，见 `public/schema/CHANGELOG.md` [1.21.0]）：
  - `GET /api/firewall/config` 的 `llm` / `blocking` / `decision` / `enabled` / `rules`
    为 **legacy 回显**（来自 `config/settings.json#services.firewall` 深合并内置默认），
    运行期**无任何消费者**；真值以响应体 `config.effective` 为准（取自
    `server.services.firewall.get_firewall_service()` 的运行期开关与计数）。
  - 限频/去重/长度的唯一真实消费点是 `config.limits.firewall`（5 键），
    契约见 `public/schema/firewall_limits.schema.json`。
  - `GET /api/firewall/v3/config` 为 `services.firewall_v3` 的深合并回显；权威运行期
    配置为 `FirewallV3Service.get_config()`（已经 `normalize_v3_config` 钳制），
    配置契约见 `public/config_template/firewall_v3.schema.json`。

@version 1.1.0
@changelog v1.0.0 首次落盘（MINOR，新增文件）：声明 6 条防火墙端点 + 请求/响应 DTO。
    来源：spec `harden-danmaku-firewall-honeybadger` Task 7A（s0601 契约变更入口，
    人类已显式授权写 public/）。
@changelog v1.1.0（MINOR，纯新增可选字段）：①`FirewallV3Config` 新增 `effective`
    （`GET /api/firewall/v3/config` 的运行期真值段，取自
    `FirewallV3Service.get_config()`，旧回显键保留）；②`FirewallStats` 新增
    `llm_degraded`（近 60s 内是否有模型复核超时，「审核降级」态数据源）。
    来源：验证报告 B5/C3c/D4/F6/H1 后端修复批次（人类已显式授权写 public/）。
@see public/schema/firewall_decision.schema.json
@see public/schema/firewall_limits.schema.json
@see public/config_template/firewall_v3.schema.json
"""

from typing import Any, Dict, List, Optional

from pydantic import BaseModel

__all__ = [
    "FirewallLLMConfig",
    "FirewallBlockingConfig",
    "FirewallDecisionConfig",
    "FirewallEffectiveConfig",
    "FirewallConfig",
    "InterruptIndependentLLM",
    "InterruptRules",
    "InterruptConfig",
    "BiteConfig",
    "CanaryConfig",
    "SuspectConfig",
    "FirewallV3Config",
    "FirewallStats",
    "BlocklistItem",
    "AddBlockRequest",
    "DispositionItem",
    "FirewallAPI",
]

# ---------------------------------------------------------------------------
# 请求 / 响应模型
# ---------------------------------------------------------------------------


class FirewallLLMConfig(BaseModel):
    """legacy 回显段：防火墙历史 LLM 默认模型名（运行期无消费者）。"""

    default_model: str


class FirewallBlockingConfig(BaseModel):
    """legacy 回显段：历史黑名单配置（运行期真值为运营封禁表 + `limits.firewall`）。"""

    blacklist: List[str]
    blacklist_enabled: bool


class FirewallDecisionConfig(BaseModel):
    """legacy 回显段：历史判定超时（运行期真值在 `services.firewall_v3.interrupt`）。"""

    timeout_ms: int


class FirewallEffectiveConfig(BaseModel):
    """运行期真值段（`config.effective`）：取自 firewall 单例的开关与计数。

    字段与 `server/services/firewall.py::FirewallService.get_stats()` /
    `FirewallConfig` 一一对应；服务不可构造时降级为 `None` + `source="unavailable"`。
    """

    enabled: Optional[bool] = None
    max_messages_per_second: Optional[float] = None
    max_messages_per_minute: Optional[int] = None
    duplicate_threshold: Optional[int] = None
    duplicate_window_seconds: Optional[int] = None
    max_message_length: Optional[int] = None
    patterns_count: Optional[int] = None
    blocked_users_count: Optional[int] = None
    blocklist_size: Optional[int] = None
    source: str  # server.services.firewall.get_firewall_service | unavailable


class FirewallConfig(BaseModel):
    """`GET /api/firewall/config` 的 `config` 段：legacy 回显 + `effective` 真值。

    `enabled` / `rules` 仅在 `config/settings.json#services.firewall` 保存过时出现
    （深合并结果），`rules` 为网络 ACL 语义，与内容防火墙无关，属 legacy 死键。
    """

    llm: FirewallLLMConfig
    blocking: FirewallBlockingConfig
    decision: FirewallDecisionConfig
    enabled: Optional[bool] = None
    rules: Optional[List[str]] = None
    effective: FirewallEffectiveConfig


class InterruptIndependentLLM(BaseModel):
    """独立审核通道（OpenAI 兼容 / Ollama 形态 endpoint）。"""

    enabled: bool
    model: str
    endpoint: str
    polling_interval_ms: int
    timeout_ms: int


class InterruptRules(BaseModel):
    """审核规则附加项：注入命中是否自动回怼、优先用户白名单。"""

    auto_reply_on_interrupt: bool
    priority_users: List[str]


class InterruptConfig(BaseModel):
    """审核调用段（`services.firewall_v3.interrupt`）。

    `mode` 枚举 `main_llm` / `independent_llm`；`timeout_ms` / `concurrency` /
    `batch_window_ms` 为可选覆盖位（缺省分别沿用 `independent_llm.timeout_ms` /
    服务按 4 兜底 / 模块常量 300ms）。
    """

    enabled: bool
    mode: str  # main_llm / independent_llm
    main_llm: Dict[str, Any]  # {enabled: bool, model: str, prompt: str}
    independent_llm: InterruptIndependentLLM
    rules: InterruptRules
    timeout_ms: Optional[int] = None
    concurrency: Optional[int] = None
    batch_window_ms: Optional[int] = None


class BiteConfig(BaseModel):
    """蜜獾反击段：文案生成开关、提示词、静态兜底文案、是否静音原弹幕。"""

    enabled: bool
    prompt: str
    fallback_texts: List[str]
    mute: bool


class CanaryConfig(BaseModel):
    """金丝雀段：哨兵前缀与注入类原因白名单。"""

    enabled: bool
    token_prefix: str
    reasons: List[str]
    warn_on_inconclusive: bool


class SuspectConfig(BaseModel):
    """可疑分级段：用户维度风险分滑窗与升级拉黑时长。"""

    enabled: bool
    score_per_hit: int
    threshold: int
    window_sec: int
    escalate_block_sec: int


class FirewallV3Config(BaseModel):
    """`GET /api/firewall/v3/config` 的 `config` 段（深合并回显 + `effective` 真值）。

    四段均为可选：未在 `config/settings.json#services.firewall_v3` 保存过的段不出现在
    回显里；运行期真值以 `config.effective` 为准（四段齐备且经 `normalize_v3_config`
    钳制，另带 `source` 溯源键；服务不可构造时 `{"source": "unavailable", ...}`）。
    """

    interrupt: InterruptConfig
    bite: Optional[BiteConfig] = None
    canary: Optional[CanaryConfig] = None
    suspect: Optional[SuspectConfig] = None
    effective: Dict[str, Any]


class FirewallStats(BaseModel):
    """`GET /api/firewall/stats` 的 `stats` 段（`FirewallService.get_stats()` 全字段）。

    `blocked_by_reason` / `blocked_by_source` 为分桶计数字典，键集合随运行期命中
    动态生成，不预置固定键。
    """

    enabled: bool
    patterns_count: int
    blocked_users_count: int
    recent_messages_tracked: int
    allowed: int
    blocked: int
    blocked_by_reason: Dict[str, int]
    blocked_by_source: Dict[str, int]
    suspect: int
    llm_timeout: int
    llm_degraded: bool
    injection_detected: int
    patterns_rejected: int
    persist_skipped: int
    blocklist_size: int


class BlocklistItem(BaseModel):
    """单个封禁条目快照。

    `expires_at` 为 Unix 时间戳（秒），`None` 表示永久封禁；`created_at` 恒为时间戳。
    """

    user_id: str
    reason: str
    expires_at: Optional[float] = None
    created_at: float


class AddBlockRequest(BaseModel):
    """`POST /api/firewall/blocklist` 请求体。

    `user_id` 必填且非空（min_length=1）；`duration_sec` 为 `None` 表示永久封禁，
    `<=0` 表示立即过期（下一次判定即视为未封禁）。
    """

    user_id: str
    reason: str = ""
    duration_sec: Optional[int] = None


class DispositionItem(BaseModel):
    """处置留痕条目（`GET /api/firewall/rejected` 的 `items` 元素）。

    `decision` 枚举 `allow` / `suspect` / `block`；`action` 枚举 `pass` / `drop` /
    `withdraw`；`risk` 为 0-100 风险分；`msg_id` 为服务端消息标识（撤回引用键）。
    """

    ts: float
    source: str
    user_id: str
    username: str
    content: str
    reason: str
    decision: str
    risk: int
    action: str
    msg_id: str


# ---------------------------------------------------------------------------
# 防火墙 API 接口
# ---------------------------------------------------------------------------


class FirewallAPI:
    """弹幕防火墙接口契约（配置回显 2 条 + 运营 5 条）。

    统一异常契约（所有方法可能抛出）：
      - ConnectionError_503: 依赖服务（记忆/模型/存储）不可用（503）
      - ValueError_422: 入参校验失败（如 `user_id` 为空串）
      - LookupError_404: 目标不存在（解除不存在的封禁）
      - RuntimeError_500: 内部服务错误
    """

    def get_config(self) -> FirewallConfig:
        """`GET /api/firewall/config` — 防火墙配置回显。

        Returns:
            FirewallConfig: legacy 回显段（llm / blocking / decision，可选 enabled /
                rules）+ `effective` 运行期真值段

        Raises:
            RuntimeError_500: 配置读取失败
        """
        ...

    def get_v3_config(self) -> FirewallV3Config:
        """`GET /api/firewall/v3/config` — 蜜獾策略（v3）配置回显。

        Returns:
            FirewallV3Config: `interrupt` 必有，`bite` / `canary` / `suspect` 仅在
                已保存时出现

        Raises:
            RuntimeError_500: 配置读取失败
        """
        ...

    def get_stats(self) -> FirewallStats:
        """`GET /api/firewall/stats` — 统计快照（放行/拦截/分桶/降级/黑名单计数）。

        Returns:
            FirewallStats: `FirewallService.get_stats()` 全字段

        Raises:
            RuntimeError_500: 统计读取失败
        """
        ...

    def list_blocklist(self) -> List[BlocklistItem]:
        """`GET /api/firewall/blocklist` — 当前有效封禁条目（已过期项惰性清理）。

        Returns:
            List[BlocklistItem]: 按 `created_at` 倒序；空表返回空列表（不报错）

        Raises:
            RuntimeError_500: 读取失败
        """
        ...

    def add_block(self, req: AddBlockRequest) -> BlocklistItem:
        """`POST /api/firewall/blocklist` — 新增/覆盖封禁并返回最新条目。

        Args:
            req: 封禁请求（user_id 必填非空 / reason / duration_sec）

        Returns:
            BlocklistItem: 写入后的条目快照（同 user_id 覆盖旧条目）

        Raises:
            ValueError_422: `user_id` 为空串（Pydantic 校验拦截）
            RuntimeError_500: 写入失败
        """
        ...

    def remove_block(self, user_id: str) -> bool:
        """`DELETE /api/firewall/blocklist/{user_id}` — 解除封禁。

        Args:
            user_id: 目标用户 ID

        Returns:
            bool: 固定 True（不存在时走 404，不返回 False）

        Raises:
            LookupError_404: 该 user_id 不在封禁表中（detail="not_found"）
            RuntimeError_500: 删除失败
        """
        ...

    def list_rejected(
        self,
        limit: int = 50,
        offset: int = 0,
        source: Optional[str] = None,
    ) -> Dict[str, Any]:
        """`GET /api/firewall/rejected` — 处置留痕分页（拦截/可疑全量）。

        边界口径：空库返回空列表不报错；`limit <= 0` 返回空列表；`offset` 超界
        返回空列表。

        Args:
            limit: 每页条数（默认 50）
            offset: 起始偏移（默认 0，负数按 0 处理）
            source: 来源过滤（live / meeting / gate；`None` 表示不过滤）

        Returns:
            Dict[str, Any]: `{"status": "success", "items": [DispositionItem...],
                "total": int}`（`total` 为过滤后总数，非当前页长度）

        Raises:
            RuntimeError_500: 读取失败
        """
        ...
