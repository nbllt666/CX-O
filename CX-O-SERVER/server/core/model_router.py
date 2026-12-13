"""
模型路由器 - 管理多模型配置和客户端

提供多模型支持，包括主模型、摘要模型、记忆模型等
支持模型默认跟随机制
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Optional

import httpx

from server.core.llm.client import (
    LLMClient,
    LLMFactory,
    OllamaClient,
    VLLMClient,
    TRTLLMClient,
)
from server.core.utils import get_shared_http_client
from server.config import ModelConfig, get_settings

logger = logging.getLogger(__name__)


@dataclass
class ModelStatus:
    """模型状态信息"""

    name: str
    available: bool
    last_check: str
    error: Optional[str] = None
    latency_ms: Optional[float] = None
    config: Optional[Dict] = None


class ModelRouter:
    """模型路由器 - 管理多模型客户端"""

    # scene_type → vLLM lora_request（对齐 /v1/chat/completions 的 lora_request 结构）。
    # 真实实现可改为从 adapter_store / 部署端拉取；本表仅为可简单覆盖的落点。
    #
    # 多 adapter 语义（对应 vLLM 多 LoRA 装载的 adapter 名）：
    #   base      日常/默认 → 基础 adapter
    #   streaming 直播节目效果/直播 scene → 直播 adapter
    #   intimate  深夜私密聊天 → 亲密 adapter
    # 保留 P2-T3 的 roleplay / writing / chat 映射以保证向后兼容。
    DEFAULT_SCENE_ADAPTERS: Dict[str, Dict] = {
        "base": {"model": "base-adapter", "lora_weight": 1.0},
        "streaming": {"model": "streaming-adapter", "lora_weight": 1.0},
        "intimate": {"model": "intimate-adapter", "lora_weight": 1.0},
        "roleplay": {"model": "roleplay-adapter", "lora_weight": 1.0},
        "writing": {"model": "writing-adapter", "lora_weight": 1.0},
        "chat": {"model": "chat-adapter", "lora_weight": 1.0},
    }

    def __init__(self):
        self._clients: Dict[str, LLMClient] = {}
        self._status: Dict[str, ModelStatus] = {}
        self._initialized = False
        self._scene_adapters: Dict[str, Dict] = dict(self.DEFAULT_SCENE_ADAPTERS)
        # 可选覆盖：None 表示从 config.evolution.lora_enabled 判定；否则直接采用
        self._lora_enabled_override: Optional[bool] = None

    def resolve_lora_request(self, scene_type: str) -> Optional[Dict]:
        """按 scene_type 解析 vLLM lora_request。

        仅当 LoRA 已启用（config.evolution.lora_enabled=true 且无 override 覆盖）
        且 scene 存在对应 adapter 时返回 lora_request；否则恒返回 None（向后兼容）。

        映射来源优先级：配置覆盖 > DEFAULT_SCENE_ADAPTERS。配置覆盖从
        config.evolution 的可选 adapter 映射节（adapter_mapping / scene_adapters）
        读取；缺省时回退默认映射。

        Args:
            scene_type: 场景类型（如 base / streaming / intimate / roleplay /
                writing / chat；未知 scene 恒返回 None）

        Returns:
            对应 adapter 的 lora_request 字典副本，或 None
        """
        if not self._lora_enabled():
            return None
        adapters = dict(self._scene_adapters)
        adapters.update(self._config_scene_adapters())
        adapter = adapters.get(scene_type)
        if not adapter:
            return None
        return dict(adapter)

    def _config_scene_adapters(self) -> Dict[str, Dict]:
        """从配置读取 scene→adapter 覆盖映射。

        - 优先读 config.evolution.adapter_mapping（独立 adapter 映射节）
        - 其次读 config.evolution.scene_adapters
        - 未配置或结构不符时返回空 dict（向后兼容，不抛异常、不影响默认映射）
        """
        try:
            settings = get_settings()
            evolution = getattr(settings.config, "evolution", None)
            if evolution is None:
                return {}
            raw = getattr(evolution, "adapter_mapping", None) or getattr(
                evolution, "scene_adapters", None
            )
            if not isinstance(raw, dict):
                return {}
            return {
                str(k): dict(v)
                for k, v in raw.items()
                if isinstance(v, dict)
            }
        except Exception:
            logger.warning("读取 scene→adapter 配置映射失败，回退默认映射", exc_info=True)
            return {}

    def _lora_enabled(self) -> bool:
        """判定 LoRA 是否启用：优先 override，否则读取 config.evolution.lora_enabled。"""
        if self._lora_enabled_override is not None:
            return self._lora_enabled_override
        settings = get_settings()
        evolution = getattr(getattr(settings.config, "evolution", None), "lora_enabled", None)
        return bool(evolution)

    async def initialize(self):
        """初始化模型路由器"""
        if self._initialized:
            return

        logger.info("初始化模型路由器...")

        # 初始化所有模型客户端
        model_types = ["main", "summary", "memory", "dream"]

        for model_type in model_types:
            try:
                client = self._create_client(model_type)
                if client:
                    self._clients[model_type] = client
                    logger.info(f"模型客户端已创建: {model_type}")
            except Exception as e:
                logger.error(f"创建模型客户端失败 {model_type}: {e}")

        # 检查所有模型状态
        await self.check_all_status()

        # 预热模型 (加载到内存)
        await self.warmup_models()

        self._initialized = True
        logger.info("模型路由器初始化完成")

    async def warmup_models(self):
        """预热模型，使模型加载到内存中"""
        logger.info("开始预热模型...")
        for model_type, client in self._clients.items():
            if client:
                try:
                    logger.info(f"预热模型 {model_type} ({client.model_name})...")
                    result = await client.chat(
                        messages=[{"role": "user", "content": "hi"}],
                        stream=False
                    )
                    if result.error:
                        logger.warning(f"模型 {model_type} 预热失败: {result.error}")
                    else:
                        logger.info(f"模型 {model_type} 预热成功")
                except Exception as e:
                    logger.warning(f"模型 {model_type} 预热异常: {e}")
        logger.info("模型预热完成")

    def _create_client(self, model_type: str) -> Optional[LLMClient]:
        """创建指定类型的模型客户端"""
        config = get_settings().config.models.get_model_config(model_type)

        if not config:
            logger.warning(f"未找到模型配置: {model_type}")
            return None

        provider = config.provider.lower()

        if provider == "ollama":
            return OllamaClient(
                host=config.host,
                model=config.model,
                temperature=config.temperature,
                max_tokens=config.max_tokens,
                api_key=getattr(config, "api_key", None),
                top_p=getattr(config, "top_p", None),
            )
        elif provider == "vllm":
            return VLLMClient(
                host=config.host,
                model=config.model,
                temperature=config.temperature,
                max_tokens=config.max_tokens,
                context_window=getattr(config, "context_window", 32768),
                top_p=getattr(config, "top_p", None),
            )
        elif provider == "trtllm":
            return TRTLLMClient(
                host=config.host,
                model=config.model,
                temperature=config.temperature,
                max_tokens=config.max_tokens,
                api_key=getattr(config, "api_key", None),
            )
        elif provider == "cxs":
            # CX-S 与 vLLM 同为 OpenAI 兼容端点，不新建第 4 个 client 类：经 LLMFactory
            # 复用 VLLMClient(steer_capable=True)，使其 `supports_steer=True`，请求体
            # 恒带顶层 steer（缺省 null）。工厂缓存键并入 provider 与 steer 能力位，
            # 同 host/model 的 vllm 与 cxs 实例不会互串。
            return LLMFactory.create_client(
                "cxs",
                host=config.host,
                model=config.model,
                temperature=config.temperature,
                max_tokens=config.max_tokens,
                context_window=getattr(config, "context_window", 32768),
                top_p=getattr(config, "top_p", None),
            )
        else:
            logger.warning(f"不支持的模型提供商: {provider}")
            return None

    def get_client(self, model_type: str = "main") -> Optional[LLMClient]:
        """获取指定类型的模型客户端

        Args:
            model_type: 模型类型 (main, summary, memory, dream)

        Returns:
            LLMClient实例或None
        """
        model_type = model_type.lower()
        # 客户端在 initialize()/reload_clients() 时已按 get_model_config() 解析后的
        # 配置逐类型创建，defaults 跟随已在创建阶段落地，此处直接返回对应客户端即可。
        return self._clients.get(model_type)

    def get_config(self, model_type: str = "main") -> Optional[ModelConfig]:
        """获取指定类型的模型配置

        Args:
            model_type: 模型类型 (main, summary, memory, dream)

        Returns:
            ModelConfig实例或None
        """
        settings = get_settings()
        return settings.config.models.get_model_config(model_type)

    async def check_status(self, model_type: str) -> ModelStatus:
        """检查指定模型的状态

        Args:
            model_type: 模型类型

        Returns:
            ModelStatus状态对象
        """
        config = self.get_config(model_type)
        if not config:
            status = ModelStatus(
                name=model_type,
                available=False,
                last_check=datetime.now().isoformat(),
                error="配置不存在",
            )
            self._status[model_type] = status
            return status

        start_time = datetime.now()
        error_msg = None
        available = False

        try:
            # 根据提供商检查连接
            provider = config.provider.lower()

            if provider == "ollama":
                client = get_shared_http_client()
                response = await client.get(f"{config.host}/api/tags", timeout=10.0)
                available = response.status_code == 200
                if not available:
                    error_msg = f"HTTP {response.status_code}"

            elif provider == "vllm":
                client = get_shared_http_client()
                response = await client.get(f"{config.host}/health", timeout=10.0)
                available = response.status_code == 200
                if not available:
                    error_msg = f"HTTP {response.status_code}"

            elif provider == "trtllm":
                client = get_shared_http_client()
                response = await client.get(f"{config.host}/health", timeout=10.0)
                available = response.status_code == 200
                if not available:
                    error_msg = f"HTTP {response.status_code}"
            else:
                error_msg = f"不支持的提供商: {provider}"

        except httpx.ConnectError as e:
            error_msg = f"连接失败: {e}"
        except httpx.TimeoutException:
            error_msg = "连接超时"
        except Exception as e:
            error_msg = str(e)

        # 计算延迟
        latency = (datetime.now() - start_time).total_seconds() * 1000

        status = ModelStatus(
            name=model_type,
            available=available,
            last_check=datetime.now().isoformat(),
            error=error_msg,
            latency_ms=round(latency, 2),
            config={"provider": config.provider, "host": config.host, "model": config.model},
        )

        self._status[model_type] = status

        if available:
            logger.info(f"模型 {model_type} 可用 (延迟: {latency:.2f}ms)")
        else:
            logger.warning(f"模型 {model_type} 不可用: {error_msg}")

        return status

    async def check_all_status(self) -> Dict[str, ModelStatus]:
        """检查所有模型的状态

        Returns:
            所有模型状态字典
        """
        model_types = ["main", "summary", "memory", "dream"]

        for model_type in model_types:
            await self.check_status(model_type)

        return self._status

    def get_model_info(self, model_type: str = "main") -> Dict[str, Any]:
        """获取模型信息

        Args:
            model_type: 模型类型

        Returns:
            模型信息字典
        """
        config = self.get_config(model_type)
        status = self._status.get(model_type)

        if not config:
            return {"error": "配置不存在"}

        info = {
            "type": model_type,
            "provider": config.provider,
            "host": config.host,
            "port": config.port,
            "model": config.model,
            "temperature": config.temperature,
            "max_tokens": config.max_tokens,
            "timeout": config.timeout,
        }

        if status:
            info["status"] = {
                "available": status.available,
                "last_check": status.last_check,
                "error": status.error,
                "latency_ms": status.latency_ms,
            }

        # 检查是否跟随其他模型（仅未显式配置的模型才标记 follows）
        target = get_settings().config.models.resolve_target(model_type)
        if target != model_type:
            info["follows"] = target

        return info

    def get_all_models_info(self) -> Dict[str, Dict[str, Any]]:
        """获取所有模型信息

        Returns:
            所有模型信息字典
        """
        return {
            "main": self.get_model_info("main"),
            "summary": self.get_model_info("summary"),
            "memory": self.get_model_info("memory"),
            "dream": self.get_model_info("dream"),
        }

    async def reload_clients(self):
        """按当前配置重建所有模型客户端（配置热更新）。

        用于 LLM 配置变更后即时生效，无需重启服务。逐节 try-except，
        单节失败保留旧客户端可继续使用（尽力挽救），不中断整体重建。
        """
        model_types = ["main", "summary", "memory", "dream"]
        new_clients: Dict[str, LLMClient] = {}

        for model_type in model_types:
            try:
                client = self._create_client(model_type)
                if client:
                    new_clients[model_type] = client
                    logger.info(f"模型客户端已重建: {model_type}")
            except Exception as e:
                logger.error(f"重建模型客户端失败 {model_type}: {e}")

        # 保留旧客户端：仅替换成功重建的部分，避免重建失败导致完全不可用
        for model_type in model_types:
            if model_type not in new_clients and model_type in self._clients:
                new_clients[model_type] = self._clients[model_type]

        self._clients = new_clients
        self._status.clear()
        await self.check_all_status()
        logger.info("模型客户端已按最新配置重建")

    async def close(self):
        """关闭模型路由器"""
        logger.info("关闭模型路由器...")
        self._clients.clear()
        self._status.clear()
        self._initialized = False
        logger.info("模型路由器已关闭")


# 全局模型路由器实例
model_router = ModelRouter()
