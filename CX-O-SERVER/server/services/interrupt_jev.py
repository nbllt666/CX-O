"""全双工打断判定：类 JEV 纯逻辑客户端（不依赖 HTTP / 模型运行时）。

设计契约（已冻结）：

* 四态标签 ``CANONICAL_LABELS = ("CONTINUE", "INTERRUPT", "REPLY", "SILENT")`` 顺序冻结；
* 通过注入的 ``call_choice_tokens`` 取回概率映射 / logits 序列 / JSON 字符串（可同步可异步），
  本模块不 import httpx / torch，也不 import ``server/autonomy/core/affect/jev_client.py``，
  保持纯逻辑、单测无网络可跑；
* 解析语义对齐 ``JevClient._parse``：概率键集合 / 有限性 / [0,1] / 概率和容差 / softmax 温度；
* 任何异常都在内部转为降级结果，绝不外抛；降级结果禁止伪造 probabilities；
* 连续失败达到 ``fail_threshold`` 后熔断，冷却到期后半开允许一次探测。

运行：python -m pytest tests/test_interrupt_jev.py -q
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

#: 四态标签规范顺序（冻结）：并列 argmax 时取本顺序下标最小者
CANONICAL_LABELS: tuple[str, ...] = ("CONTINUE", "INTERRUPT", "REPLY", "SILENT")

#: 合法降级原因词表（``""`` 表示未降级）
DEGRADED_REASONS: tuple[str, ...] = (
    "timeout",
    "invalid_json",
    "out_of_range",
    "schema_mismatch",
    "circuit_open",
)


# ---------------------------------------------------------------- 配置模型
def _as_float(value: Any, default: float) -> float:
    """安全取浮点数：bool 不当数值，非有限值 / 非法类型回落默认值。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    result = float(value)
    if not math.isfinite(result):
        return default
    return result


