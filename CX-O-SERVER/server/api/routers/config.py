"""配置管理 REST 端点——提供前端限制、运行时配置等查询与更新接口。"""
from fastapi import APIRouter, Depends, HTTPException, Request
from typing import Any, Dict, Optional
import json
import threading
from pathlib import Path

from pydantic import BaseModel

from server.core.logging_config import get_contextual_logger
from server.config import get_settings, atomic_write_json
from server.core.utils import deep_merge, run_io
from server.api.routers.admin import verify_admin_api_key
from server.core.websocket import get_websocket_manager

router = APIRouter()
logger = get_contextual_logger(__name__)

# 项目根（CX-O-SERVER），基于文件位置解析，避免依赖运行时工作目录
_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent

# settings.json 读改写（RMW）串行化锁：保护本文件内各端点对
# config/settings.json 的 读→改→写 复合操作，避免并发请求交叉覆盖。
# 用 RLock 而非 Lock：_save_services_config 自身也持锁（节级合并需读再写），
# 而 _update_services_section_locked 已在持锁区内调用它，同线程重入不可死锁。
_SETTINGS_RW_LOCK = threading.RLock()

# audio 节可写入 UnifiedConfig.tts 的字段（engine 为 legacy 只读标识，TTSConfig 无此字段）
_AUDIO_TTS_FIELDS = (
    "ref_audio_path", "ref_text", "speed", "cross_fade_duration",
    "emotion_enabled", "effects_enabled",
)


class SenseVoiceStreamingConfigRequest(BaseModel):
    """SenseVoice Streaming 配置请求体"""

    chunk_size: Optional[int] = None
    hop_size: Optional[int] = None
    look_back: Optional[int] = None


def _get_services_config() -> Dict[str, Any]:
    """从 UnifiedConfig 读取运行期服务配置（收敛自 legacy config/settings.json）。

    维持对外 ``{"services": {...}}`` 响应结构兼容。当前 UnifiedConfig 仅
    ``services.sensevoice_streaming`` 节可直接映射；danmaku/firewall/firewall_v3/vad
    等节在 UnifiedConfig 尚无专有 Pydantic 模型，缺省返回空容器并交由调用方回退
    内置默认配置（后续由 s0201 补全省级契约后落地）。

    第五轮 M9：叠加 ``_save_services_config`` 落盘的 legacy 文件中的非权威节
    （danmaku/firewall/vad 等），使 POST /config/services 保存的内容可回读
    （读写自洽）；sensevoice_streaming 始终以 UnifiedConfig 为权威。
    """
    services_data: Dict[str, Any] = {"services": {}}
    try:
        cfg = get_settings().config
        sv = cfg.services.sensevoice_streaming
        if sv is not None:
            services_data["services"]["sensevoice_streaming"] = {
                "chunk_size": sv.chunk_size,
                "hop_size": sv.hop_size,
                "look_back": sv.look_back,
            }
    except Exception:
        # UnifiedConfig 不可用或无对应节时，回退为空，由调用方回退默认配置
        pass
    try:
        saved_file = _PROJECT_ROOT / "config" / "settings.json"
        if saved_file.exists():
            saved_services = json.loads(saved_file.read_text(encoding="utf-8")).get(
                "services", {}
            )
            for key in ("danmaku", "firewall", "firewall_v3", "vad", "asr", "tts", "audio"):
                if key in saved_services:
                    services_data["services"][key] = saved_services[key]
    except Exception:
        pass
    return services_data


