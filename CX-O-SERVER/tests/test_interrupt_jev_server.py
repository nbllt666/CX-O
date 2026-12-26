"""interrupt_jev_server（类 JEV 本地判定服务）与 voice_assistant 配置节离线单元测试。

覆盖：
  - resolve_label_ids：单 token 成功 / 多 token 抛错 / 空映射抛错 / BatchEncoding 兼容
  - compute_label_probabilities：softmax 归一、温度变化、单标签、非有限输入策略
  - parse_judge_request：合法 / 缺字段 / 类型错误 / 温度越界
  - JevEngine.judge：注入假 tokenizer/model，验证概率键、耗时与 enable_thinking 回退
  - HTTP /health 与 /v1/judge（400 非法请求 / 503 内部异常不吐堆栈）
  - UnifiedConfig.voice_assistant 默认值、越界校验、extra=forbid

全程不依赖真实模型、网络与下载。
运行：python -m pytest tests/test_interrupt_jev_server.py -q
"""
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from server.config import (
    UnifiedConfig,
    VoiceAssistantSection,
    VoiceAsyncToolsConfig,
    VoiceCotConfig,
    VoiceProactiveVisionConfig,
)
from server.services import interrupt_jev_server as jev

# 四标签默认 token id 映射（与假 tokenizer 的 encode_map 对齐）
_LABEL_TOKENS = {"是": "是", "否": "否", "也许": "也许", "不知道": "不知道"}
_ENCODE_MAP = {"是": [0], "否": [1], "也许": [2], "不知道": [3]}


class _FakeTokenizer:
    """最小 tokenizer 替身：encode 返回预设 id 序列，apply_chat_template 生成固定 prompt。"""

    def __init__(self, encode_map=None, accepts_thinking=True):
        self.encode_map = dict(encode_map if encode_map is not None else _ENCODE_MAP)
        self.accepts_thinking = accepts_thinking
        self.encode_calls = []
        self.template_calls = []
        self.prompt_calls = []

    def encode(self, text, add_special_tokens=False):
        self.encode_calls.append((text, add_special_tokens))
        if text in self.encode_map:
            return list(self.encode_map[text])
        return [0]

    def apply_chat_template(
        self,
        messages,
        tokenize=False,
        add_generation_prompt=True,
        **kwargs,
    ):
        self.template_calls.append(
            {
                "messages": messages,
                "tokenize": tokenize,
                "add_generation_prompt": add_generation_prompt,
                "kwargs": dict(kwargs),
            }
        )
        if kwargs.get("enable_thinking") is not None and not self.accepts_thinking:
            raise TypeError("apply_chat_template() got an unexpected keyword argument 'enable_thinking'")
        return "<|im_start|>user\n" + messages[-1]["content"] + "<|im_end|>"

    def __call__(self, prompt, return_tensors=None):
        self.prompt_calls.append((prompt, return_tensors))
        return {"input_ids": [[1, 2, 3]], "attention_mask": [[1, 1, 1]]}


class _FakeModel:
    """最小因果语言模型替身：前向返回固定 logits 行（形状 1×1×vocab 嵌套 list）。"""

    def __init__(self, logits_row):
        self.logits_row = list(logits_row)
        self.call_count = 0
        self.last_kwargs = None

    def __call__(self, **kwargs):
        self.call_count += 1
        self.last_kwargs = kwargs
        return SimpleNamespace(logits=[[list(self.logits_row)]])


def _make_engine(logits_row=None, encode_map=None, accepts_thinking=True):
    """构造注入了假 tokenizer/model 的 JevEngine（device 显式 cpu，避免探测 torch）。"""
    engine = jev.JevEngine(device="cpu")
    engine._tokenizer = _FakeTokenizer(encode_map, accepts_thinking=accepts_thinking)
    engine._model = _FakeModel(logits_row if logits_row is not None else [4.0, 2.0, 1.0, 0.0])
    return engine