def _as_int(value: Any, default: int) -> int:
    """安全取整数：bool 不当数值，浮点仅接受整数值，非法类型回落默认值。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return default


def _as_bool(value: Any, default: bool) -> bool:
    """安全取布尔值：仅接受真正的 bool，其余回落默认值。"""
    if isinstance(value, bool):
        return value
    return default


def _as_str(value: Any, default: str) -> str:
    """安全取非空字符串：去首尾空白，空串 / 非字符串回落默认值。"""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return default


@dataclass(frozen=True)
class InterruptJevConfig:
    """类 JEV 打断判定客户端配置（默认值见冻结契约）。"""

    timeout_ms: float = 150.0
    min_confidence: float = 0.6
    reply_min_confidence: float = 0.65
    interrupt_margin: float = 0.15
    min_interval_ms: float = 120.0
    min_speech_duration_ms: float = 300.0
    guard_first_chunk: bool = True
    temperature: float = 1.0
    probability_sum_tolerance: float = 1e-5
    fail_threshold: int = 3
    cooldown_ms: float = 10000.0
    endpoint: str = "http://127.0.0.1:8010"
    model: str = ""
    fallback_mode: str = "independent_llm"
    label_tokens: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict) -> "InterruptJevConfig":
        """从配置字典解析出 ``InterruptJevConfig``（容错 + 忽略未知键）。

        兼容入参形态：

        * 直接传入 ``agent_interrupt.jev`` 子节；
        * 传入 ``agent_interrupt`` 节（含 ``jev`` 子节，``fallback_mode`` 可在节顶层）；
        * 传入整份配置（含 ``agent_interrupt`` 节）。

        ``circuit_breaker`` 支持 ``{fail_threshold, cooldown_ms}`` 嵌套，也兼容
        直接写在子节顶层的同名键；非法的 ``label_tokens`` 置为空 dict。
        """
        defaults = cls()
        if not isinstance(data, Mapping):
            return defaults

        # 1) 定位 jev 子节与可能的顶层 fallback_mode 来源
        outer: Mapping[str, Any] = data
        section: Mapping[str, Any] = data
        agent_interrupt = data.get("agent_interrupt")
        if isinstance(agent_interrupt, Mapping):
            outer = agent_interrupt
            jev_section = agent_interrupt.get("jev")
            section = jev_section if isinstance(jev_section, Mapping) else agent_interrupt
        else:
            jev_section = data.get("jev")
            if isinstance(jev_section, Mapping):
                section = jev_section

        # 2) 熔断参数：兼容 circuit_breaker 嵌套与顶层同名键
        circuit = section.get("circuit_breaker")
        if not isinstance(circuit, Mapping):
            circuit = {}
        fail_threshold_raw = circuit.get("fail_threshold", section.get("fail_threshold"))
        cooldown_raw = circuit.get("cooldown_ms", section.get("cooldown_ms"))

        # 3) fallback_mode：jev 子节 → 外层节 → 整份配置逐级兼容
        fallback_raw = section.get("fallback_mode")
        if not isinstance(fallback_raw, str) or not fallback_raw.strip():
            fallback_raw = outer.get("fallback_mode")
        if not isinstance(fallback_raw, str) or not fallback_raw.strip():
            fallback_raw = data.get("fallback_mode")

        # 4) label_tokens：非 dict 时置空 dict；仅保留 str→str 项
        raw_tokens = section.get("label_tokens")
        if isinstance(raw_tokens, Mapping):
            label_tokens = {
                key: value
                for key, value in raw_tokens.items()
                if isinstance(key, str) and isinstance(value, str)
            }
        else:
            label_tokens = {}

        # 5) endpoint 缺省保持默认；非空字符串去掉尾随斜杠
        endpoint_raw = section.get("endpoint")
        if isinstance(endpoint_raw, str) and endpoint_raw.strip():
            endpoint = endpoint_raw.strip().rstrip("/") or defaults.endpoint
        else:
            endpoint = defaults.endpoint

        return cls(
            timeout_ms=_as_float(section.get("timeout_ms"), defaults.timeout_ms),
            min_confidence=_as_float(section.get("min_confidence"), defaults.min_confidence),
            reply_min_confidence=_as_float(
                section.get("reply_min_confidence"), defaults.reply_min_confidence
            ),
            interrupt_margin=_as_float(section.get("interrupt_margin"), defaults.interrupt_margin),
            min_interval_ms=_as_float(section.get("min_interval_ms"), defaults.min_interval_ms),
            min_speech_duration_ms=_as_float(
                section.get("min_speech_duration_ms"), defaults.min_speech_duration_ms
            ),
            guard_first_chunk=_as_bool(
                section.get("guard_first_chunk"), defaults.guard_first_chunk
            ),
            temperature=_as_float(section.get("temperature"), defaults.temperature),
            probability_sum_tolerance=_as_float(
                section.get("probability_sum_tolerance"), defaults.probability_sum_tolerance
            ),
            fail_threshold=_as_int(fail_threshold_raw, defaults.fail_threshold),
            cooldown_ms=_as_float(cooldown_raw, defaults.cooldown_ms),
            endpoint=endpoint,
            model=_as_str(section.get("model"), defaults.model),
            fallback_mode=_as_str(fallback_raw, defaults.fallback_mode),
            label_tokens=label_tokens,
        )


# ---------------------------------------------------------------- 结果模型
@dataclass
class InterruptJevResult:
    """一次打断判定的结果（含降级与生效 decision）。

    * ``decision``：经阈值门控后的生效决策（CONTINUE / INTERRUPT / REPLY / SILENT）；
    * ``raw_decision``：argmax 原始结果；降级时为空串；
    * ``probabilities``：规范化概率映射；降级时**必须为 None**（禁止伪造中性）；
    * ``confidence``：最大概率；降级时为 0.0；
    * ``elapsed_ms``：本次判定耗时（毫秒）；
    * ``degraded`` / ``degraded_reason`` / ``circuit_open``：降级与熔断状态；
      熔断打开（含半开探测在途）期间直接短路返回 ``degraded_reason="circuit_open"``
      且 ``circuit_open=True``（区别于真实调用超时的 ``"timeout"``）。
    """

    decision: str
    raw_decision: str = ""
    probabilities: Optional[dict[str, float]] = None
    confidence: float = 0.0
    elapsed_ms: float = 0.0
    degraded: bool = False
    degraded_reason: str = ""
    circuit_open: bool = False


class _JevFormatError(ValueError):
    """内部解析异常：``kind`` 直接映射 ``degraded_reason``。"""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


# ---------------------------------------------------------------- 客户端
class InterruptJevClient:
    """类 JEV 四态打断判定客户端（纯逻辑，注入 callable 与时钟）。

    熔断语义：连续失败达到 ``fail_threshold`` 后打开；熔断短路期间不调用 callable，
    直接返回降级结果 ``degraded_reason="circuit_open", circuit_open=True``，
    ``probabilities`` 恒为 None；冷却到期后进入半开允许一次探测。
    """

    def __init__(
        self,
        call_choice_tokens: Optional[Callable[[Any, Mapping[str, str]], Any]] = None,
        *,
        config: Optional[InterruptJevConfig] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """注入 ``call_choice_tokens``（可同步可异步）与单一时间源 ``clock``（秒）。

        ``call_choice_tokens`` 签名：``call(messages, label_tokens)``，可返回
        ``Sequence[float]``（logits）/ ``Mapping[str, float]``（概率）/ ``str``（JSON）
        或对应 awaitable；为 None 时 ``evaluate`` 直接降级为 ``schema_mismatch``。
        """
        self._call = call_choice_tokens
        self._config = config if config is not None else InterruptJevConfig()
        self._clock = clock
        self._consecutive_failures: int = 0
        self._circuit_open: bool = False
        self._opened_at: Optional[float] = None
        self._probe_in_flight: bool = False

    # ---- 公共属性与方法
    @property
    def circuit_open(self) -> bool:
        """当前断路器是否处于打开（含半开探测中）状态。"""
        return self._circuit_open

    @property
    def consecutive_failures(self) -> int:
        """当前连续失败次数（便于测试与观测）。"""
        return self._consecutive_failures

    def reset_stats(self) -> None:
        """重置熔断统计（连续失败计数 / 断路器 / 冷却窗口）。"""
        self._consecutive_failures = 0
        self._circuit_open = False
        self._opened_at = None
        self._probe_in_flight = False

    async def evaluate(
        self,
        messages: Any,
        label_tokens: Optional[Mapping[str, str]] = None,
    ) -> InterruptJevResult:
        """执行一次打断判定；任何异常都降级返回，绝不外抛。"""
        started = self._clock()

        # 1) label 集解析：参数优先，其次配置；为空不调用 callable
        tokens = self._resolve_label_tokens(label_tokens)
        if not tokens or self._call is None:
            return self._degraded("schema_mismatch", started)

        # 2) 熔断闸门：打开期间不调用 callable；冷却到期后半开允许一次探测
        probe = False
        if self._circuit_open:
            opened_at = self._opened_at if self._opened_at is not None else started
            open_elapsed_ms = max(0.0, (self._clock() - opened_at) * 1000.0)
            if open_elapsed_ms < self._config.cooldown_ms or self._probe_in_flight:
                # 熔断短路：degraded_reason 明确标记 circuit_open（区别于真实调用超时）
                return self._degraded("circuit_open", started, circuit_open=True)
            probe = True
            self._probe_in_flight = True

        # 3) 调用 callable（同步 / 异步统一支持），超时或异常一律降级
        raw: Any = None
        fail_reason = ""
        try:
            raw = self._call(messages, tokens)
            if inspect.isawaitable(raw):
                raw = await asyncio.wait_for(
                    raw, timeout=max(0.0, self._config.timeout_ms / 1000.0)
                )
        except Exception as exc:  # noqa: BLE001 - 判定分支任何异常都只允许降级
            fail_reason = self._classify_exception(exc)
        except BaseException:
            # CancelledError 等非普通异常：清理探测标记后原样上抛
            if probe:
                self._probe_in_flight = False
            raise

        if fail_reason:
            if probe:
                self._probe_in_flight = False
            return self._record_failure(fail_reason, started)

        elapsed_ms = self._elapsed_ms(started)
        if elapsed_ms > self._config.timeout_ms:
            if probe:
                self._probe_in_flight = False
            return self._record_failure("timeout", started)

        # 4) 解析概率（字符串 JSON / 映射 / logits 序列）
        try:
            probabilities = self._parse(raw)
        except _JevFormatError as exc:
            if probe:
                self._probe_in_flight = False
            return self._record_failure(exc.kind, started)
        except Exception:  # noqa: BLE001 - 解析分支任何异常都只允许降级
            if probe:
                self._probe_in_flight = False
            return self._record_failure("schema_mismatch", started)

        if probe:
            self._probe_in_flight = False

        # 7) 成功调用：清零连续失败计数并关闭断路器
        self._consecutive_failures = 0
        self._circuit_open = False
        self._opened_at = None

        # 5) argmax（并列取规范顺序下标最小者）
        raw_decision = self._argmax(probabilities)
        confidence = max(probabilities.values())

        # 6) 阈值门控（与 argmax 分离；raw_decision / probabilities / confidence 始终保留）
        decision = self._apply_thresholds(raw_decision, probabilities)

        return InterruptJevResult(
            decision=decision,
            raw_decision=raw_decision,
            probabilities=probabilities,
            confidence=confidence,
            elapsed_ms=elapsed_ms,
            degraded=False,
            degraded_reason="",
            circuit_open=False,
        )

    # ---- 内部工具
    def _resolve_label_tokens(self, label_tokens: Optional[Mapping[str, str]]) -> dict[str, str]:
        """解析 label 映射：参数优先，否则配置；非映射或空映射返回空 dict。"""
        source = label_tokens if label_tokens is not None else self._config.label_tokens
        if not isinstance(source, Mapping) or not source:
            return {}
        return {str(key): str(value) for key, value in source.items()}

    def _elapsed_ms(self, started: float) -> float:
        """计算自 ``started`` 起的毫秒耗时（非负）。"""
        return max(0.0, (self._clock() - started) * 1000.0)

    @staticmethod
    def _classify_exception(exc: BaseException) -> str:
        """异常 → ``degraded_reason``：传输异常保留自身 reason，连接类归 timeout，其余 schema_mismatch。"""
        reason = getattr(exc, "reason", None)
        if isinstance(reason, str) and reason in DEGRADED_REASONS:
            return reason
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError, OSError, ConnectionError)):
            return "timeout"
        return "schema_mismatch"

    def _degraded(
        self,
        reason: str,
        started: float,
        *,
        circuit_open: bool = False,
    ) -> InterruptJevResult:
        """构造降级结果（永不携带 probabilities）。"""
        elapsed_ms = self._elapsed_ms(started)
        logger.warning(
            "[InterruptJev] 判定降级：reason=%s circuit_open=%s elapsed=%.2fms",
            reason,
            circuit_open,
            elapsed_ms,
        )
        return InterruptJevResult(
            decision="CONTINUE",
            raw_decision="",
            probabilities=None,
            confidence=0.0,
            elapsed_ms=elapsed_ms,
            degraded=True,
            degraded_reason=reason,
            circuit_open=circuit_open,
        )

    def _record_failure(self, reason: str, started: float) -> InterruptJevResult:
        """记录一次调用失败并维护熔断状态，返回降级结果。"""
        now = self._clock()
        self._consecutive_failures += 1
        threshold = max(1, int(self._config.fail_threshold))
        if self._circuit_open:
            # 半开探测失败：重新打开冷却窗口（以当前时刻重新计时）
            self._opened_at = now
        elif self._consecutive_failures >= threshold:
            # 连续失败达到阈值：打开断路器
            self._circuit_open = True
            self._opened_at = now
            logger.warning(
                "[InterruptJev] 连续失败 %d 次，断路器打开，冷却 %.0fms",
                self._consecutive_failures,
                self._config.cooldown_ms,
            )
        elapsed_ms = max(0.0, (now - started) * 1000.0)
        logger.warning(
            "[InterruptJev] 判定失败：reason=%s consecutive=%d elapsed=%.2fms",
            reason,
            self._consecutive_failures,
            elapsed_ms,
        )
        return InterruptJevResult(
            decision="CONTINUE",
            raw_decision="",
            probabilities=None,
            confidence=0.0,
            elapsed_ms=elapsed_ms,
            degraded=True,
            degraded_reason=reason,
            circuit_open=self._circuit_open,
        )

    # ---- 解析（对齐 JevClient._parse 语义）
    def _parse(self, raw: Any) -> dict[str, float]:
        """把 callable 返回值解析成规范顺序的 ``{标签: 概率}``。"""
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise _JevFormatError("invalid_json", f"判定输出不是合法 JSON：{exc}") from exc
        if isinstance(raw, Mapping):
            if "probabilities" in raw:
                raw = raw["probabilities"]
                if not isinstance(raw, Mapping):
                    raise _JevFormatError("schema_mismatch", "probabilities 必须是对象")
            return self._parse_probability_mapping(raw)
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
            return self._parse_logits(raw)
        raise _JevFormatError("schema_mismatch", f"无法解析的判定输出类型：{type(raw).__name__}")

    def _parse_probability_mapping(self, probabilities: Mapping[str, Any]) -> dict[str, float]:
        """解析映射概率：键集合严格等于四态，值有限且在 [0,1]，fsum 归一化在容差内。"""
        keys = set(probabilities.keys())
        if keys != set(CANONICAL_LABELS):
            raise _JevFormatError(
                "schema_mismatch",
                f"概率键集合非法：{sorted(map(str, keys))}",
            )
        parsed: dict[str, float] = {}
        values: list[float] = []
        for label in CANONICAL_LABELS:
            value = probabilities[label]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise _JevFormatError("schema_mismatch", f"概率必须是数字：{label}={value!r}")
            number = float(value)
            if not math.isfinite(number):
                raise _JevFormatError("out_of_range", f"概率必须是有限值：{label}={value!r}")
            if not 0.0 <= number <= 1.0:
                raise _JevFormatError("out_of_range", f"概率越界：{label}={number}")
            parsed[label] = number
            values.append(number)
        total = math.fsum(values)
        tolerance = self._config.probability_sum_tolerance
        if abs(total - 1.0) > tolerance:
            raise _JevFormatError(
                "out_of_range",
                f"概率和 {total!r} 与 1 的偏差超过容差 {tolerance!r}",
            )
        return parsed

    def _parse_logits(self, raw: Sequence[Any]) -> dict[str, float]:
        """解析 logits 序列：长度必须为 4，值有限，按温度做数值稳定 softmax。"""
        if len(raw) != len(CANONICAL_LABELS):
            raise _JevFormatError(
                "schema_mismatch",
                f"logits 长度 {len(raw)} != {len(CANONICAL_LABELS)}",
            )
        scores: list[float] = []
        for item in raw:
            if isinstance(item, bool) or not isinstance(item, (int, float)):
                raise _JevFormatError("schema_mismatch", f"logits 必须是数字：{item!r}")
            number = float(item)
            if not math.isfinite(number):
                raise _JevFormatError("out_of_range", f"logits 必须是有限值：{item!r}")
            scores.append(number)
        temperature = self._config.temperature
        if (
            isinstance(temperature, bool)
            or not isinstance(temperature, (int, float))
            or not math.isfinite(temperature)
            or temperature <= 0
        ):
            temperature = 1.0
        scaled = [score / float(temperature) for score in scores]
        peak = max(scaled)
        exps = [math.exp(value - peak) for value in scaled]
        total = math.fsum(exps)
        if total <= 0.0 or not math.isfinite(total):
            raise _JevFormatError("out_of_range", "softmax 分母非正或非有限")
        probabilities = [value / total for value in exps]
        return dict(zip(CANONICAL_LABELS, probabilities))

    @staticmethod
    def _argmax(probabilities: Mapping[str, float]) -> str:
        """argmax：并列最大时取规范顺序下标最小者。"""
        best_label = CANONICAL_LABELS[0]
        best_value = probabilities[best_label]
        for label in CANONICAL_LABELS[1:]:
            value = probabilities[label]
            if value > best_value:
                best_value = value
                best_label = label
        return best_label

    def _apply_thresholds(self, raw_decision: str, probabilities: Mapping[str, float]) -> str:
        """阈值门控：不达标时保守回落 CONTINUE（仅改生效 decision，不抹掉原始概率）。"""
        cfg = self._config
        if raw_decision == "CONTINUE":
            return "CONTINUE"
        if probabilities[raw_decision] < cfg.min_confidence:
            return "CONTINUE"
        if (
            raw_decision == "INTERRUPT"
            and (probabilities["INTERRUPT"] - probabilities["CONTINUE"]) < cfg.interrupt_margin
        ):
            return "CONTINUE"
        if raw_decision == "REPLY" and probabilities["REPLY"] < cfg.reply_min_confidence:
            return "CONTINUE"
        return raw_decision


# ---------------------------------------------------------------- 提示词
def build_judge_messages(asr_text: str, is_final: bool) -> list[dict]:
    """构造给 Qwen3 小模型四态打断判定的简短 messages（system + user）。

    提示词明确四态定义，并要求模型只回答一个字母 A/B/C/D（默认与
    ``DEFAULT_JEV_LABEL_TOKENS`` 约定一致：A=CONTINUE / B=INTERRUPT /
    C=REPLY / D=SILENT）；本函数不硬编码 label_tokens 映射。
    """
    system = (
        "你是实时语音对话中的打断判定器。根据用户当前语音内容与说话状态，从以下四态中选唯一一个：\n"
        "- CONTINUE：用户还在说话，或信息不足拿不准，继续等待、不要打断；\n"
        "- INTERRUPT：用户在说话过程中已明确提问或提出请求，可以立即插话；\n"
        "- REPLY：用户已经说完，且内容是对助手的提问或请求，需要完整回复；\n"
        "- SILENT：用户已经说完，但内容无需助手回复。\n"
        "只回答一个字母：A 代表 CONTINUE，B 代表 INTERRUPT，C 代表 REPLY，D 代表 SILENT。\n"
        "不要输出解释、标点或任何其他字符。"
    )
    status = "已说完" if is_final else "仍在说话"
    user = f"用户语音内容：{asr_text}\n说话状态：{status}\n请判定并只输出一个字母（A/B/C/D）："
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


__all__ = [
    "CANONICAL_LABELS",
    "DEGRADED_REASONS",
    "InterruptJevClient",
    "InterruptJevConfig",
    "InterruptJevResult",
    "build_judge_messages",
]