def _save_services_config(config_data: Dict[str, Any]) -> None:
    """保存服务配置到 config/settings.json（原子写，避免半写损坏）。

    调用方传入的通常只有 ``{"services": {...}}`` 结构（``_get_services_config``
    的返回值），直接整文件覆盖会把 settings.json 顶层其他键（``tts`` 等）与
    未提及的 services 子节永久抹除。故此处做「读现文件 → 仅合并传入的
    services 各节（未提及的顶层键与子节原样保留）→ 原子写回」。

    全程持 ``_SETTINGS_RW_LOCK``（RLock，允许调用方已在持锁区内重入），
    与 ``_update_audio_section_locked`` 等 settings.json 写入方互斥。
    """
    config_file = _PROJECT_ROOT / "config" / "settings.json"
    with _SETTINGS_RW_LOCK:
        existing: Dict[str, Any] = {}
        if config_file.exists():
            try:
                with open(config_file, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    existing = loaded
            except Exception as e:
                logger.warning(f"读取服务配置失败，按空配置合并: {e}")

        incoming_services = config_data.get("services")
        if not isinstance(incoming_services, dict):
            incoming_services = {}
        existing_services = existing.get("services")
        if not isinstance(existing_services, dict):
            existing_services = {}

        merged = dict(existing)
        merged["services"] = deep_merge(existing_services, incoming_services)
        atomic_write_json(str(config_file), merged)


def _sync_tts_runtime(section_data: Dict[str, Any]) -> bool:
    """把 audio 节同步进 UnifiedConfig 的 ``config.tts`` 并落盘 config.json。

    运行时 ``audio._load_tts_config`` 与 GET /config 均读 ``get_settings().config.tts``，
    仅写 legacy ``config/settings.json`` 会让写入后 GET 回显旧值、热更新静默失效。
    返回是否实际写了字段（配置缺少 tts 节时不写、不落盘）。
    """
    settings = get_settings()
    tts = getattr(settings.config, "tts", None)
    if tts is None:
        return False
    changed = False
    for key in _AUDIO_TTS_FIELDS:
        if key in section_data:
            setattr(tts, key, section_data[key])
            changed = True
    if changed:
        settings.save_config()
    return changed


def _update_audio_section_locked(config_file: Path, section_data: Dict[str, Any]) -> None:
    """PUT /config audio 节持锁 RMW：读→改→写 settings.json 的 tts 节。

    由 async 端点经 run_io 卸载到 IO 线程池执行——threading.Lock 随函数体进入
    工作线程获取/释放，锁语义与原同步块等价，同步文件 IO 不再阻塞事件循环；
    写失败留痕 warning 后继续（与原同步块一致，不冒泡）。
    """
    with _SETTINGS_RW_LOCK:
        config_data = {}
        if config_file.exists():
            try:
                with open(config_file, "r", encoding="utf-8") as f:
                    config_data = json.load(f)
            except Exception as e:
                logger.warning(f"读取服务配置失败: {e}")

        if "tts" not in config_data:
            config_data["tts"] = {}

        tts_config = config_data["tts"]
        for key in ['ref_audio_path', 'ref_text', 'speed', 'cross_fade_duration',
                   'emotion_enabled', 'effects_enabled']:
            if key in section_data:
                tts_config[key] = section_data[key]

        try:
            atomic_write_json(str(config_file), config_data)
        except Exception as e:
            logger.warning(f"保存音频配置到文件失败: {e}")


def _update_audio_config_locked(config_file: Path, data: Dict[str, Any]) -> None:
    """POST /config/audio 持锁 RMW：读→改→写 settings.json 的 tts 节（多 engine 键）。

    由 async 端点经 run_io 卸载到 IO 线程池执行（锁语义不变）；写失败向上
    冒泡由端点统一兜底（与原同步块一致）。
    """
    with _SETTINGS_RW_LOCK:
        config_data = {}
        if config_file.exists():
            try:
                with open(config_file, "r", encoding="utf-8") as f:
                    config_data = json.load(f)
            except Exception as e:
                logger.warning(f"读取服务配置失败: {e}")
        if "tts" not in config_data:
            config_data["tts"] = {}
        tts_config = config_data["tts"]
        for key in ['ref_audio_path', 'ref_text', 'speed', 'cross_fade_duration',
                     'emotion_enabled', 'effects_enabled', 'engine']:
            if key in data:
                tts_config[key] = data[key]
        atomic_write_json(str(config_file), config_data)


def _update_services_section_locked(section_data: Dict[str, Any], service_keys: tuple) -> None:
    """services 节持锁 RMW：读→改→写 settings.json，全程持 _SETTINGS_RW_LOCK。

    由 async 端点经 run_io 卸载到 IO 线程池执行（锁语义不变）。service_keys
    为允许写入的 services 顶层键集合（PUT /config live 与 POST /config/services
    的可写键不同，由调用方传入，写入顺序与原同步块一致）。
    """
    with _SETTINGS_RW_LOCK:
        services_data = _get_services_config()
        if "services" not in services_data:
            services_data["services"] = {}

        services = services_data["services"]

        for key in service_keys:
            if key in section_data:
                services[key] = section_data[key]

        if 'sensevoice_streaming' in section_data:
            sv_data = section_data['sensevoice_streaming']
            if 'sensevoice_streaming' not in services:
                services['sensevoice_streaming'] = _get_default_sensevoice_config()
            for key in ['chunk_size', 'hop_size', 'look_back']:
                if key in sv_data:
                    services['sensevoice_streaming'][key] = sv_data[key]

        _save_services_config(services_data)


def _get_default_sensevoice_config() -> Dict[str, Any]:
    """获取 SenseVoice Streaming 默认配置（与 UnifiedConfig.SenseVoiceStreamingConfig
    缺省值对齐，第五轮 M9：old 512/4 与运行时 800/8000 不一致导致流式行为漂移）。"""
    return {
        "chunk_size": 1024,
        "hop_size": 800,
        "look_back": 8000
    }


@router.get("/config/limits")
async def get_frontend_limits():
    """获取前端限制配置"""
    settings = get_settings()
    return settings.config.limits.frontend.model_dump()


@router.get("/config")
async def get_unified_config():
    """获取统一配置 - 对应 Gateway 的 GET /api/config"""
    from server.api.routers.audio import _load_tts_config
    from server.config import get_settings
    settings = get_settings()

    try:
        audio_config = _load_tts_config()
    except Exception:
        audio_config = {
            "ref_audio_path": "",
            "ref_text": "",
            "speed": 1.0,
            "cross_fade_duration": 0.15,
            "emotion_enabled": True,
            "effects_enabled": True,
        }

    services_config = await run_io(_get_services_config)

    vector_config = {
        # 前端约定：weaviate 后端需区分嵌入式/独立部署，映射为复合标识
        "backend": "weaviate_embedded" if settings.config.memory.weaviate.embedded else settings.config.memory.vector_backend,
        "vector_size": settings.config.memory.weaviate.vector_size,
        "weaviate_host": settings.config.memory.weaviate.host,
        "weaviate_port": settings.config.memory.weaviate.port,
        # #33（差异审查登记）: 已移除陈旧 chroma 字面量（data/chroma_db /
        # memory_vectors）——真实后端为 weaviate，旧值会误导前端/管理端。
        "embedding_provider": settings.config.memory.embedding_provider,
        "embedding_model": settings.config.memory.embedding_model,
        "embedding_api_base": settings.config.memory.embedding_api_base,
        "embedding_api_key": settings.config.memory.embedding_api_key or "",
    }

    return {
        "status": "success",
        "config": {
            "audio": audio_config,
            "vector": vector_config,
            "llm": {
                "provider": settings.config.llm.provider,
                "model": settings.config.llm.model,
                "host": settings.config.llm.host,
                # 各模型槽位（main/summary/memory）的完整配置，供前端设置页回显
                "models": {
                    key: {
                        "provider": getattr(mc, "provider"),
                        "model": getattr(mc, "model"),
                        "host": getattr(mc, "host"),
                        # 用户裁决（20260828_模块0_GETconfig回显apikey.md）：明文回显
                        "api_key": getattr(mc, "api_key", None) or "",
                    }
                    for key, mc in (
                        ("main", settings.config.models.main),
                        ("summary", settings.config.models.summary),
                        ("memory", settings.config.models.memory),
                    )
                },
                # 类型映射默认值（如 {"summary": "main", "memory": "main"}）
                "defaults": dict(settings.config.models.defaults),
                # 采样参数（取自主模型配置）
                "params": {
                    "temperature": settings.config.models.main.temperature,
                    "maxTokens": settings.config.models.main.max_tokens,
                    "topP": getattr(settings.config.models.main, "top_p", None),
                    "timeout": settings.config.models.main.timeout,
                },
            },
            "system": {
                "debug": settings.config.system.debug,
                "log_level": settings.config.system.log_level,
            },
            "live": services_config.get("services", {})
        }
    }


async def _apply_and_broadcast(request: Request, section: str, section_data: Dict[str, Any]) -> Dict[str, Any]:
    """配置节保存后：应用热更新并广播变更事件。

    Returns:
        {"applied": bool, "requires_restart": bool}
    """
    from server.config_hot_reload import apply_section, broadcast_config_changed

    model_router = getattr(getattr(request.app.state, "services", None), "model_router", None)
    result = await apply_section(section, section_data, model_router)
    await broadcast_config_changed(get_websocket_manager(), section, result["requires_restart"])
    return result


async def _apply_llm_section(request: Request, section_data: Dict[str, Any]) -> Dict[str, Any]:
    """LLM 配置节核心落盘逻辑（C6：PUT /config llm 分支与 legacy POST /config/llm 共用）。

    前端提交的 models 结构（main/summary/memory）映射到 config.models，
    使 ModelRouter.reload_clients() 能按新配置重建客户端（热更新真实生效）。
    """
    from server.config import get_settings
    settings = get_settings()

    models_data = section_data.get("models")
    if isinstance(models_data, dict):
        for key in ("main", "summary", "memory"):
            entry = models_data.get(key)
            if not isinstance(entry, dict):
                continue
            model_cfg = getattr(settings.config.models, key, None)
            if model_cfg is None:
                continue
            if "provider" in entry:
                model_cfg.provider = entry["provider"]
            if "model" in entry:
                model_cfg.model = entry["model"]
            if "host" in entry:
                model_cfg.host = entry["host"]
            if "api_key" in entry:
                # 空字符串归一化为 None，避免配置文件残留空密钥
                model_cfg.api_key = entry["api_key"] or None

    # model_defaults：summary/memory 的类型映射默认值（如 {"summary": "main"}）
    model_defaults = section_data.get("model_defaults")
    if isinstance(model_defaults, dict):
        defaults = dict(settings.config.models.defaults)
        for key in ("summary", "memory"):
            if key in model_defaults:
                defaults[key] = model_defaults[key]
        settings.config.models.defaults = defaults

    # llm_params：采样参数同时落到 llm 节与 models.main，供前端与客户端共用
    llm_params = section_data.get("llm_params")
    if isinstance(llm_params, dict):
        if "temperature" in llm_params:
            settings.config.llm.temperature = llm_params["temperature"]
            settings.config.models.main.temperature = llm_params["temperature"]
        if "maxTokens" in llm_params:
            settings.config.llm.max_tokens = llm_params["maxTokens"]
            settings.config.models.main.max_tokens = llm_params["maxTokens"]
        if "topP" in llm_params:
            settings.config.models.main.top_p = llm_params["topP"]
        if "timeout" in llm_params:
            settings.config.models.main.timeout = llm_params["timeout"]

    if "provider" in section_data:
        settings.config.llm.provider = section_data["provider"]
    if "model" in section_data:
        settings.config.llm.model = section_data["model"]
    if "host" in section_data:
        settings.config.llm.host = section_data["host"]

    settings.save_config()
    logger.info("LLM配置已更新")
    return await _apply_and_broadcast(request, "llm", section_data)


@router.put("/config")
async def update_unified_config(request: Request, _: bool = Depends(verify_admin_api_key)):
    """更新统一配置 - 对应 Gateway 的 POST /api/config"""
    from server.config import get_settings
    settings = get_settings()

    try:
        data = await request.json()
        section = data.get("section")
        section_data = data.get("data", {})

        if not section:
            raise HTTPException(status_code=400, detail="Missing section")

        if section == "audio":
            config_file = _PROJECT_ROOT / "config" / "settings.json"

            # RMW 串行化：读→改→写全程持锁（经 run_io 卸载到 IO 线程池执行，
            # threading.Lock 随辅助函数进入工作线程，锁语义不变），避免并发请求交叉覆盖 settings.json
            await run_io(_update_audio_section_locked, config_file, section_data)

            # 运行时真相源同步：audio._load_tts_config 与 GET /config 均读
            # get_settings().config.tts，仅落 legacy settings.json 会导致改完回显旧值、
            # 热更新静默失效（_apply_and_broadcast 却返回 applied=True）。
            synced = await run_io(_sync_tts_runtime, section_data)
            logger.info(f"音频配置已更新（运行时 tts 同步: {synced}）")
            result = await _apply_and_broadcast(request, section, section_data)
            return {"status": "success", "message": "Audio config saved", **result}

        elif section == "live":
            # RMW 串行化：services 读→改→写全程持锁（经 run_io 卸载到 IO 线程池
            # 执行，锁语义不变），避免并发请求交叉覆盖 settings.json
            await run_io(
                _update_services_section_locked,
                section_data,
                ('danmaku', 'firewall', 'firewall_v3', 'vad'),
            )
            logger.info("Live 配置已更新")
            # `services.vad.parallel` 写回运行期模型（失败不阻断保存）
            await run_io(_sync_vad_parallel_runtime, section_data)
            result = await _apply_and_broadcast(request, section, section_data)
            return {"status": "success", "message": "Live config saved", **result}

        elif section == "vector":
            if "backend" in section_data:
                # 前端复合标识映射：weaviate_embedded 拆解为 weaviate 后端 + embedded 开关
                backend = section_data["backend"]
                if backend == "weaviate_embedded":
                    settings.config.memory.vector_backend = "weaviate"
                    settings.config.memory.weaviate.embedded = True
                else:
                    settings.config.memory.vector_backend = backend
                    if backend == "weaviate":
                        settings.config.memory.weaviate.embedded = False
            if "weaviate_host" in section_data:
                settings.config.memory.weaviate.host = section_data["weaviate_host"]
            if "weaviate_port" in section_data:
                settings.config.memory.weaviate.port = int(section_data["weaviate_port"])
            if "vector_size" in section_data:
                settings.config.memory.weaviate.vector_size = section_data["vector_size"]
            if "embedding_provider" in section_data:
                settings.config.memory.embedding_provider = section_data["embedding_provider"]
            if "embedding_model" in section_data:
                settings.config.memory.embedding_model = section_data["embedding_model"]
            if "embedding_api_base" in section_data:
                settings.config.memory.embedding_api_base = section_data["embedding_api_base"]
            if "embedding_api_key" in section_data:
                settings.config.memory.embedding_api_key = section_data["embedding_api_key"]

            settings.save_config()
            logger.info("向量配置已更新")
            result = await _apply_and_broadcast(request, section, section_data)
            return {"status": "success", "message": "Vector config saved", **result}

        elif section == "llm":
            # C6: 核心落盘逻辑抽至 _apply_llm_section，与 legacy POST /config/llm 同轨
            result = await _apply_llm_section(request, section_data)
            return {"status": "success", "message": "LLM config saved", **result}

        elif section == "system":
            if "debug" in section_data:
                settings.config.system.debug = section_data["debug"]
            if "log_level" in section_data:
                settings.config.system.log_level = section_data["log_level"]

            settings.save_config()
            logger.info("系统配置已更新")
            result = await _apply_and_broadcast(request, section, section_data)
            return {"status": "success", "message": "System config saved", **result}

        elif section == "graph":
            if "graph_enabled" in section_data:
                settings.config.graph.enabled = bool(section_data["graph_enabled"])

            settings.save_config()
            logger.info("图数据库配置已更新")
            result = await _apply_and_broadcast(request, section, section_data)
            return {"status": "success", "message": "Graph config saved", **result}

        elif section == "vision_enhanced":
            if "enabled" in section_data:
                settings.config.vision_enhanced.enabled = bool(section_data["enabled"])

            settings.save_config()
            logger.info("视觉增强配置已更新")
            result = await _apply_and_broadcast(request, section, section_data)
            return {"status": "success", "message": "Vision enhanced config saved", **result}

        else:
            raise HTTPException(status_code=400, detail=f"Unknown section: {section}")

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"更新配置失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/config")
async def update_config_post(request: Request, _: bool = Depends(verify_admin_api_key)):
    """POST 方法的更新配置 - 兼容某些前端调用"""
    return await update_unified_config(request)


