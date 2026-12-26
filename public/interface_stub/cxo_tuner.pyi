"""CXOTuner 接口契约存根。

定义 CXO-Tuner 自适应微调服务的接口签名 + 数据模型。
实现必须严格匹配此存根定义的签名，否则契约测试不通过。

服务职责：
  - 收集偏好反馈（live_danmaku/judge/distillation 三类来源）
  - 维护 DPO 数据集统计（来源分布 / 正负比例 / 锚点数量）
  - 空闲窗口 / 在线触发 LoRA 训练并产出适配器
  - 管理适配器（列出 / 删除 / 路由应用到在线 vLLM）

数据模型对齐 public/schema/ 下契约：
  - cxo_tuner_feedback.schema.json      -> FeedbackIn
  - cxo_tuner_dpo_dataset.schema.json   -> DatasetStats 统计口径
  - cxo_tuner_config.schema.json        -> 服务自身配置（不含接口签名）

@version 1.2.0
@changelog v1.2.0（MINOR，spec harden-danmaku-firewall-honeybadger 契约遗留收尾）：新增
    「CX-O 侧代理响应模型」段——ConversationSample / ConversationsResponse /
    DatasetStatsResponse / FeedbackForwardResponse / TrainStatusResponse /
    AdapterListResponse / AdapterDeleteResponse / JudgeBuildProxyResponse 八个信封模型
    （与 `server/api/routers/tuner.py` 同名 Pydantic 模型 1:1 对应），并给
    `ApplyAdapterResponse` 追加代理侧两个可选字段 `lora_enabled` / `rollback`
    （上游 ApplyAdapterResponse 为字段子集，向后兼容）。对账表 A-2 / I-18 的
    「响应模型契约无实现」由此收敛：契约声明与实现同一批模型名。
@changelog v1.1.1（PATCH，Task 7A）：`build_judge` 注明 CX-O 侧新增的最小代理端点
    `POST /api/v1/tuner/judge/build`（server/api/routers/tuner.py，转发至 CXO-Tuner
    `POST /api/v1/judge/build`，响应包 `{"status","judge": JudgeBuildResponse}`）；
    契约本身未变——该端点在 CXO-Tuner `tuner/api/routes.py:259` 一直真实存在，
    对账表 A-1 的「契约无实现」实为 CX-O 代理入口缺失。
@changelog v1.1.0 补 POST /judge/build 端点声明与 JudgeBuildSample/JudgeBuildRequest/
    JudgeBuildResponse 类型（对照 tuner/api/routes.py:242 与 tuner/models.py 实现，
    已获人类显式授权的契约修正）
@see public/schema/cxo_tuner_feedback.schema.json
@see public/schema/cxo_tuner_dpo_dataset.schema.json
@see public/schema/cxo_tuner_config.schema.json
@see public/config_template/cxo_tuner_config.schema.json
"""

from typing import Any, Dict, List, Optional

from pydantic import BaseModel

__all__ = [
    "FeedbackIn",
    "FeedbackResponse",
    "DatasetStats",
    "TrainTriggerRequest",
    "TrainStatus",
    "AdapterInfo",
    "ApplyAdapterResponse",
    "JudgeBuildSample",
    "JudgeBuildRequest",
    "JudgeBuildResponse",
    "ConversationSample",
    "ConversationsResponse",
    "DatasetStatsResponse",
    "FeedbackForwardResponse",
    "TrainStatusResponse",
    "AdapterListResponse",
    "AdapterDeleteResponse",
    "JudgeBuildProxyResponse",
    "CXOTunerAPI",
]

# ---------------------------------------------------------------------------
# 请求 / 响应模型
# ---------------------------------------------------------------------------


class FeedbackIn(BaseModel):
    """单条偏好反馈输入。字段与 cxo_tuner_feedback.schema.json 一致。

    source 枚举：live_danmaku / judge / distillation。
    root 额外字段禁止（additionalProperties=false）。
    """
    prompt: str
    response_chosen: str
    response_rejected: str
    source: str  # enum: live_danmaku / judge / distillation
    timestamp: str  # ISO 8601 date-time
    session_id: Optional[str] = None
    quality_score: Optional[float] = None  # 0-1
    metadata: Optional[Dict[str, Any]] = None


class FeedbackResponse(BaseModel):
    """提交反馈后的服务响应。"""
    feedback_id: str
    accepted: bool
    reason: str


class DatasetStats(BaseModel):
    """DPO 数据集统计视图。覆盖 dpo_dataset 记录集合的聚合口径。"""
    total: int
    source_breakdown: Dict[str, int]  # key=live_danmaku/judge/distillation
    positive_ratio: float  # 0-1，正样本（chosen 被采纳）占比
    negative_ratio: float  # 0-1，负样本（rejected）占比
    anchor_count: int  # anchor=True 的记录数