# --------------------------------------------------------------------------- #
# 常量与路径解析
# --------------------------------------------------------------------------- #
class TestConstants:
    def test_default_model_path_points_to_repo_models(self):
        expected = Path(jev.__file__).resolve().parents[3] / "models" / "Qwen3-0.6B"
        assert Path(jev.DEFAULT_MODEL_PATH) == expected

    def test_default_host_and_port(self):
        assert jev.DEFAULT_HOST == "127.0.0.1"
        assert jev.DEFAULT_PORT == 8010
        assert jev.DEFAULT_MODEL_NAME == "Qwen3-0.6B"

    def test_resolve_model_path_env_and_explicit(self, monkeypatch):
        monkeypatch.setenv("CXO_JEV_MODEL_PATH", r"D:\custom\qwen")
        assert jev.resolve_model_path() == r"D:\custom\qwen"
        assert jev.resolve_model_path(r"E:\explicit") == r"E:\explicit"
        monkeypatch.delenv("CXO_JEV_MODEL_PATH", raising=False)
        assert jev.resolve_model_path() == jev.DEFAULT_MODEL_PATH

    def test_resolve_device_explicit_and_env(self, monkeypatch):
        assert jev.resolve_device("cuda:1") == "cuda:1"
        monkeypatch.setenv("CXO_JEV_DEVICE", "cpu")
        assert jev.resolve_device() == "cpu"
        assert jev.resolve_device("cuda") == "cuda"

    def test_engine_not_loaded_at_construction(self):
        # 未触发真实模型加载（若尝试加载不存在的路径会直接报错）
        engine = jev.JevEngine(device="cpu")
        assert engine.is_loaded is False
        assert engine.device == "cpu"


# --------------------------------------------------------------------------- #
# resolve_label_ids
# --------------------------------------------------------------------------- #
class TestResolveLabelIds:
    def test_single_token_success_preserves_order(self):
        tokenizer = _FakeTokenizer()
        result = jev.resolve_label_ids(tokenizer, _LABEL_TOKENS)
        assert result == {"是": 0, "否": 1, "也许": 2, "不知道": 3}
        assert list(result.keys()) == ["是", "否", "也许", "不知道"]

    def test_multi_token_raises(self):
        tokenizer = _FakeTokenizer({"多": [5, 6]})
        with pytest.raises(ValueError):
            jev.resolve_label_ids(tokenizer, {"多": "多"})

    def test_empty_encoded_raises(self):
        tokenizer = _FakeTokenizer({"空": []})
        with pytest.raises(ValueError):
            jev.resolve_label_ids(tokenizer, {"空": "空"})

    def test_empty_mapping_raises(self):
        with pytest.raises(ValueError):
            jev.resolve_label_ids(_FakeTokenizer(), {})

    def test_invalid_label_or_token_text_raises(self):
        tokenizer = _FakeTokenizer()
        with pytest.raises(ValueError):
            jev.resolve_label_ids(tokenizer, {" ": "是"})
        with pytest.raises(ValueError):
            jev.resolve_label_ids(tokenizer, {"是": ""})
        with pytest.raises(ValueError):
            jev.resolve_label_ids(tokenizer, {"是": 123})

    def test_batch_encoding_like_object_supported(self):
        tokenizer = SimpleNamespace(
            encode=lambda text, add_special_tokens=False: SimpleNamespace(input_ids=[7])
        )
        assert jev.resolve_label_ids(tokenizer, {"是": "是"}) == {"是": 7}


