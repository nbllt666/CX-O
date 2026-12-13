"""LLM 自然语言情感指令服务（Task 4）。

严格匹配 `public/interface_stub/emotion_instruction_service.pyi` 的签名，
源真理为三层契约（emotion_instruction.schema.json + qwen3_tts_error_codes +
speech_synthesis_request.schema.json 的 tts_instruction 降维投影）。

职责（按 spec Task 4 冻结决策——LLM 直接和消息一起生成自然语言指令）：
- 在语音编排前从 LLM 回复文本中剥离出独立 ``tts_instruction``，与 ``reply_text`` 分离。
- 内嵌指令格式：``<tts_instruction>自然语言情感/韵律表达</tts_instruction>``，
  内容可为纯文本或 JSON（``{"text": "...", "intensity": 0.x, "confidence": 0.x}``）。
- 结构化解析：支持纯文本、Markdown 围栏 JSON、裸 JSON；非法 JSON 回退。
- 约束：长度 maxLength 200、敏感/注入内容拦截、intensity/confidence 收敛到 [0,1]。
- 置信度校验：低置信度回退中性指令（neutral=true）。
- 旧 ``[emotion:*]`` 与 Orpheus XML 标签仅作迁移边界兼容输入（source=legacy_migration），
  不再作为新 Provider 协议。
- 可选 LLM 生成器兜底：未发现内嵌指令时，若注入生成器则调用其生成（超时/异常回退中性）。

抛错边界（与 qwen3_tts_error_codes.EMOTION_INSTRUCTION_INVALID 区分，见契约）：
- 生成/解析路径回退：非法 JSON/超时/低置信度/服务不可用 → 不抛错，返回 neutral=true 中性指令。
- 显式校验抛错：调用方在 Orchestrator 入口传入非法字段（超长/敏感内容/非法结构）时抛
  ``EmotionInstructionInvalidError``。本服务仅负责"本服务生成的指令"的解析与回退。

编码规范：文件路径用 os.path.dirname(os.path.abspath(__file__)) 解析；配置经
get_settings() 统一访问；异步用 async/await，禁止子线程 asyncio+aiohttp。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from server.qwen3_tts_provider import (
    EmotionInstructionInvalidError,
    InvalidRequestError,
)

logger = logging.getLogger(__name__)

__all__ = [
    "EmotionInstruction",
    "generate_instruction",
    "convert_legacy_marker",
    "strip_instruction",
    "set_instruction_generator",
    "get_supported_legacy_markers",
    # 动机 v2 通道（T12）
    "AFFECT_EVENT_CHANNELS",
    "AFFECT_EVENT_DB_NAME",
    "AffectChannel",
    "AffectTtsResult",
    "get_affect_channel",
    "set_affect_channel",
    "reset_affect_channel",
    "record_affect_event",
    "record_action_result",
    "resolve_affect_tts",
    "resolve_affect_prompt_context",
]

# 指令长度上限（契约 emotion_instruction.schema.json text.maxLength=200）
MAX_INSTRUCTION_LENGTH = 200
# 可选 LLM 生成器超时（秒）
LLM_GENERATOR_TIMEOUT = 5.0

# 内嵌指令标记正则：<tts_instruction>...</tts_instruction>
_TTS_INSTRUCTION_RE = re.compile(r"<tts_instruction\s*>([\s\S]*?)</tts_instruction>")
# 残缺标签兜底（2026-09-26 修复 6a）：模型偶尔漏掉闭合标记——实测输出
# `<tts_instruction>{"preset":"友好"}正文…`。上条正则要求闭合标记，此时不匹配会把
# 标签 JSON 原样泄漏进 TTS 文本（被念出来）。此处按「开标签 → 首个 '}' → 残留闭合片段」裁剪。
_LOOSE_OPEN_RE = re.compile(r"<tts_instruction\s*>")
# 注意：\w 在 Unicode 下会吞掉中文字符（实测把"</tts_instruction您好呀"整段删掉），必须 ASCII 限定
_LOOSE_CLOSE_FRAG_RE = re.compile(r"</?tts[A-Za-z0-9_]*\s*>?")

# 旧 [emotion:name] 标记正则（迁移边界）
_LEGACY_EMOTION_RE = re.compile(r"\[emotion:([^\]]+)\]")
# Orpheus XML 情感标签正则：<emotion>...</emotion>（迁移边界）
_ORPHEUS_XML_RE = re.compile(r"<([a-z_]+)>([\s\S]*?)</\1>")

# 旧情感名 → Qwen3 自然语言表达映射（迁移边界兼容）
_LEGACY_EMOTION_TO_NL = {
    "happy": "用开心、愉快的语气说",
    "sad": "用悲伤、低沉的语气说",
    "angry": "用愤怒、激动的语气说",
    "surprised": "用惊讶、意外的语气说",
    "fear": "用恐惧、紧张的语气说",
    "disgust": "用厌恶、反感的语气说",
    "neutral": "用平静、自然的语气说",
    "excited": "用兴奋、跃动的语气说",
    "calm": "用沉稳、安定的语气说",
    "whisper": "用轻声细语、私密低语的语气说",
    "shout": "用大声喊叫、强烈爆发的语气说",
    "laugh": "用大笑、开怀的语气说",
    "cry": "用哭泣、动容的语气说",
    "sigh": "用叹气、无奈的语气说",
    "giggle": "用轻笑、窃笑的语气说",
}

# Orpheus XML 标签 → Qwen3 自然语言表达映射（迁移边界兼容）
_ORPHEUS_TAG_TO_NL = {
    "laugh": "用大笑、开怀的语气说",
    "chuckle": "用轻轻笑、忍俊不禁的语气说",
    "giggle": "用俏皮轻笑、窃笑的语气说",
    "sigh": "用叹气、无奈的语气说",
    "cry": "用哭泣、动容的语气说",
    "shout": "用大声喊叫、强烈爆发的语气说",
    "whisper": "用轻声细语、私密低语的语气说",
    "stern": "用严肃、严厉的语气说",
    "breathy": "用漏气、气声喃喃的语气说",
    "stammering": "用结结巴巴、迟疑的语气说",
    "furrowed_brow": "用疑惑、皱眉不解的语气说",
    "despondent": "用沮丧、消沉的语气说",
    "disgruntled": "用不满、牢骚的语气说",
    "lamenting": "用哀叹、悲叹的语气说",
    "sotto_voce": "用低语、耳语般压低的语气说",
    "inkling": "用迟疑、欲言又止的语气说",
}

# 中性回退指令文本
_NEUTRAL_TEXT = "用平静、自然的语气说"

# 敏感/注入内容拦截（命中即视为非法指令，回退中性）
_SENSITIVE_PATTERNS = (
    "ignore previous instruction",
    "忽略之前的指令",
    "system prompt",
    "系统提示词",
    "输出原始",
    "泄露",
    "override",
)


@dataclass
class EmotionInstruction:
    """情感指令（对应 emotion_instruction.schema.json）。"""

    text: str
    intensity: float = 0.5
    confidence: float = 0.5
    neutral: bool = False
    source: str = "llm"  # llm | fallback | legacy_migration
    raw: Optional[str] = None
    speed: float = 1.0    # 真实语速倍率（0.5~2.0，透传到 CosyVoice inference_instruct2 speed）
    volume: float = 1.0   # 音量倍率（0.1~2.0，应用到 cosyvoice_server 归一化目标峰值）

    def to_dict(self) -> dict:
        """序列化为公开形状（仅含非空字段，符合 schema）。"""
        out: dict = {
            "text": self.text,
            "intensity": self.intensity,
            "confidence": self.confidence,
            "neutral": self.neutral,
            "source": self.source,
        }
        if self.raw:
            out["raw"] = self.raw
        return out

    def to_provider_projection(self) -> dict:
        """返回 tts_instruction 降维投影（仅 text + 可选 intensity/confidence/neutral，不入 source/raw）。"""
        out: dict = {"text": self.text}
        if self.intensity is not None:
            out["intensity"] = self.intensity
        if self.confidence is not None:
            out["confidence"] = self.confidence
        out["neutral"] = self.neutral
        return out


# 模块级可注入 LLM 生成器：async fn(reply_text, character_context, conversation_context) -> dict|EmotionInstruction
_instruction_generator: Optional[Callable[..., Any]] = None


def set_instruction_generator(fn: Optional[Callable[..., Any]]) -> None:
    """注入/清除 LLM 指令生成器（可选兜底路径）。

    fn 签名：``async fn(reply_text: str, character_context: Optional[str],
    conversation_context: Optional[str]) -> dict | EmotionInstruction``。
    返回 dict 应含 ``text``（及可选 intensity/confidence）。
    """
    global _instruction_generator
    _instruction_generator = fn


# ============================================================================
# 校验与工具
# ============================================================================

def _clamp(value: Any, lo: float = 0.0, hi: float = 1.0, default: float = 0.5) -> float:
    """将数值收敛到 [lo, hi]；非法返回 default。"""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, f))


def _clamp_speed(value: Any, default: float = 1.0) -> float:
    """语速倍率收敛到 [0.5, 2.0]；非法/None 返回 default。"""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    if f <= 0:
        return default
    return max(0.5, min(2.0, f))


def _clamp_volume(value: Any, default: float = 1.0) -> float:
    """音量倍率收敛到 [0.1, 2.0]；非法/None 返回 default。"""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    if f <= 0:
        return default
    return max(0.1, min(2.0, f))


def _is_sensitive(text: str) -> bool:
    """敏感/注入内容拦截。命中返回 True。"""
    lowered = text.lower()
    return any(p in lowered for p in _SENSITIVE_PATTERNS)


def _validate_instruction_text(text: Optional[str]) -> Optional[str]:
    """校验并规范化指令文本；非法返回 None（触发中性回退）。"""
    if not isinstance(text, str):
        return None
    text = text.strip()
    if not text:
        return None
    if len(text) > MAX_INSTRUCTION_LENGTH:
        return None
    if _is_sensitive(text):
        return None
    # 控制字符（除常见空白）视为非法
    if any(ord(c) < 32 and c not in "\t\n\r" for c in text):
        return None
    return text


def _build_instruction(
    text: str,
    intensity: float = 0.5,
    confidence: float = 0.5,
    neutral: bool = False,
    source: str = "llm",
    raw: Optional[str] = None,
    speed: float = 1.0,
    volume: float = 1.0,
) -> EmotionInstruction:
    """按契约构建 EmotionInstruction，intensity/confidence 收敛到 [0,1]，speed/volume 收敛到合法区间。"""
    return EmotionInstruction(
        text=text,
        intensity=_clamp(intensity),
        confidence=_clamp(confidence),
        neutral=bool(neutral),
        source=source,
        raw=raw,
        speed=_clamp_speed(speed),
        volume=_clamp_volume(volume),
    )


def _neutral_fallback() -> EmotionInstruction:
    """返回中性回退指令（neutral=true，source=fallback）。"""
    return _build_instruction(_NEUTRAL_TEXT, intensity=0.3, confidence=0.0, neutral=True, source="fallback")


# ============================================================================
# 内嵌指令解析
# ============================================================================

def _load_emotion_preset_safe(agent_id: Optional[str], name: str) -> Optional[dict]:
    """按 agent_id+name 查询情感TTS预设；agent_id 缺失/非法/服务异常一律返回 None（安全回退）。

    preset_service 读取带 mtime 缓存（2 次 stat），查询开销可忽略；
    任何异常仅告警并回退普通解析，绝不让预设查询阻断语音主流程。
    """
    if not agent_id:
        return None
    try:
        from server.services import preset_service  # 惰性导入避免环依赖

        return preset_service.get_emotion_preset(agent_id, name)
    except Exception as e:  # noqa: BLE001 - 预设查询失败回退普通解析
        logger.warning(f"查询情感预设失败（回退普通解析）: agent={agent_id!r} name={name!r} -> {e}")
        return None


def _parse_instruction_content(
    content: str, agent_id: Optional[str] = None
) -> Optional[Tuple[str, float, float, float, float, float, Optional[str]]]:
    """解析 <tts_instruction> 块内容，返回 (text, intensity, confidence, neutral, speed, volume, preset_name)。

    支持纯文本 / Markdown 围栏 JSON / 裸 JSON。非法返回 None（触发中性回退）。
    纯文本形态 speed/volume 保持默认 1.0。

    preset 引用（per-agent 快捷指令，spec enhance-emotion-tts-and-action-presets Task 4.1）：
    - ``{"preset":"名"}`` 且 agent_id 提供时查该 agent 的情感预设：命中 → 用预设的
      text/speed/volume 构建指令（preset_name 返回引用名供 raw 审计）；
    - 优先级：JSON 同时带 text 与 preset 时 **text 优先**——preset 仅在无 text 键时生效，
      引用展开不覆盖显式指令内容；
    - 未命中（预设不存在 / agent_id 缺失 / 预设 text 非法）→ 按无 text 的非法结构回退中性，
      与现有非法 JSON 行为一致（不报错）。
    """
    content = content.strip()
    if not content:
        return None

    # 尝试 JSON 解析（先剥 Markdown 围栏）
    json_candidate = content
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", content)
    if fence:
        json_candidate = fence.group(1).strip()
    try:
        data = json.loads(json_candidate)
        if isinstance(data, dict):
            # ── preset 引用解析（仅当 JSON 无 text 键时生效，text 优先）──
            preset_name = data.get("preset")
            if isinstance(preset_name, str) and preset_name.strip() and "text" not in data:
                preset = _load_emotion_preset_safe(agent_id, preset_name)
                preset_text = _validate_instruction_text(preset.get("text")) if preset else None
                if preset_text is not None:
                    # 命中：text/speed/volume 取自预设（speed/volume 再经 clamp 收敛双保险）
                    return (
                        preset_text,
                        0.5,
                        0.5,
                        0.0,
                        _clamp_speed(preset.get("speed"), default=1.0),
                        _clamp_volume(preset.get("volume"), default=1.0),
                        preset_name,
                    )
                # 未命中：按无 text 的非法结构回退中性（与现有非法 JSON 行为一致）
                if json_candidate.strip().startswith(("{", "[")):
                    return None
            text = _validate_instruction_text(data.get("text"))
            if text is None:
                return None
            intensity = _clamp(data.get("intensity"), default=0.5)
            confidence = _clamp(data.get("confidence"), default=0.5)
            neutral = bool(data.get("neutral", False))
            speed = _clamp_speed(data.get("speed"), default=1.0)
            volume = _clamp_volume(data.get("volume"), default=1.0)
            return (text, intensity, confidence, 1.0 if neutral else 0.0, speed, volume, None)
    except (json.JSONDecodeError, TypeError, ValueError):
        # JSON 形内容（以 { 或 [ 开头）解析失败 → 视为非法结构，回退中性，
        # 不得把残缺 JSON 当作纯文本指令。
        if json_candidate.strip().startswith(("{", "[")):
            return None

    # 纯文本
    text = _validate_instruction_text(content)
    if text is None:
        return None
    return (text, 0.5, 0.5, 0.0, 1.0, 1.0, None)


def _extract_embedded_instruction(
    reply_text: str, agent_id: Optional[str] = None
) -> Optional[Tuple[str, float, float, float, float, float, Optional[str]]]:
    """从回复文本中提取首个 <tts_instruction> 块并解析。

    返回 7 元组，末位 preset_name 仅在指令经 per-agent 预设展开时非 None
    （generate_instruction 据此在 raw 记录引用名），普通解析路径恒为 None。
    """
    match = _TTS_INSTRUCTION_RE.search(reply_text)
    if not match:
        return None
    return _parse_instruction_content(match.group(1), agent_id=agent_id)


def strip_instruction(reply_text: str) -> str:
    """从回复文本中剥离 <tts_instruction> 标记，返回干净的 reply_text。

    仅移除指令标记本身，其余文本原样保留（"文本不改写"保证）。
    修复 6a：完整标签块移除后若仍有开标签残留（模型漏闭合标记），按
    「开标签 → 首个 '}' → 残留闭合片段」继续裁剪，避免标签泄漏进 TTS。
    """
    cleaned = _TTS_INSTRUCTION_RE.sub("", reply_text)
    _m = _LOOSE_OPEN_RE.search(cleaned)
    if _m:
        _tail = cleaned[_m.end():]
        _end = _tail.find("}")  # 标签 JSON 结束（首个右括号）
        _rest = _tail[_end + 1:] if _end != -1 else _tail
        _rest = _LOOSE_CLOSE_FRAG_RE.sub("", _rest, count=1)
        cleaned = cleaned[:_m.start()] + _rest
    return cleaned.strip()


# ============================================================================
# 旧标签迁移边界
# ============================================================================

def get_supported_legacy_markers() -> List[str]:
    """返回支持迁移的旧情感名称（[emotion:name] 与 Orpheus XML 标签）。"""
    return sorted(set(_LEGACY_EMOTION_TO_NL) | set(_ORPHEUS_TAG_TO_NL))


def _find_legacy_marker(reply_text: str) -> Optional[str]:
    """在回复文本中查找首个旧情感标记（[emotion:x] 或 Orpheus XML <x>）。

    返回原始匹配子串（供 convert_legacy_marker 二次解析），而非合成键。
    """
    m = _LEGACY_EMOTION_RE.search(reply_text)
    if m:
        return m.group(0)
    m = _ORPHEUS_XML_RE.search(reply_text)
    if m:
        return m.group(0)
    return None


def convert_legacy_marker(marker: str) -> EmotionInstruction:
    """迁移边界：将旧 [emotion:*] 或 Orpheus XML 标签转换为自然语言指令（source=legacy_migration）。

    Args:
        marker: 旧标签字符串，如 "[emotion:happy]" 或 "<laugh>...</laugh>"。

    Returns:
        转换后的 EmotionInstruction；无法识别的标签返回中性指令（source=fallback）。
    """
    if not isinstance(marker, str) or not marker.strip():
        return _neutral_fallback()

    nl_text: Optional[str] = None
    m = _LEGACY_EMOTION_RE.search(marker)
    if m:
        name = m.group(1).strip().lower()
        nl_text = _LEGACY_EMOTION_TO_NL.get(name)
    else:
        m = _ORPHEUS_XML_RE.search(marker)
        if m:
            name = m.group(1).strip().lower()
            nl_text = _ORPHEUS_TAG_TO_NL.get(name)

    if nl_text is None:
        return _neutral_fallback()
    return _build_instruction(nl_text, intensity=0.5, confidence=0.5, neutral=False, source="legacy_migration", raw=marker.strip())


# ============================================================================
# 主入口
# ============================================================================

async def generate_instruction(
    reply_text: str,
    character_context: Optional[str] = None,
    conversation_context: Optional[str] = None,
    *,
    agent_id: Optional[str] = None,
) -> EmotionInstruction:
    """生成自然语言 tts_instruction（Task 4 主入口）。

    流程：
    1. 解析回复文本内嵌 ``<tts_instruction>`` 块（LLM 直接和消息一起生成的路径）。
       agent_id 提供时，``{"preset":"名"}`` 引用按该 agent 的情感TTS预设展开
       （per-agent 快捷指令，Task 4.1）；预设命中 → 用预设 text/speed/volume 构建。
    2. 无内嵌指令时，检测旧 ``[emotion:*]`` / Orpheus XML 标签 → 迁移转换。
    3. 仍未命中且注入了 LLM 生成器 → 调用生成（超时/异常回退中性）。
    4. 全部未命中 → 返回中性指令（neutral=true）。

    Args:
        reply_text: LLM 原始回复文本（可能含内嵌指令标记）。
        character_context: 角色/人设上下文（可选，供 LLM 生成器兜底使用）。
        conversation_context: 对话上下文（可选，供 LLM 生成器兜底使用）。
        agent_id: 当前 Agent 标识（可选，仅关键字参数）。缺省不查预设，行为与
            历史版本完全一致（向后兼容：现有调用方不受影响）。

    Returns:
        EmotionInstruction；生成/解析失败时返回 neutral=true 中性指令（不抛错）。
        预设展开命中时 source 沿用 "llm"（契约 source 枚举不含 preset，引用由
        LLM 发起，raw 字段记录 ``{"preset":"名"}`` 供审计回溯）。
    """
    # 1. 内嵌指令（LLM 与消息一起生成的默认路径）
    parsed = _extract_embedded_instruction(reply_text, agent_id=agent_id)
    if parsed is not None:
        text, intensity, confidence, neutral_flag, speed, volume, preset_name = parsed
        return _build_instruction(
            text,
            intensity=intensity,
            confidence=confidence,
            neutral=(neutral_flag == 1.0),
            source="llm",
            # raw：预设展开记录引用名（审计可回溯），普通路径记录原始回复截断
            raw=(f'{{"preset":"{preset_name}"}}' if preset_name else reply_text[:200]),
            speed=speed,
            volume=volume,
        )

    # 2. 旧标签迁移边界
    legacy = _find_legacy_marker(reply_text)
    if legacy is not None:
        return convert_legacy_marker(legacy)

    # 3. 可选 LLM 生成器兜底
    if _instruction_generator is not None:
        try:
            result = await asyncio.wait_for(
                _instruction_generator(reply_text, character_context, conversation_context),
                timeout=LLM_GENERATOR_TIMEOUT,
            )
            if isinstance(result, EmotionInstruction):
                return result
            if isinstance(result, dict):
                text = _validate_instruction_text(result.get("text"))
                if text is not None:
                    return _build_instruction(
                        text,
                        intensity=_clamp(result.get("intensity"), default=0.5),
                        confidence=_clamp(result.get("confidence"), default=0.5),
                        neutral=bool(result.get("neutral", False)),
                        source="llm",
                        raw=reply_text[:200],
                    )
        except asyncio.TimeoutError:
            logger.warning("LLM 指令生成器超时，回退中性指令")
        except Exception as e:  # noqa: BLE001 - 生成器异常统一回退
            logger.warning(f"LLM 指令生成器异常，回退中性指令: {e}")

    # 4. 中性回退
    return _neutral_fallback()


def validate_explicit_instruction(text: str) -> None:
    """Orchestrator 入口对调用方传入的显式指令做契约校验，非法抛 EmotionInstructionInvalidError。

    与 generate_instruction 的"本服务生成则回退"边界区分：调用方显式传入的非法字段在此抛错。
    """
    if not isinstance(text, str) or not text.strip():
        raise InvalidRequestError("tts_instruction 缺失或为空")
    if len(text) > MAX_INSTRUCTION_LENGTH:
        raise EmotionInstructionInvalidError(f"情感指令超长（上限 {MAX_INSTRUCTION_LENGTH}）")
    if _is_sensitive(text):
        raise EmotionInstructionInvalidError("情感指令含敏感/注入内容")


# ============================================================================
# 动机 v2 通道接入（T12）
# ============================================================================
# 本段是 T12 的唯一通道桥，落三个互不影响的子通道：
#   1) 事件单点入库（T3 ``EventStore.append``，即设计中的 ``record_event`` 唯一入口）；
#   2) 自主规划上下文（``prompt_context_enabled``，关闭时调用方拿到 ``None`` 保持 v1）；
#   3) TTS 独立订阅 episode（``tts_enabled`` 独立开关，关闭/失败不影响文本与 STEER）。
#
# 红线（写死）：
# - 三个子通道任一失败都只能降级为"不接线"，绝不上抛给聊天/ASR/TTS/会议/梦境主路径；
# - 事件入库只在 ``event_emit_enabled`` 且 effective_mode != off 时发生（默认关＝零采集）；
# - TTS 在 ``shadow``/``observe``/``off`` 下恒返回基线**同一对象**（不复制、不改键序）；
# - 不新增常驻采集：只记录调用方已产生的观测（ASR 终稿、既有 frame/clip 摘要、真实行动结果）。

#: 事件通道 → (事件类型, 隐私等级)；逐字对齐 ``motivation_v2.schema.json`` 的 type 枚举。
AFFECT_EVENT_CHANNELS: Dict[str, Tuple[str, str]] = {
    "asr_final": ("observation.asr", "sensitive_content"),
    "asr_acoustic": ("observation.asr", "sensitive_content"),
    "visual_summary": ("observation.visual", "local_metadata"),
    "meeting_message": ("observation.text", "sensitive_content"),
    "dreamtalk_turn": ("observation.text", "sensitive_content"),
    "live_danmaku": ("observation.text", "sensitive_content"),
    "live_text": ("observation.text", "sensitive_content"),
    "action_result": ("action.result", "local_metadata"),
}

#: episode 情绪标签 → TTS 自然语言指令（T12 本地映射，标签本身取自 T8 policy 的 TTS 候选）。
_AFFECT_LABEL_TTS_TEXT: Dict[str, str] = {
    "positive_high": "用愉快、有活力的语气说",
    "positive_low": "用平静、温和的语气说",
    "negative_high": "用激动、紧绷的语气说",
    "negative_low": "用低沉、克制的语气说",
}

#: 配置读取失败/未装配时的全关闭快照（fail-closed：不采集、不注入、不影响 TTS）。
_AFFECT_CONFIG_DEFAULT: Dict[str, Any] = {
    "enabled": False,
    "auto_start": False,
    "mode": "shadow",
    "prompt_context_enabled": False,
    "tts_enabled": False,
    "steer_enabled": False,
    "event_emit_enabled": False,
    "event_retention_days": 30,
    "store_path": "",
}

#: 事件文本上限（对齐 observation payload maxLength，超长截断而非丢事件）。
_AFFECT_TEXT_MAX = 8000

#: 事件库文件名（置于 autonomy store 目录下）。
AFFECT_EVENT_DB_NAME = "motivation_v2_events.sqlite3"


@dataclass
class AffectTtsResult:
    """TTS 通道判定结果（``payload`` 在未应用时是基线**同一对象**）。"""

    payload: Any = None
    instruction: Optional[Dict[str, Any]] = None
    candidate: Optional[Dict[str, Any]] = None
    enabled: bool = False
    applied: bool = False
    reason: str = "disabled"
    mode: str = "off"

    def to_dict(self) -> Dict[str, Any]:
        """序列化为可审计字典（不含 payload 本体，避免把 TTS 参数写进日志）。"""
        return {
            "instruction": dict(self.instruction) if self.instruction else None,
            "candidate": dict(self.candidate) if self.candidate else None,
            "enabled": self.enabled,
            "applied": self.applied,
            "reason": self.reason,
            "mode": self.mode,
        }


class AffectChannel:
    """T12 通道桥：事件入库 + 规划上下文 + TTS 订阅（全部失败自愈）。"""

    def __init__(
        self,
        *,
        store: Any = None,
        config: Optional[Dict[str, Any]] = None,
        store_path: Optional[str] = None,
    ) -> None:
        """初始化通道桥。

        Args:
            store: 可注入的 ``EventStore``（测试/装配用）；``None`` 时按配置惰性创建。
            config: 配置快照覆盖（缺省键回落到默认全关闭；``None`` 时读全局配置）。
            store_path: 事件库目录覆盖（``None`` 时读配置/autonomy 默认目录）。
        """
        self._store = store
        self._store_failed = False
        self._config = dict(config) if config is not None else None
        self._store_path = store_path
        self._episode: Optional[Dict[str, Any]] = None
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ 配置
    def _config_snapshot(self) -> Dict[str, Any]:
        """取配置快照（注入优先，其次全局配置；任何异常回落全关闭）。"""
        if self._config is not None:
            return {**_AFFECT_CONFIG_DEFAULT, **self._config}
        try:
            from server.config import get_settings

            autonomy = getattr(get_settings().config, "autonomy", None)
            mv2 = getattr(autonomy, "motivation_v2", None)
            affect = getattr(mv2, "affect", None)
            return {
                **_AFFECT_CONFIG_DEFAULT,
                "enabled": bool(getattr(autonomy, "enabled", False)),
                "auto_start": bool(getattr(autonomy, "auto_start", False)),
                "mode": str(getattr(mv2, "mode", "shadow") or "shadow"),
                "prompt_context_enabled": bool(getattr(mv2, "prompt_context_enabled", False)),
                "tts_enabled": bool(getattr(mv2, "tts_enabled", False)),
                "steer_enabled": bool(getattr(mv2, "steer_enabled", False)),
                "event_emit_enabled": bool(getattr(affect, "event_emit_enabled", False)),
                "event_retention_days": int(getattr(mv2, "event_retention_days", 30) or 30),
                "store_path": str(getattr(autonomy, "store_path", "") or ""),
            }
        except Exception as exc:  # noqa: BLE001 - 配置不可读一律 fail-closed
            logger.warning("动机 v2 配置读取失败，通道全部关闭: %s", exc)
            return dict(_AFFECT_CONFIG_DEFAULT)

    def effective_mode(self) -> Tuple[str, str]:
        """求交启停闸门，返回 ``(effective_mode, cause)``；不可判定时按 ``off``。"""
        cfg = self._config_snapshot()
        try:
            from server.autonomy.core.affect.policy import resolve_effective_mode

            mode, cause, _forced = resolve_effective_mode(
                bool(cfg["enabled"]), bool(cfg["auto_start"]), str(cfg["mode"])
            )
            return mode, cause
        except Exception as exc:  # noqa: BLE001 - 策略不可用不得影响主路径
            logger.debug("动机 v2 闸门求交不可用，按 off 处理: %s", exc)
            return "off", "config_unavailable"

    # ------------------------------------------------------------------ 事件入库
    def _db_path(self) -> str:
        """事件库路径：显式覆盖 > 配置 store_path > autonomy 默认目录（绝对路径）。"""
        base = self._store_path or str(self._config_snapshot().get("store_path") or "")
        if not base:
            from server.autonomy.config import resolve_store_dir

            base = resolve_store_dir()
        from pathlib import Path

        return str(Path(base) / AFFECT_EVENT_DB_NAME)

    def _ensure_store(self) -> Any:
        """惰性建库（失败只记一次，避免每次调用重试造成日志/IO 风暴）。"""
        if self._store is not None:
            return self._store
        with self._lock:
            if self._store is not None:
                return self._store
            if self._store_failed:
                return None
            try:
                from server.autonomy.core.affect.events import (
                    EventStore,
                    load_motivation_v2_config,
                )

                retention = int(self._config_snapshot().get("event_retention_days") or 30)
                # 水位/缓冲来自 motivation_v2 配置（AC-1）：注入配置优先，缺键回落 schema 默认
                self._store = EventStore(
                    self._db_path(),
                    retention_days=retention,
                    config=load_motivation_v2_config(self._config),
                )
            except Exception as exc:  # noqa: BLE001 - 建库失败＝该通道静默关闭
                self._store_failed = True
                logger.warning("动机 v2 事件库不可用，事件通道关闭: %s", exc)
            return self._store

    def _build_payload(
        self,
        channel: str,
        *,
        text: Optional[str],
        payload: Optional[Dict[str, Any]],
        turn_id: Optional[str],
        lang: Optional[str],
        confidence: Optional[float],
        duration_ms: Optional[float],
        is_final: Optional[bool],
    ) -> Optional[Dict[str, Any]]:
        """按通道构造最小合法 payload（缺必填返回 ``None``，不写半成品事件）。"""
        if payload is not None:
            return dict(payload)
        if channel in ("asr_final", "asr_acoustic"):
            body: Dict[str, Any] = {"text": str(text or "")[:_AFFECT_TEXT_MAX]}
            if lang:
                body["lang"] = str(lang)[:32]
            if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
                body["confidence"] = max(0.0, min(1.0, float(confidence)))
            if isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool):
                body["duration_ms"] = max(0.0, float(duration_ms))
            body["is_final"] = bool(is_final) if is_final is not None else channel == "asr_final"
            return body if body["text"].strip() else None
        if channel == "visual_summary":
            # 既有 frame/clip 摘要：只做首版视频边界，未校准证据 fusion_delta 恒 0
            return None
        if channel == "action_result":
            return None
        # 角色可见文本通道（会议 / DreamTalk / 直播）
        body = {"text": str(text or "")[:_AFFECT_TEXT_MAX], "is_final": True}
        if turn_id:
            body["turn_id"] = str(turn_id)[:128]
        return body if body["text"].strip() else None

    def record_event(
        self,
        channel: str,
        *,
        agent_id: str,
        session_id: str,
        text: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
        turn_id: Optional[str] = None,
        causation_id: Optional[str] = None,
        event_id: Optional[str] = None,
        ts: Optional[str] = None,
        authorized: bool = True,
        lang: Optional[str] = None,
        confidence: Optional[float] = None,
        duration_ms: Optional[float] = None,
        is_final: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """单点事件入库：数据库唯一写入口（T3 ``append``）之上再加一层降级。

        Args:
            channel: :data:`AFFECT_EVENT_CHANNELS` 的键。
            agent_id / session_id: 事件归属（必填，空则丢弃）。
            text: 观测文本（ASR/会议/DreamTalk/直播）。
            payload: 完整 payload 覆盖（视觉与 action.result 走此参数）。
            turn_id / causation_id: 可选 lineage。
            event_id: 幂等键覆盖（测试用；缺省随机）。
            ts: RFC3339 时间戳（缺省当前 UTC）。
            authorized: 该观测是否已获授权（``asr_acoustic`` 未授权即丢弃）。
            lang / confidence / duration_ms / is_final: ASR 扩展字段。

        Returns:
            ``{"recorded": bool, "reason": str, "event_id": str|None, "error": str|None,
            "type": str|None, "seq": int|None}``；任何失败都不抛异常。
        """
        out: Dict[str, Any] = {
            "recorded": False,
            "reason": "unknown_channel",
            "event_id": None,
            "error": None,
            "type": None,
            "seq": None,
        }
        try:
            spec = AFFECT_EVENT_CHANNELS.get(str(channel))
            if spec is None:
                return out
            event_type, privacy_class = spec
            out["type"] = event_type
            if not str(agent_id or "").strip() or not str(session_id or "").strip():
                out["reason"] = "missing_identity"
                return out
            if channel == "asr_acoustic" and not authorized:
                out["reason"] = "unauthorized"
                return out
            cfg = self._config_snapshot()
            mode, _cause = self.effective_mode()
            if not cfg.get("event_emit_enabled") or mode == "off":
                out["reason"] = "event_emit_disabled" if not cfg.get("event_emit_enabled") else "mode_off"
                return out
            body = self._build_payload(
                channel,
                text=text,
                payload=payload,
                turn_id=turn_id,
                lang=lang,
                confidence=confidence,
                duration_ms=duration_ms,
                is_final=is_final,
            )
            if body is None:
                out["reason"] = "payload_invalid"
                return out
            store = self._ensure_store()
            if store is None:
                out["reason"] = "store_unavailable"
                return out

            envelope = self._envelope(
                store,
                event_type=event_type,
                privacy_class=privacy_class,
                agent_id=str(agent_id),
                session_id=str(session_id),
                body=body,
                turn_id=turn_id,
                causation_id=causation_id,
                event_id=event_id,
                ts=ts,
            )
            result = store.append(envelope)
            if result.error_code in ("event_sequence_conflict", "event_too_late"):
                # seq 漂移（多写者/迟到）：按库内连续前缀重算一次后重投，仍失败即放弃
                envelope = self._envelope(
                    store,
                    event_type=event_type,
                    privacy_class=privacy_class,
                    agent_id=str(agent_id),
                    session_id=str(session_id),
                    body=body,
                    turn_id=turn_id,
                    causation_id=causation_id,
                    event_id=event_id,
                    ts=ts,
                )
                result = store.append(envelope)
            out["event_id"] = result.event_id or None
            out["seq"] = result.seq if result.seq >= 0 else None
            if result.accepted:
                out["recorded"] = bool(result.persisted)
                out["reason"] = result.status
            else:
                out["reason"] = "rejected"
                out["error"] = result.error_code
        except Exception as exc:  # noqa: BLE001 - 事件通道绝不阻断主路径
            logger.warning("动机 v2 事件入库失败（已隔离）channel=%s: %s", channel, exc)
            out["reason"] = "error"
            out["error"] = type(exc).__name__
        return out

    def _envelope(
        self,
        store: Any,
        *,
        event_type: str,
        privacy_class: str,
        agent_id: str,
        session_id: str,
        body: Dict[str, Any],
        turn_id: Optional[str],
        causation_id: Optional[str],
        event_id: Optional[str],
        ts: Optional[str],
    ) -> Dict[str, Any]:
        """按库内当前连续前缀 + 1 组装信封（``seq`` 从 1 起算，``state_version`` 同步递增）。"""
        try:
            applied = int(store.checkpoint(agent_id, session_id))
        except Exception:  # noqa: BLE001 - 前缀不可读时按首事件起算
            applied = -1
        applied = max(applied, 0)
        try:
            state_version = int(getattr(store, "state_version", 0)) + 1
        except Exception:  # noqa: BLE001
            state_version = applied + 1
        stamp = ts or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        envelope: Dict[str, Any] = {
            "schema_version": 1,
            "event_id": event_id or f"evt-{uuid.uuid4().hex}",
            "cxo_agent_id": agent_id,
            "session_id": session_id,
            "seq": applied + 1,
            "ts": stamp,
            "type": event_type,
            "privacy_class": privacy_class,
            "state_version": state_version,
            "payload": body,
        }
        if turn_id:
            envelope["turn_id"] = str(turn_id)[:128]
        if causation_id:
            envelope["causation_id"] = str(causation_id)
            envelope["turn_id"] = envelope.get("turn_id") or "turn-unknown"
        return envelope

    # ------------------------------------------------------------------ episode 订阅
    def set_episode(self, episode: Optional[Dict[str, Any]]) -> None:
        """更新当前 episode 快照（T5 产出 → T12 订阅；``None`` 表示无活动 episode）。"""
        with self._lock:
            self._episode = dict(episode) if isinstance(episode, dict) else None

    def current_episode(self) -> Optional[Dict[str, Any]]:
        """读取当前 episode 快照（不存在返回 ``None``）。"""
        with self._lock:
            return dict(self._episode) if self._episode else None

    # ------------------------------------------------------------------ TTS
    def tts(
        self,
        baseline: Any = None,
        *,
        agent_id: str = "",
        session_id: str = "",
    ) -> AffectTtsResult:
        """TTS 通道：独立订阅 episode，返回情绪补丁（未启用时恒为基线同一对象）。

        ``enabled`` 且开关打开 → 返回合并后的 payload；``shadow``/``observe``/``off``
        或开关关闭/失败 → ``payload is baseline``（TR-12.2），``candidate`` 仅作审计。
        """
        try:
            cfg = self._config_snapshot()
            mode, _cause = self.effective_mode()
            if mode == "off":
                return AffectTtsResult(payload=baseline, mode=mode, reason="mode_off")
            if not cfg.get("tts_enabled"):
                return AffectTtsResult(payload=baseline, mode=mode, reason="switch_disabled")
            episode = self.current_episode()
            if not episode:
                return AffectTtsResult(payload=baseline, mode=mode, reason="no_episode")
            candidate = self._tts_candidate(episode)
            if candidate is None:
                return AffectTtsResult(payload=baseline, mode=mode, reason="no_candidate")
            if mode != "enabled":
                return AffectTtsResult(
                    payload=baseline,
                    candidate=candidate,
                    enabled=False,
                    applied=False,
                    reason=mode,
                    mode=mode,
                )
            return AffectTtsResult(
                payload=self._merge_tts(baseline, candidate),
                instruction=candidate,
                candidate=candidate,
                enabled=True,
                applied=True,
                reason="applied",
                mode=mode,
            )
        except Exception as exc:  # noqa: BLE001 - TTS 通道失败不得影响文本与 STEER
            logger.warning("动机 v2 TTS 通道失败（已隔离，沿用基线）: %s", exc)
            return AffectTtsResult(payload=baseline, reason="error", mode="off")

    @staticmethod
    def _tts_candidate(episode: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """episode → TTS 候选（情绪标签复用 T8 policy 的单一构造，文本为 T12 本地映射）。"""
        try:
            from server.autonomy.core.affect.policy import _tts_instruction  # noqa: WPS450

            instruction = _tts_instruction(episode)
        except Exception:  # noqa: BLE001 - 候选构造不可用即视为无候选
            return None
        if not instruction:
            return None
        label = str(instruction.get("emotion") or "")
        text = _AFFECT_LABEL_TTS_TEXT.get(label)
        if not text:
            return None
        payload = dict(instruction)
        payload["label"] = label
        payload["text"] = text
        payload["intensity"] = float(instruction.get("energy") or 0.0)
        payload["confidence"] = float(episode.get("confidence") or 0.0)
        return payload

    @staticmethod
    def _merge_tts(baseline: Any, candidate: Dict[str, Any]) -> Any:
        """把候选并入基线 TTS payload（基线为 dict 时保序合并，否则退化为候选本身）。"""
        if isinstance(baseline, dict):
            merged = dict(baseline)
            merged.update(
                {
                    "emotion": candidate.get("emotion"),
                    "energy": candidate.get("energy"),
                    "steadiness": candidate.get("steadiness"),
                    "affect_source": candidate.get("source"),
                    "tts_instruction": {
                        "text": candidate.get("text"),
                        "intensity": candidate.get("intensity"),
                        "confidence": candidate.get("confidence"),
                    },
                }
            )
            return merged
        return dict(candidate)

    # ------------------------------------------------------------------ 规划上下文
    def prompt_context(
        self,
        *,
        agent_id: str = "",
        session_id: str = "",
        needs: Any = None,
        emotion: Any = None,
        reason: Optional[str] = None,
    ) -> Optional[str]:
        """自主规划上下文补充段：``prompt_context_enabled`` 且 ``enabled`` 时返回文本。

        关闭（含 off/observe/shadow/开关 false/无数据）时返回 ``None``，调用方据此
        保持 v1 行为（TR-12.1：权限与提示词之外的一切不变）。
        """
        try:
            cfg = self._config_snapshot()
            mode, _cause = self.effective_mode()
            if mode != "enabled" or not cfg.get("prompt_context_enabled"):
                return None
            episode = self.current_episode() if emotion is None else emotion
            lines: List[str] = []
            need_items = self._need_items(needs if needs is not None else (episode or {}).get("needs"))
            if need_items:
                lines.append(
                    "需求: " + ", ".join(f"{name}={value:.2f}" for name, value in need_items)
                )
            affect_line = self._affect_line(episode if isinstance(episode, dict) else None)
            if affect_line:
                lines.append(affect_line)
            if reason and str(reason).strip():
                lines.append(f"决策理由: {str(reason).strip()[:400]}")
            if not lines:
                return None
            return "【动机上下文】\n" + "\n".join(lines)
        except Exception as exc:  # noqa: BLE001 - 上下文不可用即不注入（保持 v1）
            logger.warning("动机 v2 规划上下文生成失败（已隔离）: %s", exc)
            return None

    @staticmethod
    def _need_items(needs: Any) -> List[Tuple[str, float]]:
        """need 快照归一为 ``[(need_id, value)]``（顺序稳定；未知形状返回空表）。"""
        items: List[Tuple[str, float]] = []
        if isinstance(needs, dict):
            for name, raw in needs.items():
                value = raw.get("value") if isinstance(raw, dict) else raw
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    items.append((str(name), float(value)))
        elif isinstance(needs, (list, tuple)):
            for raw in needs:
                if not isinstance(raw, dict):
                    continue
                value = raw.get("value")
                if raw.get("need_id") and isinstance(value, (int, float)) and not isinstance(value, bool):
                    items.append((str(raw["need_id"]), float(value)))
        return sorted(items, key=lambda row: row[0])

    @staticmethod
    def _affect_line(episode: Optional[Dict[str, Any]]) -> Optional[str]:
        """episode → 情绪摘要行（无 episode 返回 ``None``）。"""
        if not episode:
            return None
        try:
            from server.autonomy.core.affect.policy import _emotion_label  # noqa: WPS450

            label = _emotion_label(
                float(episode.get("valence") or 0.0), float(episode.get("arousal") or 0.0)
            )
        except Exception:  # noqa: BLE001 - 标签不可用即不注入情绪行
            return None
        meaning = _AFFECT_LABEL_TTS_TEXT.get(label, label)
        return (
            f"情绪: {label}（{meaning}）valence={float(episode.get('valence') or 0.0):.2f}, "
            f"arousal={float(episode.get('arousal') or 0.0):.2f}, "
            f"confidence={float(episode.get('confidence') or 0.0):.2f}"
        )


#: 进程级单例（首次使用时创建）
_AFFECT_CHANNEL: Optional[AffectChannel] = None
_AFFECT_CHANNEL_LOCK = threading.RLock()


def get_affect_channel() -> AffectChannel:
    """返回进程级通道桥单例（惰性创建）。"""
    global _AFFECT_CHANNEL
    with _AFFECT_CHANNEL_LOCK:
        if _AFFECT_CHANNEL is None:
            _AFFECT_CHANNEL = AffectChannel()
        return _AFFECT_CHANNEL


def set_affect_channel(channel: Optional[AffectChannel]) -> None:
    """注入/替换通道桥（测试与装配用；``None`` 等价于重置）。"""
    global _AFFECT_CHANNEL
    with _AFFECT_CHANNEL_LOCK:
        _AFFECT_CHANNEL = channel


def reset_affect_channel() -> None:
    """清除单例，下次访问重新按配置创建。"""
    set_affect_channel(None)


def record_affect_event(channel: str, **kwargs: Any) -> Dict[str, Any]:
    """事件单点入库的进程级入口（所有调用点只经此函数，绝不直连存储）。"""
    try:
        return get_affect_channel().record_event(channel, **kwargs)
    except Exception as exc:  # noqa: BLE001 - 双保险：单例构造失败也不阻断调用方
        logger.warning("动机 v2 事件入口不可用（已隔离）: %s", exc)
        return {"recorded": False, "reason": "error", "event_id": None, "error": type(exc).__name__}


def record_action_result(
    *,
    action_id: str,
    outcome: str,
    agent_id: str,
    session_id: str,
    tool_name: Optional[str] = None,
    error_code: Optional[str] = None,
    latency_ms: Optional[float] = None,
    event_id: Optional[str] = None,
) -> Dict[str, Any]:
    """自主行动结果入库（``outcome`` 只能来自真实执行结果，禁止模型自报）。"""
    payload: Dict[str, Any] = {"action_id": str(action_id or "unknown"), "outcome": str(outcome)}
    if tool_name is not None:
        payload["tool_name"] = str(tool_name)[:128]
    if error_code is not None:
        payload["error_code"] = str(error_code)[:128]
    if isinstance(latency_ms, (int, float)) and not isinstance(latency_ms, bool):
        payload["latency_ms"] = max(0.0, float(latency_ms))
    return record_affect_event(
        "action_result",
        agent_id=agent_id,
        session_id=session_id,
        payload=payload,
        event_id=event_id,
    )


def resolve_affect_tts(
    baseline: Any = None, *, agent_id: str = "", session_id: str = ""
) -> AffectTtsResult:
    """TTS 通道进程级入口（失败恒返回基线，调用方无需 try/except）。"""
    try:
        return get_affect_channel().tts(baseline, agent_id=agent_id, session_id=session_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("动机 v2 TTS 入口不可用（已隔离，沿用基线）: %s", exc)
        return AffectTtsResult(payload=baseline, reason="error")


def resolve_affect_prompt_context(**kwargs: Any) -> Optional[str]:
    """规划上下文通道进程级入口（失败返回 ``None``，调用方保持 v1 行为）。"""
    try:
        return get_affect_channel().prompt_context(**kwargs)
    except Exception as exc:  # noqa: BLE001
        logger.warning("动机 v2 规划上下文入口不可用（已隔离）: %s", exc)
        return None