class TrainTriggerRequest(BaseModel):
    """触发训练请求。base_model 为空时回退配置 base_model。"""
    base_model: Optional[str] = None
    epochs: int
    sample_ratio: float  # 0-1，训练样本比例
    anchor_ratio: float  # 0-1，锚点样本占比
    job_id: str


class TrainStatus(BaseModel):
    """训练任务状态。"""
    job_id: str
    status: str  # enum: idle / running / completed / failed
    progress: float  # 0-1
    loss_curve: List[float]
    memory_usage_mb: int
    error: Optional[str] = None


class AdapterInfo(BaseModel):
    """训练产物（LoRA 适配器）元信息。"""
    id: str
    name: str
    created_at: str  # ISO 8601 date-time
    base_model: str
    epochs: int
    size_bytes: int


class ApplyAdapterResponse(BaseModel):
    """路由应用适配器到在线模型的响应。

    上游（CXO-Tuner `POST /adapters/{id}/apply`）返回前三个字段；CX-O 侧代理
    （`server/api/routers/tuner.py::apply_adapter`）另附 `lora_enabled` / `rollback`
    （Phase1 骨架阶段记录应用意图，不真实切换 llm）。
    """
    adapter_id: str
    applied: bool
    detail: Optional[str] = None
    lora_enabled: Optional[bool] = None  # CX-O 代理侧追加：evolution.lora_enabled 快照
    rollback: Optional[Dict[str, Any]] = None  # CX-O 代理侧追加：previous_llm_host/previous_llm_port


class JudgeBuildSample(BaseModel):
    """单条会话历史样本：同一 prompt 的多个候选回复（对齐 tuner/models.py）。"""
    prompt: str
    responses: List[str] = []
    session_id: Optional[str] = None


class JudgeBuildRequest(BaseModel):
    """触发 judge 批量构建 DPO 的请求（POST /judge/build）。"""
    samples: List[JudgeBuildSample]
    character_card_hint: Optional[str] = None


class JudgeBuildResponse(BaseModel):
    """judge 批量构建的结果摘要。audit 为 judge 明细列表（供日志/审计）。"""
    built: int
    skipped: int
    total_samples: int
    audit: List[Dict[str, Any]]


# ---------------------------------------------------------------------------
# CX-O 侧代理响应模型（POST/GET /api/v1/tuner/*，实现与本文同名同字段）
#   CX-O 端点为**代理**：上游对象（train/judge/feedback/adapters 元素）原样透传，
#   故这些字段声明为 Optional[Dict[str, Any]] / List[Dict[str, Any]]，响应模型不裁剪。
# ---------------------------------------------------------------------------


class ConversationSample(BaseModel):
    """会话历史样本（`GET /api/v1/tuner/conversations` 的 conversations 元素）。"""
    session_id: str
    prompt: str  # 该会话最后一条 user 消息
    responses: List[str] = []  # 该会话全部 assistant 回复


class ConversationsResponse(BaseModel):
    """`GET /api/v1/tuner/conversations` 响应。"""
    status: str  # success
    conversations: List[ConversationSample] = []


class DatasetStatsResponse(BaseModel):
    """`GET /api/v1/tuner/stats` 响应：Tuner 不可达时为 degraded + 零值默认。"""
    status: str  # success | degraded
    stats: DatasetStats


class FeedbackForwardResponse(BaseModel):
    """`POST /api/v1/tuner/feedback` 响应（feedback 为上游 FeedbackResponse 原样返回）。"""
    status: str  # success
    forwarded: bool
    feedback: Optional[Dict[str, Any]] = None


class TrainStatusResponse(BaseModel):
    """`POST /api/v1/tuner/train/trigger` 与 `GET /api/v1/tuner/train/status` 响应。"""
    status: str  # success
    train: Optional[Dict[str, Any]] = None  # 上游 TrainStatus 原样返回


class AdapterListResponse(BaseModel):
    """`GET /api/v1/tuner/adapters` 响应：Tuner 不可达时为 degraded + 空列表。"""
    status: str  # success | degraded
    adapters: List[Dict[str, Any]] = []


class AdapterDeleteResponse(BaseModel):
    """`DELETE /api/v1/tuner/adapters/{adapter_id}` 响应：Tuner 不可达时 deleted=false。"""
    status: str  # success | degraded
    deleted: bool
    adapter_id: str


class JudgeBuildProxyResponse(BaseModel):
    """`POST /api/v1/tuner/judge/build` 响应（judge 为上游 JudgeBuildResponse 原样返回）。"""
    status: str  # success
    judge: Optional[Dict[str, Any]] = None


# ---------------------------------------------------------------------------
# CXO-Tuner API 接口
# ---------------------------------------------------------------------------