# --------------------------------------------------------------------------- #
# compute_label_probabilities
# --------------------------------------------------------------------------- #
class TestComputeLabelProbabilities:
    def test_softmax_sums_to_one(self):
        probs = jev.compute_label_probabilities([0.5, 1.5, 2.5, -1.0], [0, 1, 2, 3])
        assert len(probs) == 4
        assert all(p > 0.0 for p in probs)
        assert sum(probs) == pytest.approx(1.0)

    def test_matches_manual_softmax(self):
        logits = [1.0, 2.0, 3.0]
        probs = jev.compute_label_probabilities(logits, [0, 1, 2], temperature=1.0)
        import math

        exps = [math.exp(v) for v in logits]
        expected = [e / sum(exps) for e in exps]
        assert probs == pytest.approx(expected)

    def test_temperature_lower_sharpens_higher_flattens(self):
        logits = [1.0, 2.0, 3.0]
        sharp = jev.compute_label_probabilities(logits, [0, 1, 2], temperature=0.5)
        base = jev.compute_label_probabilities(logits, [0, 1, 2], temperature=1.0)
        flat = jev.compute_label_probabilities(logits, [0, 1, 2], temperature=2.0)
        assert sharp[2] > base[2] > flat[2]
        assert flat[2] - flat[0] < base[2] - base[0] < sharp[2] - sharp[0]

    def test_zero_or_invalid_temperature_falls_back_to_one(self):
        logits = [0.5, 1.5]
        base = jev.compute_label_probabilities(logits, [0, 1], temperature=1.0)
        assert jev.compute_label_probabilities(logits, [0, 1], temperature=0.0) == pytest.approx(base)
        assert jev.compute_label_probabilities(logits, [0, 1], temperature=-2.0) == pytest.approx(base)
        assert jev.compute_label_probabilities(
            logits, [0, 1], temperature=float("nan")
        ) == pytest.approx(base)

    def test_single_label_probability_is_one(self):
        assert jev.compute_label_probabilities([0.1, 2.0, -3.0], [1]) == [1.0]

    def test_nan_logit_treated_as_minus_inf(self):
        probs = jev.compute_label_probabilities([float("nan"), 2.0], [0, 1])
        assert probs[0] == 0.0
        assert probs[1] == pytest.approx(1.0)

    def test_positive_inf_split_equally(self):
        probs = jev.compute_label_probabilities(
            [float("inf"), float("inf"), 1.0], [0, 1, 2]
        )
        assert probs == pytest.approx([0.5, 0.5, 0.0])

    def test_all_minus_inf_or_nan_raises(self):
        with pytest.raises(ValueError):
            jev.compute_label_probabilities([float("-inf"), float("-inf")], [0, 1])
        with pytest.raises(ValueError):
            jev.compute_label_probabilities([float("nan"), float("nan")], [0, 1])

    def test_empty_or_out_of_range_label_ids_raises(self):
        with pytest.raises(ValueError):
            jev.compute_label_probabilities([1.0, 2.0], [])
        with pytest.raises(ValueError):
            jev.compute_label_probabilities([1.0, 2.0], [2])
        with pytest.raises(ValueError):
            jev.compute_label_probabilities([1.0, 2.0], [-1])


