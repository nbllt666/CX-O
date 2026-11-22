"""DreamTalk LLM 适配器：确定性离线 Mock 与 CX-O 模型路由兼容层。

本模块只做端口适配，不导入 ``ModelRouter`` 类（以鸭子类型调用
``router.get_client(model).chat(...)``），便于测试注入替身。回合失败或返回空
内容时降级为确定性离线文本，绝不向梦境编排层抛出异常。
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Optional, Sequence

logger = logging.getLogger(__name__)

_DIRECTOR_LINES = (
    "潮水从天花板上退下去，露出一排倒挂的窗。窗里没有房间，只有缓慢移动的森林。"
    "远处有人叫你的名字，声音却像从水底传来。",
    "走廊尽头的灯忽然全部转向你。墙纸下面有细小的翅膀在扑动，"
    "一张没有地址的明信片从门缝滑进来，落在地板上，慢慢洇出蓝墨水。",
    "站台开始向上升，像被谁提起来的一块布。铁轨之间长出一片麦田，麦穗上挂着钥匙。"
    "风从相反的方向吹，把所有的钟表拨慢了一分钟。",
    "雨从地面往天上落，街角的邮筒慢慢长高。你听见有人在你背后翻动一本很厚的书，"
    "纸页间夹着细小的雷声。",
    "所有的门同时打开，门后是同一个月台。月台上站着一排撑伞的人，伞面上印着不同的天气。",
    "房间开始像抽屉一样被拉开，每一层都装着不同年份的下午。"
    "灰尘在光里悬停，像一群不肯落地的鸟。",
)

_DREAMER_LINES = (
    "我把那张明信片捡起来，纸面像皮肤一样温热。字迹在指尖下重新排列，"
    "变成一条我从未走过的街。我沿着街走下去，路灯一盏盏低头看我。",
    "我伸手碰了碰麦穗上的钥匙，整片田野忽然安静下来。"
    "远处有一扇门在麦浪里开合，我朝它跑去，脚下的土却像水一样漫过脚踝。",
    "我推开那扇没有把手的门，里面是白天的厨房，只是所有东西都浮在半空。"
    "我抓住一只杯子，杯底映出另一片天空。",
    "我走进那排撑伞的人中间，伞面上的天气开始下雨。"
    "我伸手接住一滴，它在我掌心里变成一枚小小的钥匙。",
    "我拉开最底层的抽屉，里面躺着一条没有尽头的河。"
    "我俯身去看，河面映出一个正在醒来的我。",
    "我把雷声揣进口袋，继续沿着月台走。"
    "身后的门一扇接一扇合上，脚步声却始终比我快半步。",
)

_MOCK_SUMMARIES = (
    {
        "title": "倒挂的窗",
        "summary": "潮水退去后，窗里长出一片森林。我一直走到麦田尽头，钥匙在口袋里发烫，像一句还没说出口的话。",
        "emotion_residue": {"valence": 0.2, "arousal": 0.4},
    },
    {
        "title": "月台上的雨",
        "summary": "所有的门同时打开，门后站着撑伞的人。我接住一滴雨，它变成钥匙；再抬头时，月台已经开往另一个年份。",
        "emotion_residue": {"valence": 0.1, "arousal": 0.5},
    },
    {
        "title": "抽屉里的河",
        "summary": "房间像抽屉一样被一层层拉开，最底层躺着一条河。我俯身去看，河面映出一个正在醒来的人。",
        "emotion_residue": {"valence": -0.1, "arousal": 0.3},
    },
)

_SUMMARY_MARKER = "梦醒后的记录者"
_DIRECTOR_MARKER = "【你的身份：潜意识导演】"


class MockLLMClient:
    """确定性离线 LLM：无网络也能完整体验双 LLM 梦境。

    Args:
        seed: 文本选择偏移量；相同 seed 与相同调用序列必然产生相同输出。
    """

    def __init__(self, seed: int = 0):
        self.calls = 0
        self._seed = int(seed)

    async def chat(self, messages: Sequence[Any], *, temperature: float = 0.0) -> str:
        """按 system 提示判定角色，返回确定性的中文梦境文本。"""
        self.calls += 1
        system = _system_content(messages)
        if _SUMMARY_MARKER in system:
            summary = _MOCK_SUMMARIES[(self.calls + self._seed) % len(_MOCK_SUMMARIES)]
            return json.dumps(summary, ensure_ascii=False)
        index = (self.calls + self._seed) % len(_DIRECTOR_LINES)
        if _DIRECTOR_MARKER in system:
            return _DIRECTOR_LINES[index]
        return _DREAMER_LINES[index]


class CXOModelRouterAdapter:
    """把 CX-O ``router.get_client(model).chat(...)`` 包装成 DreamTalk LLM 端口。

    响应兼容 ``.content`` 属性与纯字符串两种形态；模型不可用、调用异常或返回
    空内容时降级到 ``fallback``（默认确定性 Mock），保证单回合失败不中断整场梦。

    Args:
        router: 具备 ``get_client(model)`` 的模型路由（鸭子类型，不限具体类）
        model: 模型槽位名（如 ``dream``）
        fallback: 降级客户端，缺省为 ``MockLLMClient()``
    """

    def __init__(self, router: Any, model: str, fallback: Optional[MockLLMClient] = None):
        self._router = router
        self._model = model or "dream"
        self._fallback = fallback if fallback is not None else MockLLMClient()

    async def chat(self, messages: Sequence[Any], *, temperature: float = 0.0) -> str:
        """调用 CX-O 模型客户端；失败时返回 fallback 文本。"""
        try:
            client = self._router.get_client(self._model)
            if client is None:
                raise RuntimeError(f"模型 {self._model} 不可用")
            response = await client.chat(
                messages=[
                    {
                        "role": str(_message_field(message, "role", "user")),
                        "content": str(_message_field(message, "content", "")),
                    }
                    for message in messages
                ],
                stream=False,
                temperature=float(temperature),
            )
            if getattr(response, "error", None):
                raise RuntimeError(str(response.error))
            content = getattr(response, "content", None)
            if content is None and isinstance(response, str):
                content = response
            if not isinstance(content, str) or not content.strip():
                raise ValueError("模型返回了空内容")
            return content
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单回合失败降级，不阻断梦境
            logger.warning("CX-O 模型路由调用失败，回退离线文本: %s", exc)
            return await self._fallback.chat(messages, temperature=temperature)


# ------------------------------------------------------------------ 内部工具
def _system_content(messages: Sequence[Any]) -> str:
    """取第一条 system 消息内容；缺失时返回空串。"""
    for message in messages:
        if str(_message_field(message, "role", "")) == "system":
            return str(_message_field(message, "content", "") or "")
    return ""


def _message_field(message: Any, name: str, default: Any) -> Any:
    """兼容对象属性与字典两种消息形态。"""
    if isinstance(message, dict):
        return message.get(name, default)
    return getattr(message, name, default)
