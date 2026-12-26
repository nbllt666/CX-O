"""
server/services/interrupt_jev_server.py
=======================================
类 JEV 专用本地判定服务（独立于主 vLLM 的轻量 HTTP 服务）。

背景：类 JEV 开源替代选定 Qwen3-0.6B（Apache-2.0）。模型默认位于
``C:\\CX-O\\models\\Qwen3-0.6B``（可用环境变量 ``CXO_JEV_MODEL_PATH`` 覆盖），
HTTP 默认监听 ``127.0.0.1:8010``。

工作方式：请求携带 ``messages`` 与候选标签 token 映射（如 {"是": "是", "否": "否"}），
服务对 chat prompt 做单次前向，读取最后位置 logits 中标签 token 的分布，
返回各标签概率（四标签或任意 N 标签）。

设计约束：
  - torch / transformers 仅在真正加载模型与执行前向时惰性 import，
    保证 ``import server.services.interrupt_jev_server`` 不加载模型、不报错；
  - 纯函数（resolve_label_ids / compute_label_probabilities / parse_judge_request）
    与 JevEngine 均可离线单测，不依赖真实模型、网络与下载。
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import math
import os
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

# 默认模型目录：本文件位于 CX-O-SERVER/server/services/，parents[3] 即仓库根 C:\CX-O
DEFAULT_MODEL_PATH = str(Path(__file__).resolve().parents[3] / "models" / "Qwen3-0.6B")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8010
DEFAULT_MODEL_NAME = "Qwen3-0.6B"

# CUDA Graph 固定长度桶（token 数）：请求长度落入最小可容纳桶后左 padding 到桶长
GRAPH_BUCKETS: tuple[int, ...] = (128, 256, 512)
# 显式置 "0"/"false" 时禁用 CUDA Graph 路径（强制 eager）
CUDA_GRAPH_ENV = "CXO_JEV_USE_CUDA_GRAPH"


def cuda_graph_env_enabled() -> bool:
    """环境变量是否允许启用 CUDA Graph：未设置/非 0/false 时启用。"""
    raw = os.environ.get(CUDA_GRAPH_ENV, "")
    return str(raw).strip().lower() not in ("0", "false")


def select_graph_bucket(seq_len: int) -> Optional[int]:
    """返回能容纳 ``seq_len`` 的最小 CUDA Graph 桶长度；无法容纳/非法返回 None。

    Args:
        seq_len: 实际 token 序列长度。

    Returns:
        最小满足 ``bucket >= seq_len`` 的桶长度；``<= 0``、非数值或超过最大桶返回 None。
    """
    if isinstance(seq_len, bool):
        return None
    try:
        length = int(seq_len)
    except (TypeError, ValueError):
        return None
    if length <= 0:
        return None
    for bucket in GRAPH_BUCKETS:
        if length <= bucket:
            return bucket
    return None


def build_left_padded_inputs(
    ids: Sequence[int], bucket_len: int, pad_id: int
) -> tuple[list[int], list[int], list[int]]:
    """构造左 padding 的 input_ids / attention_mask / position_ids（纯 CPU list）。

    左 padding 语义：pad token 在序列左侧，真实 token 位于末尾，
    ``attention_mask`` 前导 0、后部 1，``position_ids`` 与
    ``(attention_mask.cumsum(-1) - 1).clamp(min=0)`` 等价（真实 token 从 0 递增）。

    Args:
        ids: 真实 token id 序列（非空）。
        bucket_len: 目标桶长度（>= len(ids)）。
        pad_id: padding token id。

    Returns:
        ``(input_ids, attention_mask, position_ids)``，三者长度均为 ``bucket_len``。

    Raises:
        ValueError: ids 为空、bucket_len 非正整数或小于 ids 长度。
    """
    token_ids = [int(item) for item in ids]
    if not token_ids:
        raise ValueError("ids 不能为空")
    if isinstance(bucket_len, bool) or not isinstance(bucket_len, int) or bucket_len <= 0:
        raise ValueError(f"bucket_len 必须为正整数: {bucket_len!r}")
    if len(token_ids) > bucket_len:
        raise ValueError(f"序列长度 {len(token_ids)} 超过桶长度 {bucket_len}")

    pad = int(pad_id)
    pad_count = bucket_len - len(token_ids)
    input_ids = [pad] * pad_count + token_ids
    attention_mask = [0] * pad_count + [1] * len(token_ids)
    position_ids: list[int] = []
    position = 0
    for mask_value in attention_mask:
        if mask_value:
            position_ids.append(position)
            position += 1
        else:
            position_ids.append(0)
    return input_ids, attention_mask, position_ids


def resolve_pad_token_id(tokenizer: Any) -> Optional[int]:
    """解析 padding token id：优先 pad_token_id，缺失回退 eos_token_id。"""
    for attr in ("pad_token_id", "eos_token_id"):
        value = getattr(tokenizer, attr, None)
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            if not value:
                continue
            value = value[0]
        if isinstance(value, bool):
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


# --------------------------------------------------------------------------- #
# 环境/路径解析
# --------------------------------------------------------------------------- #
def resolve_model_path(explicit: Optional[str] = None) -> str:
    """解析模型目录：显式参数 > 环境变量 CXO_JEV_MODEL_PATH > 默认路径。"""
    if explicit:
        return explicit
    env_value = os.environ.get("CXO_JEV_MODEL_PATH", "").strip()
    return env_value or DEFAULT_MODEL_PATH


def resolve_device(explicit: Optional[str] = None) -> str:
    """解析推理设备：显式参数 > 环境变量 CXO_JEV_DEVICE > cuda 可用则 cuda 否则 cpu。"""
    if explicit:
        return explicit
    env_value = os.environ.get("CXO_JEV_DEVICE", "").strip()
    if env_value:
        return env_value
    try:
        import torch

        return "cuda" if torch.cuda.is_available() else "cpu"
    except Exception:
        # 未安装 torch 或探测失败时降级 CPU（真正加载模型时会再暴露缺失依赖）
        return "cpu"


# --------------------------------------------------------------------------- #
# 纯函数：标签 token id 解析
# --------------------------------------------------------------------------- #
def _to_id_list(encoded: Any) -> list[int]:
    """把 tokenizer 编码结果归一化为 int 列表（兼容 list / tuple / tensor / BatchEncoding）。"""
    if encoded is None:
        return []
    # 兼容返回 BatchEncoding / 含 input_ids 字段的对象或 dict
    if hasattr(encoded, "input_ids"):
        encoded = encoded.input_ids
    elif isinstance(encoded, Mapping) and "input_ids" in encoded:
        encoded = encoded["input_ids"]
    if hasattr(encoded, "tolist"):
        encoded = encoded.tolist()
    if isinstance(encoded, (str, bytes)):
        raise ValueError("tokenizer 编码结果类型非法（不应为字符串）")
    try:
        items = list(encoded)
    except TypeError as exc:
        raise ValueError(f"无法解析 tokenizer 编码结果: {encoded!r}") from exc

    # 兼容批处理形态 [[id, ...]]：单条样本时展开一层
    if len(items) == 1 and isinstance(items[0], (list, tuple)):
        items = list(items[0])

    normalized: list[int] = []
    for item in items:
        # 兼容 torch/numpy 标量
        if hasattr(item, "item") and callable(item.item):
            try:
                item = item.item()
            except Exception:
                pass
        elif hasattr(item, "tolist"):
            item = item.tolist()
        if isinstance(item, (list, tuple)):
            # 嵌套列表：展开后交由外层「恰好 1 个 token」校验
            for sub in item:
                normalized.append(int(sub))
            continue
        if isinstance(item, bool) or not isinstance(item, int):
            try:
                item = int(item)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"tokenizer 编码结果包含非整型 id: {item!r}") from exc
        normalized.append(item)
    return normalized


def resolve_label_ids(tokenizer: Any, label_tokens: Mapping[str, str]) -> dict[str, int]:
    """把标签 token 文本解析为唯一 token id。

    每个标签文本经 ``tokenizer.encode(text, add_special_tokens=False)`` 编码后
    必须恰好得到 1 个 token id，否则抛 ValueError（保证后续读取的 logits 位置唯一确定）。

    Args:
        tokenizer: 具备 ``encode`` 方法（或可调用）的 tokenizer。
        label_tokens: ``{标签名: token文本}``，不能为空。

    Returns:
        ``{标签名: token_id}``（保持输入顺序）。

    Raises:
        ValueError: 映射为空、标签名/文本非法、或编码结果不是恰好 1 个 token。
    """
    if not isinstance(label_tokens, Mapping) or not label_tokens:
        raise ValueError("label_tokens 必须为非空映射")
    if tokenizer is None:
        raise ValueError("tokenizer 不可用")

    encode_fn = getattr(tokenizer, "encode", None)
    result: dict[str, int] = {}
    for label, token_text in label_tokens.items():
        if not isinstance(label, str) or not label.strip():
            raise ValueError(f"标签名必须为非空字符串: {label!r}")
        if not isinstance(token_text, str) or token_text == "":
            raise ValueError(f"标签 {label!r} 的 token 文本必须为非空字符串")
        if callable(encode_fn):
            encoded = encode_fn(token_text, add_special_tokens=False)
        else:
            # 兜底：部分 tokenizer 直接调用返回 BatchEncoding
            encoded = tokenizer(token_text, add_special_tokens=False)
        ids = _to_id_list(encoded)
        if len(ids) != 1:
            raise ValueError(
                f"标签 {label!r} 的 token {token_text!r} 编码得到 {len(ids)} 个 id，必须恰好 1 个"
            )
        result[label] = int(ids[0])
    return result


# --------------------------------------------------------------------------- #
# 纯函数：标签 logits → 概率
# --------------------------------------------------------------------------- #
def compute_label_probabilities(
    logits_row: Sequence[float],
    label_ids: Sequence[int],
    temperature: float = 1.0,
) -> list[float]:
    """从单行 logits 中取出 label_ids 对应位置并做温度 softmax。

    非有限输入策略（确定性，避免 NaN/Inf 在服务内扩散）：
      - ``temperature`` 为 <=0 / 非有限值 / 非数值时一律按 1.0 处理；
      - NaN logit 视为 -inf（该标签概率为 0）；
      - 存在 +inf logit 时，全部概率在 +inf 标签之间均分，其余为 0；
      - 全部标签 logits 均为 -inf 时无法归一化，抛 ValueError。

    Args:
        logits_row: 最后位置 logits 行（一维）。
        label_ids: 标签 token id 序列（与输出顺序一致）。
        temperature: 温度系数，越小分布越尖锐。

    Returns:
        与 ``label_ids`` 同序的概率列表，和为 1（float 精度内）。

    Raises:
        ValueError: label_ids 为空、含非整型/越界 id，或 logits 全为 -inf。
    """
    if isinstance(label_ids, (str, bytes)) or not isinstance(label_ids, Sequence):
        raise ValueError("label_ids 必须为整数序列")
    ids = list(label_ids)
    if not ids:
        raise ValueError("label_ids 不能为空")

    row_len = len(logits_row)
    raw: list[float] = []
    for idx in ids:
        if isinstance(idx, bool) or not isinstance(idx, int):
            raise ValueError(f"标签 id 必须为整数: {idx!r}")
        if idx < 0 or idx >= row_len:
            raise ValueError(f"标签 id 越界: {idx}（logits 长度 {row_len}）")
        raw.append(float(logits_row[idx]))

    # 温度归一化：非法/<=0/非有限一律按 1.0 处理，避免除零与 NaN 扩散
    if isinstance(temperature, bool) or not isinstance(temperature, (int, float)):
        temp = 1.0
    else:
        temp = float(temperature)
        if not math.isfinite(temp) or temp <= 0.0:
            temp = 1.0

    values = [(-math.inf if math.isnan(v) else v) for v in raw]

    # +inf 场景：概率在 +inf 标签间均分
    pos_inf_count = sum(1 for v in values if v == math.inf)
    if pos_inf_count:
        share = 1.0 / pos_inf_count
        return [share if v == math.inf else 0.0 for v in values]

    scaled = [v / temp for v in values]
    max_val = max(scaled)
    if max_val == -math.inf:
        raise ValueError("所有标签 logits 均为 -inf，无法计算概率")

    exps = [0.0 if v == -math.inf else math.exp(v - max_val) for v in scaled]
    total = sum(exps)
    if total <= 0.0 or not math.isfinite(total):
        raise ValueError("标签 logits 概率归一化失败")
    return [float(e / total) for e in exps]


# --------------------------------------------------------------------------- #
# 纯函数：请求体校验
# --------------------------------------------------------------------------- #
def _validate_messages(messages: Any) -> list[dict]:
    """校验 messages：非空 list，元素为含 role/content 的对象。"""
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages 必须为非空列表")
    normalized: list[dict] = []
    for idx, item in enumerate(messages):
        if not isinstance(item, dict):
            raise ValueError(f"messages[{idx}] 必须为对象")
        role = item.get("role")
        if not isinstance(role, str) or not role.strip():
            raise ValueError(f"messages[{idx}].role 必须为非空字符串")
        if "content" not in item:
            raise ValueError(f"messages[{idx}] 缺少 content 字段")
        content = item.get("content")
        if not isinstance(content, (str, list)):
            raise ValueError(f"messages[{idx}].content 必须为字符串或列表")
        normalized.append(dict(item))
    return normalized


def parse_judge_request(payload: dict) -> tuple[list[dict], dict[str, str], str, float]:
    """校验并解析 ``POST /v1/judge`` 请求体。

    Args:
        payload: 请求 JSON 对象。

    Returns:
        ``(messages, label_tokens, model, temperature)``。

    Raises:
        ValueError: 任一字段缺失或类型/取值非法。
    """
    if not isinstance(payload, dict):
        raise ValueError("请求体必须为 JSON 对象")

    messages = _validate_messages(payload.get("messages"))

    raw_labels = payload.get("label_tokens")
    if not isinstance(raw_labels, dict) or not raw_labels:
        raise ValueError("label_tokens 必须为非空对象")
    label_tokens: dict[str, str] = {}
    for label, token_text in raw_labels.items():
        if not isinstance(label, str) or not label.strip():
            raise ValueError(f"label_tokens 的标签名必须为非空字符串: {label!r}")
        if not isinstance(token_text, str) or token_text == "":
            raise ValueError(f"label_tokens[{label!r}] 的 token 文本必须为非空字符串")
        label_tokens[label] = token_text

    model = payload.get("model", "")
    if model is None:
        model = ""
    if not isinstance(model, str):
        raise ValueError("model 必须为字符串")

    raw_temperature = payload.get("temperature", 1.0)
    if raw_temperature is None:
        raw_temperature = 1.0
    if isinstance(raw_temperature, bool) or not isinstance(raw_temperature, (int, float)):
        raise ValueError("temperature 必须为数值")
    temperature = float(raw_temperature)
    if not math.isfinite(temperature) or temperature < 0.0 or temperature > 2.0:
        raise ValueError("temperature 超出允许范围（0~2）")

    return messages, label_tokens, model, temperature


# --------------------------------------------------------------------------- #
# 推理引擎
# --------------------------------------------------------------------------- #
class JevEngine:
    """类 JEV 判定引擎：惰性加载模型，单次前向读取标签 token 概率。

    测试可通过直接替换 ``engine._tokenizer`` / ``engine._model`` 注入替身，
    注入时 ``ensure_loaded`` 不会触发真实模型加载。
    """

    def __init__(
        self,
        model_path: Optional[str] = None,
        device: Optional[str] = None,
        model_name: str = DEFAULT_MODEL_NAME,
    ) -> None:
        self.model_path = resolve_model_path(model_path)
        self.model_name = model_name or DEFAULT_MODEL_NAME
        self._device_explicit = device
        # 显式指定设备时直接落定，避免构造期探测设备（懒加载 torch）
        self._device: Optional[str] = device or None
        self._tokenizer: Any = None
        self._model: Any = None
        self._loaded = False
        self._load_lock = threading.Lock()
        # CUDA Graph 固定桶：{bucket_len: 静态输入/输出/图对象}，空表示 eager 路径
        self._cuda_graphs: dict[int, dict[str, Any]] = {}
        self._graph_initialized = False
        self._graph_lock = threading.Lock()

    @property
    def is_loaded(self) -> bool:
        """模型是否已就绪（不触发加载）。"""
        return self._loaded

    @property
    def device(self) -> str:
        """当前/计划使用的推理设备（未加载时按显式参数 > 环境变量 > 自动探测）。"""
        if self._device:
            return self._device
        return resolve_device(self._device_explicit)

    @property
    def is_cuda_graph_enabled(self) -> bool:
        """当前是否启用 CUDA Graph 路径（不触发加载）。"""
        return bool(self._cuda_graphs) and cuda_graph_env_enabled()

    def ensure_loaded(self) -> None:
        """惰性加载模型；已注入替身或已加载时直接返回。"""
        if self._loaded:
            return
        with self._load_lock:
            if self._loaded:
                return
            # 测试替身路径：tokenizer 与 model 均已注入时不加载真实模型
            if self._tokenizer is None or self._model is None:
                self._load_models()
            if not self._device:
                self._device = resolve_device(self._device_explicit)
            if not self._graph_initialized:
                self._graph_initialized = True
                try:
                    self._init_cuda_graphs()
                except Exception as exc:  # 图初始化任何异常都不影响服务可用
                    logger.warning("CUDA Graph 初始化异常，回退 eager: %s", exc)
                    self._cuda_graphs = {}
            self._loaded = True

    def _init_cuda_graphs(self) -> None:
        """加载模型后预先捕获全部固定长度桶；失败仅记录 warning 并回退 eager。"""
        self._cuda_graphs = {}
        if not cuda_graph_env_enabled():
            logger.info("%s 已禁用 CUDA Graph，使用 eager 路径", CUDA_GRAPH_ENV)
            return
        if not str(self.device).startswith("cuda"):
            logger.info("设备 %s 非 cuda，跳过 CUDA Graph（eager 路径）", self.device)
            return
        if not self._is_torch_module(self._model):
            # 测试替身/非 torch 模型：绝不触发 torch import
            return
        pad_id = resolve_pad_token_id(self._tokenizer)
        if pad_id is None:
            logger.warning("tokenizer 缺少 pad_token_id/eos_token_id，CUDA Graph 不可用，回退 eager")
            return
        try:
            import torch

            if not torch.cuda.is_available():
                logger.warning("torch.cuda 不可用，CUDA Graph 不可用，回退 eager")
                return
        except Exception as exc:
            logger.warning("torch 导入失败，CUDA Graph 不可用（%s），回退 eager", exc)
            return

        for bucket in GRAPH_BUCKETS:
            try:
                entry = self._capture_graph_bucket(bucket, pad_id)
                self._cuda_graphs[bucket] = entry
            except Exception as exc:
                logger.warning(
                    "CUDA Graph 捕获失败: bucket=%d err=%s，该桶回退 eager", bucket, exc
                )
                try:
                    import torch

                    torch.cuda.empty_cache()
                except Exception:
                    pass
        if self._cuda_graphs:
            logger.info(
                "CUDA Graph 已启用: buckets=%s pad_id=%s env=%s",
                sorted(self._cuda_graphs.keys()),
                pad_id,
                os.environ.get(CUDA_GRAPH_ENV, "<unset>"),
            )
        else:
            logger.warning("CUDA Graph 未启用任何桶，全部回退 eager")

    def _capture_graph_bucket(self, bucket_len: int, pad_id: int) -> dict[str, Any]:
        """为固定桶长度捕获一次 CUDA Graph，返回静态输入/输出与图对象。"""
        import torch

        started = time.perf_counter()
        device = torch.device(self.device)
        device_index = device.index if device.index is not None else torch.cuda.current_device()
        model = self._model
        with torch.cuda.device(device_index):
            input_ids = torch.full((1, bucket_len), int(pad_id), dtype=torch.long, device=device)
            attention_mask = torch.zeros((1, bucket_len), dtype=torch.long, device=device)
            attention_mask[0, -1] = 1
            position_ids = (attention_mask.cumsum(-1) - 1).clamp(min=0)

            with torch.inference_mode():
                warmup_stream = torch.cuda.Stream()
                warmup_stream.wait_stream(torch.cuda.current_stream())
                with torch.cuda.stream(warmup_stream):
                    for _ in range(2):
                        _ = model(
                            input_ids=input_ids,
                            attention_mask=attention_mask,
                            position_ids=position_ids,
                            use_cache=False,
                        )
                torch.cuda.current_stream().wait_stream(warmup_stream)
                torch.cuda.synchronize()

                graph = torch.cuda.CUDAGraph()
                with torch.cuda.graph(graph):
                    static_logits = model(
                        input_ids=input_ids,
                        attention_mask=attention_mask,
                        position_ids=position_ids,
                        use_cache=False,
                    ).logits
                torch.cuda.synchronize()

            entry: dict[str, Any] = {
                "graph": graph,
                "input_ids": input_ids,
                "attention_mask": attention_mask,
                "position_ids": position_ids,
                "logits": static_logits,
                "pad_id": int(pad_id),
                "bucket_len": int(bucket_len),
                "device_index": device_index,
            }
            entry["verify_max_abs_diff"] = self._verify_graph_bucket(entry)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        logger.info(
            "CUDA Graph 捕获完成: bucket=%d elapsed_ms=%.1f verify_max_abs_diff=%.3e",
            bucket_len,
            elapsed_ms,
            entry.get("verify_max_abs_diff", float("nan")),
        )
        return entry

    def _verify_graph_bucket(self, entry: dict[str, Any]) -> float:
        """对同一固定输入对比 graph 与 eager 最后位置 logits，返回最大绝对差。"""
        import torch

        tokenizer = self._tokenizer
        try:
            test_ids = _to_id_list(tokenizer("你好"))
        except Exception:
            test_ids = []
        bucket_len = int(entry["bucket_len"])
        pad_id = int(entry["pad_id"])
        if not test_ids:
            test_ids = [pad_id]
        if len(test_ids) > bucket_len:
            test_ids = test_ids[:bucket_len]

        padded_ids, mask, pos = build_left_padded_inputs(test_ids, bucket_len, pad_id)
        device = self.device
        with torch.cuda.device(entry["device_index"]):
            with torch.inference_mode():
                entry["input_ids"].copy_(torch.tensor(padded_ids, dtype=torch.long).view(1, -1))
                entry["attention_mask"].copy_(torch.tensor(mask, dtype=torch.long).view(1, -1))
                entry["position_ids"].copy_(torch.tensor(pos, dtype=torch.long).view(1, -1))
                entry["graph"].replay()
                graph_last = entry["logits"][0, -1].float()
                eager_last = self._model(
                    input_ids=entry["input_ids"],
                    attention_mask=entry["attention_mask"],
                    position_ids=entry["position_ids"],
                    use_cache=False,
                ).logits[0, -1].float()
                max_abs = float((graph_last - eager_last).abs().max().item())
        if max_abs > 1e-3:
            logger.warning(
                "CUDA Graph 与 eager 数值差异偏大: bucket=%d max_abs_diff=%.3e",
                bucket_len,
                max_abs,
            )
        else:
            logger.info(
                "CUDA Graph 数值校验通过: bucket=%d max_abs_diff=%.3e", bucket_len, max_abs
            )
        return max_abs

    def _load_models(self) -> None:
        """真实模型加载路径（torch / transformers 延迟 import）。"""
        from transformers import AutoModelForCausalLM, AutoTokenizer

        device = self.device
        logger.info("加载 JEV 判定模型: path=%s device=%s", self.model_path, device)
        tokenizer = AutoTokenizer.from_pretrained(self.model_path)
        model = AutoModelForCausalLM.from_pretrained(self.model_path, torch_dtype="auto")
        model = model.to(device)
        model.eval()
        self._tokenizer = tokenizer
        self._model = model

    @staticmethod
    def _build_prompt(tokenizer: Any, messages: list[dict]) -> str:
        """用 chat template 构造 prompt；模板不接受 enable_thinking 时去掉该参数重试。"""
        try:
            prompt = tokenizer.apply_chat_template(
                messages,
                tokenize=False,
                add_generation_prompt=True,
                enable_thinking=False,
            )
        except TypeError:
            logger.warning("chat template 不接受 enable_thinking 参数，已去除该参数重试")
            prompt = tokenizer.apply_chat_template(
                messages,
                tokenize=False,
                add_generation_prompt=True,
            )
        if isinstance(prompt, list):
            prompt = prompt[0] if prompt else ""
        if not isinstance(prompt, str):
            prompt = str(prompt)
        return prompt

    @staticmethod
    def _move_value_to_device(value: Any, device: str) -> Any:
        """把单个张量搬到目标设备；无 .to 方法（测试替身）则原样返回。"""
        to_method = getattr(value, "to", None)
        if callable(to_method):
            try:
                return to_method(device)
            except Exception:
                return value
        return value

    def _move_inputs_to_device(self, inputs: Any) -> Any:
        """把 tokenizer 输出映射整体搬到推理设备。"""
        device = self.device
        if hasattr(inputs, "items"):
            return {
                key: self._move_value_to_device(value, device)
                for key, value in inputs.items()
            }
        return inputs

    @staticmethod
    def _is_torch_module(model: Any) -> bool:
        """判断 model 是否为 torch 系模块（沿 MRO 检查，不触发 torch import）。"""
        try:
            return any(
                str(getattr(cls, "__module__", "")).startswith("torch")
                for cls in type(model).__mro__
            )
        except Exception:
            return False

    def _run_model(self, model: Any, model_kwargs: dict) -> Any:
        """执行单次前向；真实 torch 模块用 inference_mode，替身用空上下文。"""
        if self._is_torch_module(model):
            import torch

            with torch.inference_mode():
                return model(**model_kwargs)
        with contextlib.nullcontext():
            return model(**model_kwargs)

    @staticmethod
    def _extract_last_logits(outputs: Any) -> list[float]:
        """从模型输出中取最后位置的 logits 行（兼容 tensor / 嵌套 list / 对象）。"""
        logits = getattr(outputs, "logits", None)
        if logits is None and isinstance(outputs, (list, tuple)) and outputs:
            logits = outputs[0]
        if logits is None:
            raise ValueError("模型输出缺少 logits 字段")

        ndim = getattr(logits, "ndim", None)
        if ndim is None:
            # 普通嵌套 list（测试替身）：按维度剥层取最后一行
            data = logits
            if data and isinstance(data[0], (list, tuple)):
                if data[0] and isinstance(data[0][0], (list, tuple)):
                    row = data[0][-1]  # (batch, seq, vocab)
                else:
                    row = data[-1]  # (seq, vocab)
            else:
                row = data  # (vocab,)
            return [float(v) for v in row]

        if ndim == 3:
            row = logits[0, -1]
        elif ndim == 2:
            row = logits[-1]
        elif ndim == 1:
            row = logits
        else:
            raise ValueError(f"不支持的 logits 维度: {ndim}")
        if hasattr(row, "tolist"):
            row = row.tolist()
        return [float(v) for v in row]

    def _should_use_cuda_graph(self, model: Any) -> bool:
        """判定当前请求能否走 CUDA Graph 路径（纯判定，不触发 torch 加载）。"""
        if not self._cuda_graphs:
            return False
        if not cuda_graph_env_enabled():
            return False
        if not str(self.device).startswith("cuda"):
            return False
        return self._is_torch_module(model)

    def _judge_with_graph(
        self,
        tokenizer: Any,
        prompt: str,
        label_ids: list[int],
        temperature: float,
    ) -> Optional[list[float]]:
        """优先用 CUDA Graph 固定桶完成前向；不可用或失败返回 None 由调用方回退 eager。"""
        try:
            encoded = tokenizer(prompt, return_tensors="pt")
            ids = _to_id_list(encoded)
            if not ids:
                return None
            bucket = select_graph_bucket(len(ids))
            if bucket is None:
                return None
            entry = self._cuda_graphs.get(bucket)
            if entry is None or entry.get("graph") is None:
                return None

            padded_ids, mask, pos = build_left_padded_inputs(ids, bucket, entry["pad_id"])
            import torch

            label_tensor = torch.tensor(label_ids, dtype=torch.long)
            with self._graph_lock:
                with torch.cuda.device(entry["device_index"]):
                    with torch.inference_mode():
                        entry["input_ids"].copy_(
                            torch.tensor(padded_ids, dtype=torch.long).view(1, -1)
                        )
                        entry["attention_mask"].copy_(
                            torch.tensor(mask, dtype=torch.long).view(1, -1)
                        )
                        entry["position_ids"].copy_(
                            torch.tensor(pos, dtype=torch.long).view(1, -1)
                        )
                        entry["graph"].replay()
                        row = entry["logits"][0, -1]
                        # 只把 4 个标签位置的 logits 搬回 CPU，再用局部下标 [0..k-1] 做 softmax
                        selected_logits = (
                            row.index_select(0, label_tensor.to(row.device))
                            .float()
                            .cpu()
                            .tolist()
                        )
            return compute_label_probabilities(
                selected_logits, list(range(len(label_ids))), temperature
            )
        except Exception as exc:
            logger.warning("CUDA Graph 前向失败，回退 eager: %s", exc)
            return None

    def judge(
        self,
        messages: list[dict],
        label_tokens: Mapping[str, str],
        temperature: float = 1.0,
    ) -> dict:
        """对 messages 做单次前向，返回标签概率分布与耗时（毫秒）。

        Args:
            messages: 对话消息列表（role/content）。
            label_tokens: 标签名到 token 文本的映射（每个 token 必须恰好 1 个 id）。
            temperature: 概率温度系数（<=0 按 1.0 处理）。

        Returns:
            ``{"probabilities": {label: float, ...}, "elapsed_ms": float}``。

        Raises:
            ValueError: messages / label_tokens 非法或 token 编码非单 token。
        """
        normalized_messages = _validate_messages(messages)
        self.ensure_loaded()
        start = time.perf_counter()

        tokenizer = self._tokenizer
        model = self._model
        label_id_map = resolve_label_ids(tokenizer, label_tokens)
        labels = list(label_id_map.keys())
        label_ids = [label_id_map[label] for label in labels]

        prompt = self._build_prompt(tokenizer, normalized_messages)

        if self._should_use_cuda_graph(model):
            try:
                graph_probabilities = self._judge_with_graph(
                    tokenizer, prompt, label_ids, temperature
                )
            except Exception as exc:  # 图路径任何异常一律回退 eager
                logger.warning("CUDA Graph 判定异常，回退 eager: %s", exc)
                graph_probabilities = None
            if graph_probabilities is not None:
                elapsed_ms = (time.perf_counter() - start) * 1000.0
                return {
                    "probabilities": {
                        label: float(prob)
                        for label, prob in zip(labels, graph_probabilities)
                    },
                    "elapsed_ms": float(elapsed_ms),
                }

        inputs = tokenizer(prompt, return_tensors="pt")
        inputs = self._move_inputs_to_device(inputs)
        model_kwargs = inputs if isinstance(inputs, dict) else dict(inputs)
        outputs = self._run_model(model, model_kwargs)
        logits_row = self._extract_last_logits(outputs)
        probabilities = compute_label_probabilities(logits_row, label_ids, temperature)

        elapsed_ms = (time.perf_counter() - start) * 1000.0
        return {
            "probabilities": {
                label: float(prob) for label, prob in zip(labels, probabilities)
            },
            "elapsed_ms": float(elapsed_ms),
        }


# 模块级单例引擎（首次 /v1/judge 时懒加载模型；/health 不触发加载）
engine = JevEngine()
app = FastAPI(title="CX-O JEV Judge")


@app.get("/health")
async def health() -> dict:
    """健康检查：仅报告状态与设备，不触发模型加载。"""
    return {
        "status": "ok",
        "model": DEFAULT_MODEL_NAME,
        "loaded": engine.is_loaded,
        "device": engine.device,
        "cuda_graph": engine.is_cuda_graph_enabled,
    }


@app.post("/v1/judge", response_model=None)
async def judge_endpoint(request: Request):
    """判定端点：校验请求体（非法 400），内部异常统一 503（不暴露堆栈）。"""
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"detail": "请求体必须为合法 JSON"})

    try:
        messages, label_tokens, model_name, temperature = parse_judge_request(payload)
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    try:
        # 模型推理为阻塞调用，放入工作线程避免阻塞事件循环
        result = await asyncio.to_thread(engine.judge, messages, label_tokens, temperature)
    except Exception as exc:
        logger.error("JEV 判定失败: %s", exc)
        return JSONResponse(status_code=503, content={"detail": "JEV 判定服务不可用"})

    return {
        "model": model_name or DEFAULT_MODEL_NAME,
        "probabilities": result["probabilities"],
        "elapsed_ms": result["elapsed_ms"],
    }


def main(argv: Optional[Sequence[str]] = None) -> None:
    """命令行入口：解析参数并启动 uvicorn HTTP 服务（uvicorn 延迟 import）。"""
    parser = argparse.ArgumentParser(description="CX-O 类 JEV 本地判定服务（Qwen3-0.6B）")
    parser.add_argument("--host", default=DEFAULT_HOST, help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="监听端口（默认 8010）")
    parser.add_argument("--model-path", default="", help="模型目录（优先于 CXO_JEV_MODEL_PATH）")
    parser.add_argument("--device", default="", help="推理设备（cuda/cpu，默认自动选择）")
    args = parser.parse_args(list(argv) if argv is not None else None)

    global engine
    engine = JevEngine(model_path=args.model_path or None, device=args.device or None)

    # 服务端日志：输出 CUDA Graph 捕获/回退证据（仅在真正运行服务时配置）
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )

    import uvicorn  # 延迟 import，避免单测环境强依赖 uvicorn

    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