# --------------------------------------------------------------------------- #
# parse_judge_request
# --------------------------------------------------------------------------- #
class TestParseJudgeRequest:
    def test_valid_full_payload(self):
        payload = {
            "messages": [{"role": "user", "content": "你好"}],
            "label_tokens": {"是": "是", "否": "否"},
            "model": "Qwen3-0.6B",
            "temperature": 0.7,
        }
        messages, label_tokens, model, temperature = jev.parse_judge_request(payload)
        assert messages == [{"role": "user", "content": "你好"}]
        assert label_tokens == {"是": "是", "否": "否"}
        assert model == "Qwen3-0.6B"
        assert temperature == 0.7

    def test_defaults_when_optional_fields_absent(self):
        payload = {
            "messages": [{"role": "user", "content": "hi"}],
            "label_tokens": {"是": "是"},
        }
        _, _, model, temperature = jev.parse_judge_request(payload)
        assert model == ""
        assert temperature == 1.0

    def test_temperature_boundaries_accepted(self):
        base = {
            "messages": [{"role": "user", "content": "hi"}],
            "label_tokens": {"是": "是"},
        }
        assert jev.parse_judge_request({**base, "temperature": 0})[3] == 0.0
        assert jev.parse_judge_request({**base, "temperature": 2})[3] == 2.0

    @pytest.mark.parametrize(
        "payload",
        [
            {},
            {"messages": [], "label_tokens": {"是": "是"}},
            {"messages": "not-list", "label_tokens": {"是": "是"}},
            {"messages": [{"role": "user"}], "label_tokens": {"是": "是"}},
            {"messages": [{"role": "", "content": "x"}], "label_tokens": {"是": "是"}},
            {"messages": [{"role": "user", "content": 1}], "label_tokens": {"是": "是"}},
            {"messages": [{"role": "user", "content": "x"}], "label_tokens": {}},
            {"messages": [{"role": "user", "content": "x"}], "label_tokens": []},
            {"messages": [{"role": "user", "content": "x"}], "label_tokens": {"是": ""}},
            {"messages": [{"role": "user", "content": "x"}], "label_tokens": {"是": 1}},
            {
                "messages": [{"role": "user", "content": "x"}],
                "label_tokens": {"是": "是"},
                "model": 123,
            },
            {
                "messages": [{"role": "user", "content": "x"}],
                "label_tokens": {"是": "是"},
                "temperature": "0.5",
            },
            {
                "messages": [{"role": "user", "content": "x"}],
                "label_tokens": {"是": "是"},
                "temperature": True,
            },
            {
                "messages": [{"role": "user", "content": "x"}],
                "label_tokens": {"是": "是"},
                "temperature": -0.1,
            },
            {
                "messages": [{"role": "user", "content": "x"}],
                "label_tokens": {"是": "是"},
                "temperature": 2.5,
            },
            {
                "messages": [{"role": "user", "content": "x"}],
                "label_tokens": {"是": "是"},
                "temperature": float("nan"),
            },
        ],
    )
    def test_invalid_payload_raises(self, payload):
        with pytest.raises(ValueError):
            jev.parse_judge_request(payload)

    def test_non_dict_payload_raises(self):
        with pytest.raises(ValueError):
            jev.parse_judge_request(["not", "dict"])


# --------------------------------------------------------------------------- #
# JevEngine.judge（注入假 tokenizer / model）
# --------------------------------------------------------------------------- #
class TestJevEngineJudge:
    def test_judge_returns_probabilities_and_elapsed(self):
        engine = _make_engine(logits_row=[4.0, 2.0, 1.0, 0.0])
        messages = [{"role": "user", "content": "要打开灯吗？"}]
        result = engine.judge(messages, _LABEL_TOKENS, temperature=1.0)

        assert set(result["probabilities"].keys()) == {"是", "否", "也许", "不知道"}
        assert sum(result["probabilities"].values()) == pytest.approx(1.0)
        # logits 4/2/1/0 单调递减 → 概率也严格单调递减
        probs = result["probabilities"]
        assert probs["是"] > probs["否"] > probs["也许"] > probs["不知道"] > 0.0
        assert isinstance(result["elapsed_ms"], float)
        assert result["elapsed_ms"] >= 0.0
        assert engine.is_loaded is True
        assert engine._model.call_count == 1
        # 默认路径使用 enable_thinking=False 构造 prompt
        assert engine._tokenizer.template_calls[0]["kwargs"].get("enable_thinking") is False
        # tokenizer 只做一次前向所需编码
        assert len(engine._tokenizer.prompt_calls) == 1

    def test_judge_skips_real_model_load_when_injected(self, monkeypatch):
        engine = _make_engine()

        def _boom():
            raise AssertionError("注入替身时不应触发真实模型加载")

        monkeypatch.setattr(engine, "_load_models", _boom)
        engine.judge([{"role": "user", "content": "hi"}], _LABEL_TOKENS)
        assert engine.is_loaded is True

    def test_enable_thinking_fallback_on_type_error(self):
        engine = _make_engine(accepts_thinking=False)
        result = engine.judge([{"role": "user", "content": "hi"}], _LABEL_TOKENS)
        assert sum(result["probabilities"].values()) == pytest.approx(1.0)
        calls = engine._tokenizer.template_calls
        assert len(calls) == 2
        assert calls[0]["kwargs"].get("enable_thinking") is False
        assert "enable_thinking" not in calls[1]["kwargs"]
        assert calls[1]["add_generation_prompt"] is True

    def test_judge_multi_token_label_raises(self):
        engine = _make_engine(encode_map={"多": [1, 2]})
        with pytest.raises(ValueError):
            engine.judge([{"role": "user", "content": "hi"}], {"多": "多"})

    def test_judge_invalid_messages_raises_before_forward(self):
        engine = _make_engine()
        with pytest.raises(ValueError):
            engine.judge([], _LABEL_TOKENS)
        assert engine._model.call_count == 0


