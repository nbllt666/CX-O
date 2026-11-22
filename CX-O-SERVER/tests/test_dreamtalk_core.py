"""DreamTalk 核心层测试：模式决策、内容闸门与角色提示词。

移植自上游 CX-D 的 ``test_modes.py`` / ``test_filter.py`` / ``test_personas.py``，
按 CX-O 的 ``select_mode`` / ``check_text`` / ``system_prompt`` 签名改写。
本文件只测纯领域逻辑，不启动 HTTP、不触碰 SQLite 或真实 LLM。

覆盖：
1. 模式决策：显式模式短路、空素材不选记忆梦、记忆 >= 3 降低无梦权重、
   情绪强度 >= 0.7 偏向天马行空、上一场无梦衰减、权重归一化与全零回退；
2. 内容闸门：六类事实性断言命中、正常梦境放行、``REWRITE_HINT`` 非空；
3. 角色提示词：memory / wild 两套提示词均含不越权、不给选项、
   不断言真实经历、不解释总结等约束。

运行：python -m pytest tests/test_dreamtalk_core.py -q
"""

from __future__ import annotations

import pytest

from server.autonomy.dreamtalk.core.errors import InvalidMode, NoMemoryMaterial
from server.autonomy.dreamtalk.core.filter import (
    CORRECTION_INSTRUCTION,
    REWRITE_HINT,
    check_text,
    is_clean,
)
from server.autonomy.dreamtalk.core.models import (
    MODE_DREAMLESS,
    MODE_MEMORY,
    MODE_WILD,
    SPEAKER_DIRECTOR,
    SPEAKER_DREAMER,
    Emotion,
    MemoryMaterial,
)
from server.autonomy.dreamtalk.core.modes import ModeWeights, select_mode
from server.autonomy.dreamtalk.core.personas import material_block, system_prompt


class _FixedRandom:
    """固定随机源：返回构造时给定的 roll 值。"""

    def __init__(self, value: float):
        self.value = value

    def random(self) -> float:
        """返回固定随机值。"""
        return self.value


def _select(
    memories,
    *,
    emotion: Emotion = None,
    roll: float = 0.0,
    weights: ModeWeights = None,
    forced: str = None,
    last_mode: str = None,
):
    """以默认权重与固定随机源调用 ``select_mode``，减少样板代码。"""
    return select_mode(
        list(memories),
        emotion if emotion is not None else Emotion(),
        weights if weights is not None else ModeWeights(),
        _FixedRandom(roll),
        forced=forced,
        last_mode=last_mode,
    )


# --------------------------------------------------------------------------- #
# 1. 模式决策
# --------------------------------------------------------------------------- #


def test_forced_mode_short_circuits_auto_decision():
    """显式模式直接采用，reason 标记「手动指定」；非法模式与空素材记忆梦被拒。"""
    mode, reason = _select(
        ["午后便利店的旧歌"], roll=0.99, forced=MODE_MEMORY
    )
    assert mode == MODE_MEMORY
    assert "手动指定" in reason

    wild_mode, wild_reason = _select([], roll=0.0, forced=MODE_WILD)
    assert wild_mode == MODE_WILD
    assert "手动指定" in wild_reason

    with pytest.raises(NoMemoryMaterial):
        _select([], roll=0.0, forced=MODE_MEMORY)
    with pytest.raises(InvalidMode):
        _select(["一条旧围巾"], roll=0.0, forced="normal")


def test_empty_material_never_selects_memory():
    """没有任何记忆碎片时，自动模式绝不落入记忆梦。"""
    for roll in (0.0, 0.1, 0.5, 0.9, 0.999):
        mode, reason = _select([], roll=roll)
        assert mode in {MODE_WILD, MODE_DREAMLESS}
        assert "记忆的碎片" not in reason


def test_three_memories_lower_dreamless_weight():
    """记忆 >= 3 条时降低无梦权重，同一随机值从无梦翻到天马行空。"""
    two_mode, _ = _select(["窗台的灰", "没有寄出的信"], roll=0.85)
    three_mode, three_reason = _select(
        ["窗台的灰", "没有寄出的信", "地铁里有人吹口哨"], roll=0.85
    )
    assert two_mode == MODE_DREAMLESS
    assert three_mode == MODE_WILD
    assert "3 条记忆" in three_reason


def test_high_emotion_biases_wild_at_threshold():
    """情绪强度 >= 0.7 时偏向天马行空，0.69 不触发该偏置。"""
    memories = ["地铁里有人吹口哨", "雨停在半空", "钥匙找不到锁"]

    high_mode, high_reason = _select(
        memories, emotion=Emotion(valence=0.4, arousal=0.3), roll=0.5
    )
    assert high_mode == MODE_WILD
    assert "情绪翻涌" in high_reason

    below_mode, below_reason = _select(
        memories, emotion=Emotion(valence=0.39, arousal=0.3), roll=0.5
    )
    assert below_mode == MODE_MEMORY
    assert "情绪翻涌" not in below_reason


def test_previous_dreamless_session_decays():
    """上一场为无梦时降低无梦权重，同一随机值从无梦翻到天马行空。"""
    memories = ["一封没有寄出的信", "窗台的灰"]
    normal_mode, _ = _select(memories, roll=0.9, last_mode=MODE_WILD)
    after_blank, after_reason = _select(
        memories, roll=0.9, last_mode=MODE_DREAMLESS
    )
    assert normal_mode == MODE_DREAMLESS
    assert after_blank == MODE_WILD
    assert "昨夜刚经历过无梦" in after_reason