class CXOTunerAPI:
    """CXOTuner 接口契约。

    统一异常契约（所有方法可能抛出）：
      - ConnectionError_503: 上游 vLLM / 裁判模型 / 存储端点不可用（503）
      - ValueError_422: 输入无效、校验失败（422）
      - RuntimeError_500: 内部服务错误、训练或文件操作失败（500）
    """

    def health(self) -> Dict[str, Any]:
        """健康检查。

        Returns:
            状态字典（含 status、服务版本等）

        Raises:
            ConnectionError_503: 依赖端点不可达
            RuntimeError_500: 服务内部异常
        """
        ...

    def submit_feedback(self, feedback: FeedbackIn) -> FeedbackResponse:
        """提交一条偏好反馈。

        Args:
            feedback: 偏好反馈（对齐 cxo_tuner_feedback.schema.json）

        Returns:
            FeedbackResponse: 反馈入库结果（feedback_id + accepted + reason）

        Raises:
            ConnectionError_503: 存储端点不可用
            ValueError_422: feedback 校验失败（缺必填 / 类型 / 枚举错误）
            RuntimeError_500: 写入失败
        """
        ...

    def get_dataset_stats(self) -> DatasetStats:
        """获取 DPO 数据集统计视图。

        Returns:
            DatasetStats: total / source_breakdown / positive_ratio /
                negative_ratio / anchor_count 聚合结果

        Raises:
            ConnectionError_503: 存储端点不可用
            RuntimeError_500: 统计计算失败
        """
        ...

    def trigger_train(self, req: TrainTriggerRequest) -> TrainStatus:
        """触发 LoRA 训练任务。

        Args:
            req: 训练请求（base_model 可选回退配置默认）

        Returns:
            TrainStatus: 初始 running 状态与 job_id

        Raises:
            ConnectionError_503: 训练运行环境不可用
            ValueError_422: req 校验失败（epochs/ratio 越界、job_id 重复）
            RuntimeError_500: 训练启动失败
        """
        ...

    def get_train_status(self, job_id: str) -> TrainStatus:
        """查询训练任务状态。

        Args:
            job_id: 训练任务 ID

        Returns:
            TrainStatus: 当前训练进度 / loss_curve / 显存占用

        Raises:
            ConnectionError_503: 任务服务不可用
            ValueError_422: job_id 不存在
            RuntimeError_500: 状态读取失败
        """
        ...

    def list_adapters(self) -> List[AdapterInfo]:
        """列出全部训练产物适配器。

        Returns:
            List[AdapterInfo]: 适配器元信息列表

        Raises:
            ConnectionError_503: 产物存储不可用
            RuntimeError_500: 列表读取失败
        """
        ...

    def delete_adapter(self, id: str) -> bool:
        """删除一个适配器产物。

        Args:
            id: 适配器 ID

        Returns:
            bool: 是否已删除

        Raises:
            ConnectionError_503: 产物存储不可用
            ValueError_422: id 不存在
            RuntimeError_500: 删除失败
        """
        ...

    def apply_adapter(self, id: str) -> ApplyAdapterResponse:
        """路由应用适配器到在线 vLLM。

        Args:
            id: 适配器 ID

        Returns:
            ApplyAdapterResponse: 应用结果（adapter_id + applied + detail）

        Raises:
            ConnectionError_503: vLLM 端点不可达 / 换装失败
            ValueError_422: id 不存在或与配置 base_model 不匹配
            RuntimeError_500: 应用过程内部异常
        """
        ...

    def build_judge(self, req: JudgeBuildRequest) -> JudgeBuildResponse:
        """历史对话→DPO 自动构建（POST /judge/build，对齐 routes.py:259）。

        CXO-Tuner 侧实现：`CXO-Tuner/tuner/api/routes.py::judge_build`（response_model=
        JudgeBuildResponse）；CX-O 侧代理入口：`POST /api/v1/tuner/judge/build`
        （server/api/routers/tuner.py，响应包一层 `{"status","judge": JudgeBuildResponse}`，
        evolution 未启用或 Tuner 不可达时 503）。

        输入会话历史样本（同一 prompt 的多个候选回复）+ 可选角色人设提示，触发
        LLM-as-a-Judge 批量比较并产出 source=judge 的 DPO 记录写入数据集。

        Args:
            req: JudgeBuildRequest（samples + 可选 character_card_hint）

        Returns:
            JudgeBuildResponse: 构建条数 built / 跳过条数 skipped /
                total_samples 与 judge 明细摘要 audit（供审计）

        Raises:
            ConnectionError_503: 裁判模型端点不可用
            ValueError_422: samples 校验失败（空 responses 等）
            RuntimeError_500: 构建或写入数据集失败
        """
        ...