# --------------------------------------------------------------------------- #
# HTTP 端点（FastAPI TestClient，替换模块级 engine 为替身）
# --------------------------------------------------------------------------- #
@pytest.fixture
def http_client(monkeypatch):
    """把模块级 engine 替换为注入假模型的引擎，返回 (TestClient, engine)。"""
    fake_engine = _make_engine(logits_row=[4.0, 2.0, 1.0, 0.0])
    monkeypatch.setattr(jev, "engine", fake_engine)
    return TestClient(jev.app), fake_engine


_VALID_BODY = {
    "messages": [{"role": "user", "content": "要打开灯吗？"}],
    "label_tokens": _LABEL_TOKENS,
}


class TestHttpEndpoints:
    def test_health_does_not_trigger_loading(self, http_client):
        client, fake_engine = http_client
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["model"] == "Qwen3-0.6B"
        assert body["loaded"] is False
        assert body["device"] == "cpu"
        assert fake_engine.is_loaded is False
        assert fake_engine._model.call_count == 0

    def test_judge_success_default_model_and_loaded(self, http_client):
        client, fake_engine = http_client
        resp = client.post("/v1/judge", json=_VALID_BODY)
        assert resp.status_code == 200
        body = resp.json()
        assert body["model"] == "Qwen3-0.6B"
        assert set(body["probabilities"].keys()) == set(_LABEL_TOKENS.keys())
        assert sum(body["probabilities"].values()) == pytest.approx(1.0)
        assert body["elapsed_ms"] >= 0
        assert fake_engine.is_loaded is True

        health = client.get("/health").json()
        assert health["loaded"] is True

    def test_judge_echoes_request_model(self, http_client):
        client, _ = http_client
        resp = client.post("/v1/judge", json={**_VALID_BODY, "model": "Qwen3-0.6B-custom"})
        assert resp.status_code == 200
        assert resp.json()["model"] == "Qwen3-0.6B-custom"

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"messages": [], "label_tokens": _LABEL_TOKENS},
            {"messages": _VALID_BODY["messages"], "label_tokens": {}},
            {**_VALID_BODY, "temperature": 5.0},
        ],
    )
    def test_judge_invalid_payload_returns_400(self, http_client, body):
        client, _ = http_client
        resp = client.post("/v1/judge", json=body)
        assert resp.status_code == 400
        assert "detail" in resp.json()

    def test_judge_malformed_json_returns_400(self, http_client):
        client, _ = http_client
        resp = client.post(
            "/v1/judge",
            content="{not-json",
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code == 400

    def test_judge_internal_error_returns_503_without_traceback(self, http_client):
        client, fake_engine = http_client

        def _boom(*args, **kwargs):
            raise RuntimeError("secret-internal-detail")

        fake_engine.judge = _boom
        resp = client.post("/v1/judge", json=_VALID_BODY)
        assert resp.status_code == 503
        assert resp.json() == {"detail": "JEV 判定服务不可用"}
        assert "secret-internal-detail" not in resp.text
        assert "Traceback" not in resp.text


# --------------------------------------------------------------------------- #
# voice_assistant 配置节
# --------------------------------------------------------------------------- #
class TestVoiceAssistantConfig:
    def test_defaults_exact(self):
        va = UnifiedConfig().voice_assistant
        assert isinstance(va, VoiceAssistantSection)
        assert isinstance(va.cot, VoiceCotConfig)
        assert isinstance(va.async_tools, VoiceAsyncToolsConfig)
        assert isinstance(va.proactive_vision, VoiceProactiveVisionConfig)

        assert va.cot.enabled is False
        assert va.cot.tool_name == "voice_think"
        assert va.cot.endpoint == ""
        assert va.cot.model == ""
        assert va.cot.timeout_ms == 4000
        assert va.cot.max_tokens == 512
        assert va.cot.max_concurrent == 1
        assert va.cot.thinking_field == "chat_template_kwargs"
        assert va.cot.thinking_param == "enable_thinking"

        assert va.async_tools.enabled is False
        assert va.async_tools.max_pending == 2
        assert va.async_tools.flush_on_gap is True

        assert va.proactive_vision.enabled is False
        assert va.proactive_vision.max_bytes == 409600
        assert va.proactive_vision.max_age_ms == 1500
        assert va.proactive_vision.prefill_on_frame is False

    def test_defaults_dump_matches(self):
        dumped = UnifiedConfig().model_dump()["voice_assistant"]
        assert dumped == {
            "cot": {
                "enabled": False,
                "tool_name": "voice_think",
                "endpoint": "",
                "model": "",
                "timeout_ms": 4000,
                "max_tokens": 512,
                "max_concurrent": 1,
                "thinking_field": "chat_template_kwargs",
                "thinking_param": "enable_thinking",
            },
            "async_tools": {
                "enabled": False,
                "max_pending": 2,
                "flush_on_gap": True,
            },
            "proactive_vision": {
                "enabled": False,
                "max_bytes": 409600,
                "max_age_ms": 1500,
                "prefill_on_frame": False,
            },
        }

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"cot": {"timeout_ms": 1}},
            {"cot": {"timeout_ms": 60001}},
            {"cot": {"max_tokens": 15}},
            {"cot": {"max_tokens": 4097}},
            {"cot": {"max_concurrent": 0}},
            {"cot": {"max_concurrent": 9}},
            {"async_tools": {"max_pending": 0}},
            {"async_tools": {"max_pending": 9}},
            {"proactive_vision": {"max_bytes": 10}},
            {"proactive_vision": {"max_bytes": 5242881}},
            {"proactive_vision": {"max_age_ms": 50}},
            {"proactive_vision": {"max_age_ms": 10001}},
        ],
    )
    def test_out_of_range_rejected(self, kwargs):
        with pytest.raises(ValidationError):
            VoiceAssistantSection(**kwargs)

    def test_extra_forbidden_at_all_levels(self):
        with pytest.raises(ValidationError):
            VoiceAssistantSection(unknown_key=True)
        with pytest.raises(ValidationError):
            VoiceAssistantSection(cot={"unknown_key": 1})
        with pytest.raises(ValidationError):
            VoiceAssistantSection(async_tools={"unknown_key": 1})
        with pytest.raises(ValidationError):
            VoiceAssistantSection(proactive_vision={"unknown_key": 1})
        with pytest.raises(ValidationError):
            UnifiedConfig(voice_assistant={"unknown_key": 1})