def test_weights_are_normalized_across_modes():
    """三模式等权重时按 1/3 归一化落点，而非按原始数值直接比较。"""
    equal = ModeWeights(memory=1.0, wild=1.0, dreamless=1.0)
    assert _select(["一条旧围巾"], roll=0.5, weights=equal)[0] == MODE_WILD
    assert _select(["一条旧围巾"], roll=0.9, weights=equal)[0] == MODE_DREAMLESS


def test_all_zero_or_negative_weights_fall_back_to_defaults():
    """全零 / 全负权重回退默认权重，仍能选中记忆梦。"""
    for weights in (
        ModeWeights(memory=0.0, wild=0.0, dreamless=0.0),
        ModeWeights(memory=-1.0, wild=-0.5, dreamless=0.0),
    ):
        mode, _ = _select(["一条旧围巾"], roll=0.0, weights=weights)
        assert mode == MODE_MEMORY


def test_roll_value_one_is_clamped_not_missed():
    """随机值为 1.0 时被夹到区间内，不会落空后错误返回默认模式。"""
    mode, _ = _select(["一条旧围巾"], roll=1.0)
    assert mode == MODE_DREAMLESS


# --------------------------------------------------------------------------- #
# 2. 内容闸门
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "text",
    [
        "你昨天答应过我要一起去看海。",
        "你刚才明明站在门口。",
        "你说过那盏灯不会灭。",
        "你曾经把它埋在树下。",
        "你做了那件谁都不愿提起的事。",
        "我记得你把钥匙放进了杯子。",
    ],
)
def test_six_factual_assertions_are_blocked(text: str):
    """六类事实性断言全部命中，且判定为不干净。"""
    assert check_text(text)
    assert not is_clean(text)


@pytest.mark.parametrize(
    "text",
    [
        "雾从地板缝里升起来，走廊尽头有一盏不断换色的灯。",
        "我把影子折成纸船，放进铁轨之间的水里。",
        "",
        "   ",
    ],
)
def test_normal_dream_text_passes_gate(text: str):
    """正常梦境文本与空白文本放行。"""
    assert check_text(text) == []
    assert is_clean(text)


def test_rewrite_hint_is_non_empty_and_actionable():
    """纠正提示非空，且明确要求只改写、不解释，并点名禁止的事实断言。"""
    assert REWRITE_HINT.strip()
    assert CORRECTION_INSTRUCTION == REWRITE_HINT
    for keyword in ("改写", "事实断言", "不要解释", "你昨天"):
        assert keyword in REWRITE_HINT


# --------------------------------------------------------------------------- #
# 3. 角色提示词
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("mode", [MODE_MEMORY, MODE_WILD])
@pytest.mark.parametrize("speaker", [SPEAKER_DIRECTOR, SPEAKER_DREAMER])
def test_both_modes_keep_shared_contract(speaker: str, mode: str):
    """memory / wild 两套提示词都含不越权、不给选项、不断言真实经历、不解释总结。"""
    prompt = system_prompt(speaker, mode)
    for keyword in (
        "不给选项",
        "不向读者提问",
        "不断言用户的真实经历",
        "不解释、不总结",
    ):
        assert keyword in prompt


def test_director_prompt_does_not_speak_for_dreamer():
    """导演提示词禁止替梦者行动、决定与写内心独白，并把行动权留给梦者。"""
    prompt = system_prompt(SPEAKER_DIRECTOR, MODE_MEMORY)
    for keyword in (
        "禁止替梦者行动",
        "禁止替梦者做决定",
        "禁止写梦者的内心独白",
        "把行动权完整留给梦者",
    ):
        assert keyword in prompt


def test_dreamer_prompt_does_not_speak_for_others():
    """梦者提示词禁止代替其他角色说话或替导演总结。"""
    prompt = system_prompt(SPEAKER_DREAMER, MODE_MEMORY)
    for keyword in ("禁止代替其他角色说话", "禁止替潜意识导演总结场景"):
        assert keyword in prompt


def test_memory_and_wild_mode_prompts_differ():
    """记忆梦与天马行空的模式段落不同，且各自带模式关键词。"""
    memory_prompt = system_prompt(SPEAKER_DREAMER, MODE_MEMORY)
    wild_prompt = system_prompt(SPEAKER_DREAMER, MODE_WILD)

    assert "【记忆梦】" in memory_prompt
    assert "【天马行空】" in wild_prompt
    assert "天马行空" not in memory_prompt
    assert memory_prompt != wild_prompt


def test_material_block_marks_memories_as_latent_images():
    """素材块把记忆标注为潜在意象，并渲染记忆 / 意象 / 情绪基调。"""
    block = material_block(
        MemoryMaterial(
            day_memories=["便利店的旧歌"],
            entities=["旧钥匙"],
            emotion=Emotion(0.2, 0.3),
        )
    )
    assert "只作潜在意象" in block
    assert "便利店的旧歌" in block
    assert "旧钥匙" in block
    assert "valence=0.20" in block
    assert "arousal=0.30" in block