@router.get("/config/sensevoice-streaming")
async def get_sensevoice_streaming_config():
    """获取 SenseVoice Streaming 配置"""
    services = await run_io(_get_services_config)
    sensevoice_config = services.get("services", {}).get("sensevoice_streaming", None)
    if sensevoice_config is None:
        sensevoice_config = _get_default_sensevoice_config()
    return {
        "status": "success",
        "config": sensevoice_config
    }


@router.post("/config/sensevoice-streaming")
async def update_sensevoice_streaming_config(
    request: SenseVoiceStreamingConfigRequest,
    _: bool = Depends(verify_admin_api_key),
):
    """更新 SenseVoice Streaming 配置（需管理员鉴权）"""
    try:
        data = request.model_dump(exclude_none=True)
        services = await run_io(_get_services_config)
        if "services" not in services:
            services["services"] = {}
        if "sensevoice_streaming" not in services["services"]:
            services["services"]["sensevoice_streaming"] = _get_default_sensevoice_config()

        sv_config = services["services"]["sensevoice_streaming"]
        for key in ['chunk_size', 'hop_size', 'look_back']:
            if key in data:
                sv_config[key] = data[key]

        await run_io(_save_services_config, services)
        logger.info("SenseVoice Streaming 配置已更新")
        return {"status": "success", "message": "SenseVoice Streaming config saved"}
    except Exception as e:
        logger.error(f"更新 SenseVoice Streaming 配置失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


def _load_yaml_config(filename: str) -> Dict[str, Any]:
    """从已保存的 config/settings.json 读取对应 live 节（收敛自 legacy config/*.yaml）。

    返回该节已保存的原始 dict；从未保存过则返回 {}，由调用方深合并到内置默认之上
    （「已保存值叠加默认值」，而非恒返回默认）。文件名映射到 services 键：
    ``danmaku.yaml -> services.danmaku``、``firewall.yaml -> services.firewall`` 等。
    """
    key = filename.rsplit(".", 1)[0]  # "danmaku.yaml" -> "danmaku"
    try:
        saved_file = _PROJECT_ROOT / "config" / "settings.json"
        if saved_file.exists():
            services = json.loads(saved_file.read_text(encoding="utf-8")).get("services", {})
            value = services.get(key)
            if isinstance(value, dict):
                return value
    except Exception:
        pass
    return {}


def _get_default_danmaku_config() -> Dict[str, Any]:
    """获取弹幕默认配置"""
    return {
        "websocket": {
            "endpoint": "/ws/live",
            "max_connections": 100
        },
        "sources": {
            "bilibili": {
                "enabled": True,
                "websocket_url": "ws://localhost:8080",
                "room_id": "12345678"
            },
            "rdf": {
                "enabled": True,
                "websocket_url": "ws://localhost:9898"
            }
        },
        "processing": {
            "max_queue_size": 100,
            "timeout_seconds": 30
        }
    }


def _get_default_firewall_config() -> Dict[str, Any]:
    """获取防火墙默认配置"""
    return {
        "llm": {
            "default_model": "qwen2.5:latest"
        },
        "blocking": {
            "blacklist": [],
            "blacklist_enabled": True
        },
        "decision": {
            "timeout_ms": 5000
        }
    }


def _get_default_firewall_v3_config() -> Dict[str, Any]:
    """获取 v3 防火墙默认配置"""
    return {
        "interrupt": {
            "enabled": True,
            "mode": "main_llm",
            "main_llm": {
                "enabled": True,
                "prompt": ""
            },
            "independent_llm": {
                "enabled": False,
                "model": "qwen2.5:1.5b",
                "endpoint": "http://localhost:11434",
                "polling_interval_ms": 1000,
                "timeout_ms": 5000
            },
            "rules": {
                "auto_reply_on_interrupt": True,
                "priority_users": []
            }
        }
    }


def _get_default_vad_config() -> Dict[str, Any]:
    """获取 VAD 默认配置"""
    return {
        "vad": {
            "mode": "webrtc",
            "sample_rate": 16000,
            "frame_duration_ms": 30,
            "energy_threshold": 500,
            "silence_threshold_ms": 500,
            "speech_threshold_ms": 300,
            # 并行 VAD 默认配置（change-id: add-parallel-vad-endpoint-veto）
            # 默认值与 VADProcessor._PARALLEL_DEFAULTS 必须逐键一致，防两套默认值漂移。
            "parallel": {
                "enabled": True,
                "mode": "hybrid",
                "silence_threshold_ms": 500,
                "energy_threshold": 500,
                "subframe_ms": 30,
                "webrtc_vote_ratio": 0.5,
                "consistency_window_ms": 500,
                "max_utterance_ms": 30000
            }
        },
        "audio_stream": {
            "asr_interval_ms": 500,
            "buffer_duration_ms": 1000
        },
        "agent_interrupt": {
            "enabled": True,
            "interrupt_threshold_ms": 500,
            "min_speech_duration_ms": 1000,
            "interrupt_cooldown_ms": 3000,
            "speech_end_fallback": False,
            "question_intent_required": True,
            "reply_on_final_question": True,
            # 类 JEV 四态判定默认值（与 InterruptJevConfig.from_dict({}) 及
            # AgentInterruptUser.set_config 解析结果逐键一致，防三套默认值漂移）
            "jev": {
                "enabled": False,
                "endpoint": "http://127.0.0.1:8010",
                "model": "",
                "timeout_ms": 150,
                "min_confidence": 0.6,
                "reply_min_confidence": 0.65,
                "interrupt_margin": 0.15,
                "min_interval_ms": 120,
                "min_speech_duration_ms": 300,
                "guard_first_chunk": True,
                "fallback_mode": "independent_llm",
                "circuit_breaker": {"fail_threshold": 3, "cooldown_ms": 10000},
                "label_tokens": {}
            }
        }
    }


def _build_danmaku_effective() -> Dict[str, Any]:
    """弹幕源运行期真值（取自 `UnifiedConfig.meeting.danmaku_source`）。

    该节是弹幕采集的唯一真实来源（装配点 `server/main.py`）。配置节缺失或读取失败
    时回退 `DanmakuSourceConfig` 的字段默认值，并在 `source` 中如实标注，绝不抛
    异常拖垮只读端点。
    """
    defaults = {
        "type": "none",
        "host": "",
        "port": 0,
        "room_id": "",
        "websocket_url": "",
    }
    try:
        section = getattr(get_settings().config, "meeting", None)
        source = getattr(section, "danmaku_source", None)
        if source is None:
            return {**defaults, "source": "default（meeting.danmaku_source 缺失）"}
        return {
            "type": getattr(source, "type", defaults["type"]),
            "host": getattr(source, "host", defaults["host"]),
            "port": getattr(source, "port", defaults["port"]),
            "room_id": getattr(source, "room_id", defaults["room_id"]),
            "websocket_url": getattr(source, "websocket_url", defaults["websocket_url"]),
            "source": "meeting.danmaku_source",
        }
    except Exception as e:  # 配置不可读不得让只读端点 500
        logger.warning(f"读取 meeting.danmaku_source 失败，弹幕 effective 回退默认值: {e}")
        return {**defaults, "source": "unavailable"}


def _build_firewall_effective() -> Dict[str, Any]:
    """防火墙运行期真值（取自 firewall 单例的开关与计数）。

    真源为 `server/services/firewall.py::FirewallService`（初始化时从 `limits.firewall`
    读取阈值），其中 enabled / 各阈值 / 计数是本端点回显的 `llm` / `blocking` /
    `decision` / `rules` 无法反映的真实生效值。
    """
    try:
        from server.services.firewall import get_firewall_service

        service = get_firewall_service()
        cfg = service.config
        stats = service.get_stats()
        return {
            "enabled": bool(cfg.enabled),
            "max_messages_per_second": cfg.max_messages_per_second,
            "max_messages_per_minute": cfg.max_messages_per_minute,
            "duplicate_threshold": cfg.duplicate_threshold,
            "duplicate_window_seconds": cfg.duplicate_window_seconds,
            "max_message_length": cfg.max_message_length,
            "patterns_count": stats.get("patterns_count", 0),
            "blocked_users_count": stats.get("blocked_users_count", 0),
            "blocklist_size": stats.get("blocklist_size", 0),
            "source": "services.firewall.get_firewall_service",
        }
    except Exception as e:  # 单例不可构造时降级为 None + 显式标记，不 500
        logger.warning(f"防火墙服务不可用，effective 回退未知: {e}")
        return {
            "enabled": None,
            "max_messages_per_second": None,
            "max_messages_per_minute": None,
            "duplicate_threshold": None,
            "duplicate_window_seconds": None,
            "max_message_length": None,
            "patterns_count": None,
            "blocked_users_count": None,
            "blocklist_size": None,
            "source": "unavailable",
        }


def _build_firewall_v3_effective() -> Dict[str, Any]:
    """v3 防火墙运行期真值（取自 `FirewallV3Service.get_config()`）。

    回显段是 `config/settings.json#services.firewall_v3` 深合并内置默认的结果，
    未经 `normalize_v3_config` 钳制；运行期生效值以本段为准。服务不可构造时
    降级为 `{"source": "unavailable", "error": ...}`，不让只读端点 500。
    """
    try:
        from server.services.firewall_v3 import get_firewall_v3_service

        effective = get_firewall_v3_service().get_config()
        effective["source"] = "services.firewall_v3.get_firewall_v3_service"
        return effective
    except Exception as e:  # 服务不可用不得让只读端点失败
        logger.warning(f"firewall_v3 服务不可用，effective 回退未知: {e}")
        return {"source": "unavailable", "error": str(e)}


def _sync_vad_parallel_runtime(section_data: Dict[str, Any]) -> bool:
    """把 `live` 节里的 `services.vad.parallel` 写回 UnifiedConfig 运行期模型。

    写入 `config/settings.json` 只落文件；网关启动时才读取该子节，若不写回
    `UnifiedConfig.services.vad.parallel`，`GET /api/vad/config` 的
    `effective.parallel` 与运行期真值会长期不一致（假开关）。任何失败只记
    warning 并返回 False，不阻断配置保存。
    """
    vad = section_data.get("vad") if isinstance(section_data, dict) else None
    parallel = vad.get("parallel") if isinstance(vad, dict) else None
    if not isinstance(parallel, dict) or not parallel:
        return False
    try:
        from server.config import VadConfig, VadParallelConfig

        merged = deep_merge(_get_default_vad_config()["vad"]["parallel"], parallel)
        services = get_settings().config.services
        services.vad = VadConfig(parallel=VadParallelConfig.model_validate(merged))
        return True
    except Exception as e:  # 写回失败仅告警（配置已落盘，重启后生效）
        logger.warning(f"services.vad.parallel 运行期写回失败（不阻断保存）: {e}")
        return False


def _build_vad_effective(saved: Dict[str, Any]) -> Dict[str, Any]:
    """并行 VAD 运行期真值（取自 `services.vad.parallel`）。

    网关启动时仅把 `services.vad.parallel` 子节写入 VAD 模块缓存
    （`server/handlers/audio.py`；其余 `services.vad` 键不在此处传入），故这里是 VAD
    段唯一被消费的配置。缺该子节时运行期走内置默认并告警，此处如实标注
    `parallel_source`。
    """
    defaults = _get_default_vad_config()["vad"]["parallel"]
    parallel_saved = saved.get("parallel") if isinstance(saved, dict) else None
    if isinstance(parallel_saved, dict):
        return {
            "parallel": deep_merge(defaults, parallel_saved),
            "parallel_source": "config/settings.json#services.vad.parallel",
        }
    return {
        "parallel": dict(defaults),
        "parallel_source": "builtin_default（settings.json 缺 services.vad.parallel）",
    }


@router.get("/danmaku/config")
async def get_danmaku_config():
    """获取弹幕配置（已保存值叠加默认值 + `effective` 运行期真值）。

    `websocket` / `sources` / `processing` 为 legacy 回显（前端/外部可能仍读，保留
    不改）；弹幕源真实来源是 `UnifiedConfig.meeting.danmaku_source`（装配点
    `server/main.py`），真值以 `config.effective` 为准。
    """
    config = deep_merge(
        _get_default_danmaku_config(), _load_yaml_config("danmaku.yaml")
    )
    config["effective"] = _build_danmaku_effective()
    return {"status": "success", "config": config}


@router.get("/firewall/config")
async def get_firewall_config():
    """获取防火墙配置（已保存值叠加默认值 + `effective` 运行期真值）。

    `llm` / `blocking` / `decision`（以及 saved 回显的 `enabled` / `rules`）为 legacy
    回显，运行期无消费者；限频/去重/长度的唯一真源是 `limits.firewall`
    （`server/services/firewall.py` 初始化时读取），真值以 `config.effective` 为准。
    """
    config = deep_merge(
        _get_default_firewall_config(), _load_yaml_config("firewall.yaml")
    )
    config["effective"] = _build_firewall_effective()
    return {"status": "success", "config": config}


@router.get("/firewall/v3/config")
async def get_firewall_v3_config():
    """获取 v3 防火墙配置（已保存值叠加默认值 + `effective` 运行期真值）。

    `interrupt` / `bite` / `canary` / `suspect` 为已保存值叠加内置默认的回显，
    运行期真实生效值以 `config.effective` 为准（取自 `FirewallV3Service.get_config()`，
    已经 `normalize_v3_config` 钳制）。
    """
    config = deep_merge(
        _get_default_firewall_v3_config(), _load_yaml_config("firewall_v3.yaml")
    )
    config["effective"] = _build_firewall_v3_effective()
    return {"status": "success", "config": config}


@router.get("/vad/config")
async def get_vad_config():
    """获取 VAD 配置（已保存值叠加默认值 + `effective` 运行期真值）。

    回显的 `vad.mode` / `sample_rate` / `frame_duration_ms` / `energy_threshold` /
    `silence_threshold_ms` / `audio_stream.*` / `agent_interrupt.*` 中，运行期仅
    `services.vad.parallel` 被消费（`server/handlers/audio.py` 网关启动时读取），
    真值以 `config.effective.parallel` 为准。
    """
    saved = _load_yaml_config("vad.yaml")
    config = deep_merge(_get_default_vad_config(), saved)
    config["effective"] = _build_vad_effective(saved)
    return {"status": "success", "config": config}


@router.get("/config/voice-assistant")
async def get_voice_assistant_config():
    """获取全双工语音助手增强配置（只读暴露，不改写任何配置）。

    返回 UnifiedConfig.voice_assistant 当前值（cot / async_tools /
    proactive_vision）；运行期缺失该节时回退 schema 默认值（三特性全关）。
    """
    from server.config import VoiceAssistantSection

    settings = get_settings()
    section = getattr(settings.config, "voice_assistant", None)
    if section is None:
        section = VoiceAssistantSection()
    return {"status": "success", "config": section.model_dump()}


@router.get("/live/client/status")
async def get_live_client_status():
    """获取直播客户端状态

    查询 `ws_manager.connections` 中标记为 ``type == "live"`` 的真实直播 WebSocket 连接
    （由 /ws/live 端点建立），返回前端断线状态所需的 connected/client_id 字段。
    """
    ws_manager = get_websocket_manager()
    live_clients = [
        cid
        for cid, conn in ws_manager.connections.items()
        if conn.metadata.get("type") == "live"
    ]
    if live_clients:
        return {"status": "connected", "connected": True, "client_id": live_clients[0]}
    return {"status": "disconnected", "connected": False, "client_id": None}


@router.post("/live/client/{client_id}/disconnect")
async def disconnect_live_client(client_id: str, _: bool = Depends(verify_admin_api_key)):
    """断开直播客户端 WebSocket 连接（C5: 控制类端点需管理员鉴权）"""
    ws_manager = get_websocket_manager()
    await ws_manager.disconnect(client_id)
    return {"status": "success", "message": f"客户端 {client_id} 已断开"}


@router.get("/config/audio")
async def get_audio_config():
    """获取音频配置 - 对应 Gateway 的 GET /api/config/audio"""
    from server.api.routers.audio import _load_tts_config
    config = _load_tts_config()
    return {"status": "success", "config": config}


@router.post("/config/audio")
async def update_audio_config(request: Request, _: bool = Depends(verify_admin_api_key)):
    """更新音频配置 - 对应 Gateway 的 POST /api/config/audio"""
    try:
        data = await request.json()
        config_file = _PROJECT_ROOT / "config" / "settings.json"
        # RMW 串行化：读→改→写全程持锁（经 run_io 卸载到 IO 线程池执行，锁语义不变），
        # 避免并发请求交叉覆盖 settings.json
        await run_io(_update_audio_config_locked, config_file, data)
        # 同 PUT /config audio：运行期真相源为 config.tts，需同步并落盘
        await run_io(_sync_tts_runtime, data)
        logger.info("音频配置已更新")
        return {"status": "success", "message": "音频配置已保存"}
    except Exception as e:
        logger.error(f"更新音频配置失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="更新音频配置失败")


@router.get("/config/services")
async def get_services_config():
    """获取服务配置 - 对应 Gateway 的 GET /api/config/services

    响应体额外携带 `_legacy` 提示字段（不改 `config` 内容形状）：`config.services.firewall`
    的 `rules` 为网络 ACL 语义、运行期无消费者（对账表 D-2 语义错放），内容防火墙真值
    见 `limits.firewall` 与 `GET /api/firewall/config` 的 `effective`。运行时文件本轮
    不改（迁移到 `network_acl` 属运行时资产变更，风险高于提示字段）。
    """
    services = await run_io(_get_services_config)
    return {
        "status": "success",
        "config": services.get("services", {}),
        "_legacy": {
            "services.firewall.rules": (
                "网络 ACL 语义，运行时无任何消费者；内容防火墙真值见 limits.firewall "
                "与 /api/firewall/config 的 effective 段"
            ),
            "services.danmaku": (
                "运行时无任何消费者；弹幕源真值见 meeting.danmaku_source "
                "与 /api/danmaku/config 的 effective 段"
            ),
        },
    }


@router.post("/config/services")
async def update_services_config(request: Request, _: bool = Depends(verify_admin_api_key)):
    """更新服务配置 - 对应 Gateway 的 POST /api/config/services"""
    try:
        data = await request.json()
        # RMW 串行化：services 读→改→写全程持锁（经 run_io 卸载到 IO 线程池执行，
        # 锁语义不变），避免并发请求交叉覆盖 settings.json
        await run_io(
            _update_services_section_locked,
            data,
            ('danmaku', 'firewall', 'firewall_v3', 'vad', 'asr', 'tts', 'audio'),
        )
        logger.info("服务配置已更新")
        return {"status": "success", "message": "服务配置已保存"}
    except Exception as e:
        logger.error(f"更新服务配置失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="更新服务配置失败")


@router.post("/config/llm")
async def update_llm_config(request: Request, _: bool = Depends(verify_admin_api_key)):
    """更新LLM配置 - 对应 Gateway 的 POST /api/config/llm"""
    from server.config import get_settings
    settings = get_settings()
    try:
        data = await request.json()
        if "provider" in data:
            settings.config.llm.provider = data["provider"]
        if "model" in data:
            settings.config.llm.model = data["model"]
        if "host" in data:
            settings.config.llm.host = data["host"]
        settings.save_config()
        logger.info("LLM配置已更新")
        return {"status": "success", "message": "LLM配置已保存，需要重启生效"}
    except Exception as e:
        logger.error(f"更新LLM配置失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="更新LLM配置失败")