# --------------------------------------------------------------------------- #
# CUDA Graph 固定桶：纯函数、环境变量闸门与回退路径（不加载真实模型/GPU）
# --------------------------------------------------------------------------- #
class TestGraphBucketSelection:
    def test_graph_buckets_cover_128_256_512(self):
        assert jev.GRAPH_BUCKETS == (128, 256, 512)

    @pytest.mark.parametrize(
        "seq_len, expected",
        [
            (1, 128),
            (127, 128),
            (128, 128),
            (129, 256),
            (256, 256),
            (257, 512),
            (512, 512),
            (513, None),
            (1024, None),
            (0, None),
            (-1, None),
        ],
    )
    def test_select_graph_bucket_boundaries(self, seq_len, expected):
        assert jev.select_graph_bucket(seq_len) == expected

    def test_select_graph_bucket_invalid_type_returns_none(self):
        assert jev.select_graph_bucket(None) is None
        assert jev.select_graph_bucket("abc") is None
        assert jev.select_graph_bucket(True) is None


class TestBuildLeftPaddedInputs:
    def test_left_padding_layout_real_tokens_at_tail(self):
        ids, mask, pos = jev.build_left_padded_inputs([7, 8, 9], 5, 0)
        assert ids == [0, 0, 7, 8, 9]
        assert mask == [0, 0, 1, 1, 1]
        assert pos == [0, 0, 0, 1, 2]

    def test_full_bucket_no_padding(self):
        ids, mask, pos = jev.build_left_padded_inputs([1, 2, 3], 3, 9)
        assert ids == [1, 2, 3]
        assert mask == [1, 1, 1]
        assert pos == [0, 1, 2]

    def test_single_token_padded_to_128(self):
        ids, mask, pos = jev.build_left_padded_inputs([42], 128, 7)
        assert ids[:-1] == [7] * 127 and ids[-1] == 42
        assert mask[:-1] == [0] * 127 and mask[-1] == 1
        assert pos == [0] * 128

    def test_position_ids_increment_from_zero_for_real_tokens(self):
        ids, mask, pos = jev.build_left_padded_inputs([5, 6], 4, 0)
        assert ids == [0, 0, 5, 6]
        assert mask == [0, 0, 1, 1]
        assert pos == [0, 0, 0, 1]

    @pytest.mark.parametrize("bad_bucket", [0, -1, 1.5, True])
    def test_invalid_bucket_len_raises(self, bad_bucket):
        with pytest.raises(ValueError):
            jev.build_left_padded_inputs([1], bad_bucket, 0)

    def test_sequence_longer_than_bucket_raises(self):
        with pytest.raises(ValueError):
            jev.build_left_padded_inputs([1, 2, 3, 4], 3, 0)

    def test_empty_ids_raises(self):
        with pytest.raises(ValueError):
            jev.build_left_padded_inputs([], 4, 0)


class TestResolvePadTokenId:
    def test_prefers_pad_token_id(self):
        tok = SimpleNamespace(pad_token_id=11, eos_token_id=22)
        assert jev.resolve_pad_token_id(tok) == 11

    def test_falls_back_to_eos_token_id(self):
        tok = SimpleNamespace(pad_token_id=None, eos_token_id=22)
        assert jev.resolve_pad_token_id(tok) == 22
        tok_no_pad_attr = SimpleNamespace(eos_token_id=33)
        assert jev.resolve_pad_token_id(tok_no_pad_attr) == 33

    def test_missing_returns_none(self):
        assert jev.resolve_pad_token_id(SimpleNamespace()) is None
        assert (
            jev.resolve_pad_token_id(
                SimpleNamespace(pad_token_id=None, eos_token_id=None)
            )
            is None
        )


class TestCudaGraphEnvGating:
    def test_unset_or_enabled_values(self, monkeypatch):
        monkeypatch.delenv("CXO_JEV_USE_CUDA_GRAPH", raising=False)
        assert jev.cuda_graph_env_enabled() is True
        monkeypatch.setenv("CXO_JEV_USE_CUDA_GRAPH", "1")
        assert jev.cuda_graph_env_enabled() is True

    @pytest.mark.parametrize("value", ["0", "false", "FALSE", "False", " false "])
    def test_disabled_values(self, monkeypatch, value):
        monkeypatch.setenv("CXO_JEV_USE_CUDA_GRAPH", value)
        assert jev.cuda_graph_env_enabled() is False


class TestCudaGraphFallback:
    def test_fake_engine_on_cuda_device_stays_on_eager(self, monkeypatch):
        monkeypatch.delenv("CXO_JEV_USE_CUDA_GRAPH", raising=False)
        engine = _make_engine()
        engine._device = "cuda"
        # 即使存在图条目，非 torch 模型（测试替身）也必须走 eager，不触发 torch import
        engine._cuda_graphs = {128: {"graph": object()}}
        result = engine.judge([{"role": "user", "content": "hi"}], _LABEL_TOKENS)
        assert engine._model.call_count == 1
        assert sum(result["probabilities"].values()) == pytest.approx(1.0)

    def test_env_zero_forces_eager_even_with_graphs(self, monkeypatch):
        monkeypatch.setenv("CXO_JEV_USE_CUDA_GRAPH", "0")
        engine = _make_engine()
        engine._cuda_graphs = {128: {"graph": object()}}
        assert engine._should_use_cuda_graph(engine._model) is False
        result = engine.judge([{"role": "user", "content": "hi"}], _LABEL_TOKENS)
        assert engine._model.call_count == 1
        assert sum(result["probabilities"].values()) == pytest.approx(1.0)

    def test_graph_exception_falls_back_to_eager(self, monkeypatch):
        engine = _make_engine()
        monkeypatch.setattr(engine, "_should_use_cuda_graph", lambda model: True)

        def _boom(*args, **kwargs):
            raise RuntimeError("graph-boom")

        monkeypatch.setattr(engine, "_judge_with_graph", _boom)
        result = engine.judge([{"role": "user", "content": "hi"}], _LABEL_TOKENS)
        assert engine._model.call_count == 1
        assert set(result["probabilities"].keys()) == set(_LABEL_TOKENS.keys())
        assert sum(result["probabilities"].values()) == pytest.approx(1.0)

    def test_graph_returning_none_falls_back_to_eager(self, monkeypatch):
        engine = _make_engine()
        monkeypatch.setattr(engine, "_should_use_cuda_graph", lambda model: True)
        monkeypatch.setattr(engine, "_judge_with_graph", lambda *args, **kwargs: None)
        result = engine.judge([{"role": "user", "content": "hi"}], _LABEL_TOKENS)
        assert engine._model.call_count == 1
        assert set(result["probabilities"].keys()) == set(_LABEL_TOKENS.keys())

    def test_fake_engine_init_leaves_graphs_empty(self, monkeypatch):
        monkeypatch.delenv("CXO_JEV_USE_CUDA_GRAPH", raising=False)
        engine = _make_engine()
        engine.judge([{"role": "user", "content": "hi"}], _LABEL_TOKENS)
        assert engine._graph_initialized is True
        assert engine._cuda_graphs == {}
        assert engine.is_cuda_graph_enabled is False


class TestHttpCudaGraphCompat:
    def test_health_reports_cuda_graph_false_for_eager_engine(self, http_client):
        client, _ = http_client
        body = client.get("/health").json()
        assert body["cuda_graph"] is False
        assert body["status"] == "ok"

    def test_judge_graph_exception_still_returns_200_via_eager(
        self, http_client, monkeypatch
    ):
        client, fake_engine = http_client
        monkeypatch.setattr(fake_engine, "_should_use_cuda_graph", lambda model: True)

        def _boom(*args, **kwargs):
            raise RuntimeError("graph-error")

        monkeypatch.setattr(fake_engine, "_judge_with_graph", _boom)
        resp = client.post("/v1/judge", json=_VALID_BODY)
        assert resp.status_code == 200
        assert sum(resp.json()["probabilities"].values()) == pytest.approx(1.0)
