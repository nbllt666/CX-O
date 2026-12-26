"""JEV 判定服务运维自检脚本离线单测（纯函数 + CLI 注入桩，不连 8010、不加载 torch）。

运行：``python -m pytest -q tests/test_jev_selfcheck.py``
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

try:
    from tools import jev_selfcheck as js
except Exception:  # pragma: no cover - 回退直接按 tools 目录导入
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    import jev_selfcheck as js

CLEAN_PROBS = {
    "CONTINUE": 0.1,
    "INTERRUPT": 0.7,
    "REPLY": 0.15,
    "SILENT": 0.05,
}


def _record(text: str, *, elapsed: float, probabilities=CLEAN_PROBS, degraded: bool = False,
            decision: str = "INTERRUPT") -> dict:
    """构造一条判定结果记录（模拟 collect_results 输出）。"""
    record = {
        "text": text,
        "index": 0,
        "decision": decision,
        "raw_decision": "" if degraded else decision,
        "confidence": 0.0 if degraded else max(probabilities.values()),
        "elapsed_ms": elapsed,
        "degraded": degraded,
        "degraded_reason": "timeout" if degraded else "",
        "circuit_open": False,
        "probabilities": None if degraded else dict(probabilities),
    }
    record["status"] = js.classify_result(record)
    return record


# ---------------------------------------------------------------- classify_result
def test_classify_result_ok_and_degraded():
    assert js.classify_result({"degraded": False, "probabilities": CLEAN_PROBS, "decision": "INTERRUPT"}) == "ok"
    assert js.classify_result({"degraded": True, "probabilities": CLEAN_PROBS, "decision": "CONTINUE"}) == "degraded"


def test_classify_result_invalid_probabilities():
    # 缺失 probabilities
    assert js.classify_result({"degraded": False, "probabilities": None, "decision": "CONTINUE"}) == "degraded"
    # 键集合缺失
    partial = {"CONTINUE": 0.5, "INTERRUPT": 0.5}
    assert js.classify_result({"degraded": False, "probabilities": partial, "decision": "CONTINUE"}) == "degraded"
    # 概率和不为 1
    bad_sum = {"CONTINUE": 0.5, "INTERRUPT": 0.5, "REPLY": 0.5, "SILENT": 0.0}
    assert js.classify_result({"degraded": False, "probabilities": bad_sum, "decision": "CONTINUE"}) == "degraded"
    # decision 非法
    assert js.classify_result({"degraded": False, "probabilities": CLEAN_PROBS, "decision": "NOPE"}) == "degraded"


def test_classify_result_accepts_object():
    class Obj:
        degraded = False
        probabilities = CLEAN_PROBS
        decision = "SILENT"

    assert js.classify_result(Obj()) == "ok"


# ---------------------------------------------------------------- summarize_results
def test_summarize_results_normal():
    records = [
        _record("a", elapsed=10.0),
        _record("a", elapsed=30.0),
        _record("b", elapsed=20.0),
        _record("b", elapsed=40.0),
    ]
    summary = js.summarize_results(records)
    assert summary["total"] == 4
    assert summary["ok"] == 4
    assert summary["degraded"] == 0
    assert summary["degraded_rate"] == 0.0
    assert summary["p50_ms"] == pytest.approx(20.0)
    assert summary["p95_ms"] == pytest.approx(40.0)
    assert summary["mean_ms"] == pytest.approx(25.0)
    assert summary["min_ms"] == pytest.approx(10.0)
    assert summary["max_ms"] == pytest.approx(40.0)
    per_sample = {item["text"]: item for item in summary["per_sample"]}
    assert per_sample["a"]["calls"] == 2
    assert per_sample["a"]["avg_probabilities"]["INTERRUPT"] == pytest.approx(0.7)
    assert per_sample["a"]["avg_elapsed_ms"] == pytest.approx(20.0)


def test_summarize_results_counts_degraded():
    records = [
        _record("a", elapsed=10.0),
        _record("a", elapsed=12.0, degraded=True, probabilities=None, decision="CONTINUE"),
        _record("b", elapsed=14.0),
    ]
    summary = js.summarize_results(records)
    assert summary["total"] == 3
    assert summary["ok"] == 2
    assert summary["degraded"] == 1
    assert summary["degraded_rate"] == pytest.approx(1 / 3, rel=1e-3)
    assert summary["p50_ms"] == pytest.approx(12.0)


def test_summarize_results_empty_does_not_crash():
    summary = js.summarize_results([])
    assert summary["total"] == 0
    assert summary["ok"] == 0
    assert summary["degraded"] == 0
    assert summary["degraded_rate"] == 0.0
    assert summary["p50_ms"] is None
    assert summary["p95_ms"] is None
    assert summary["per_sample"] == []


# ---------------------------------------------------------------- build_long_prompt_text
def test_build_long_prompt_text_length_and_repeatable():
    first = js.build_long_prompt_text()
    second = js.build_long_prompt_text()
    assert len(first) >= 1800
    assert first == second
    assert isinstance(first, str) and first.strip()
    assert len(js.build_long_prompt_text(min_chars=200)) >= 200


# ---------------------------------------------------------------- check_health_payload
def test_check_health_payload_variants():
    ok, _ = js.check_health_payload({"status": "ok", "loaded": True, "device": "cuda", "cuda_graph": True})
    assert ok is True

    ok, msg = js.check_health_payload({"status": "ok", "loaded": False})
    assert ok is False and "loaded" in msg

    ok, msg = js.check_health_payload({"status": "ok"})
    assert ok is False and "loaded" in msg

    ok, _ = js.check_health_payload("not a dict")
    assert ok is False

    ok, _ = js.check_health_payload({"status": "error", "loaded": True})
    assert ok is False


# ---------------------------------------------------------------- main CLI（注入桩）
def _patch_success(monkeypatch, records=None):
    """把健康检查与判定链路替换为离线桩，返回成功路径。"""
    monkeypatch.setattr(
        js,
        "fetch_health",
        lambda endpoint: {"status": "ok", "loaded": True, "device": "cpu", "cuda_graph": False},
    )
    monkeypatch.setattr(js, "make_client", lambda endpoint, model, timeout_ms: object())

    if records is None:
        records = [
            _record(text, elapsed=5.0 + i)
            for i, text in enumerate(js.SAMPLE_TEXTS)
        ]

    async def _fake_collect(client, sample_texts, samples):
        return records

    monkeypatch.setattr(js, "collect_results", _fake_collect)
    return records


def test_main_success_exit_zero_json(monkeypatch, capsys):
    _patch_success(monkeypatch)
    monkeypatch.setattr(
        js,
        "run_long_check",
        lambda endpoint, model, timeout_ms, **kwargs: {
            "ok": True,
            "http_status": 200,
            "elapsed_ms": 180.0,
            "prompt_chars": 1900,
            "probabilities": dict(CLEAN_PROBS),
            "error": "",
        },
    )
    code = js.main(["--samples", "1", "--long-check", "--json"])
    assert code == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["ok"] is True
    assert report["exit_code"] == 0
    assert report["summary"]["degraded"] == 0
    assert report["summary"]["total"] == len(js.SAMPLE_TEXTS)
    assert report["long_check"]["ok"] is True
    assert report["health"]["loaded"] is True


def test_main_degraded_exit_one(monkeypatch, capsys):
    records = [_record(js.SAMPLE_TEXTS[0], elapsed=10.0, degraded=True, probabilities=None, decision="CONTINUE")]
    _patch_success(monkeypatch, records=records)
    code = js.main(["--samples", "1"])
    assert code == 1
    out = capsys.readouterr().out
    assert "FAIL" in out


def test_main_long_check_failure_exit_one(monkeypatch, capsys):
    _patch_success(monkeypatch)
    monkeypatch.setattr(
        js,
        "run_long_check",
        lambda endpoint, model, timeout_ms, **kwargs: {
            "ok": False,
            "error": "长请求返回非 200: 503",
            "elapsed_ms": 50.0,
        },
    )
    code = js.main(["--samples", "1", "--long-check", "--json"])
    assert code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["long_check"]["ok"] is False


def test_main_health_unreachable_exit_one(monkeypatch, capsys):
    def _boom(endpoint):
        raise OSError("connection refused")

    monkeypatch.setattr(js, "fetch_health", _boom)
    code = js.main(["--samples", "1", "--json"])
    assert code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False
    assert "健康检查" in report["error"]


def test_main_health_not_loaded_warmup_fail_exit_one(monkeypatch, capsys):
    """loaded=false 且预热后仍未加载 → exit 1。"""
    monkeypatch.setattr(js, "fetch_health", lambda endpoint: {"status": "ok", "loaded": False})
    monkeypatch.setattr(js, "warmup_service", lambda endpoint, model="", **kw: {"elapsed_ms": 1.0})
    code = js.main(["--samples", "1"])
    assert code == 1


def test_main_health_not_loaded_auto_warmup_success(monkeypatch, capsys):
    """loaded=false → 自动发预热请求触发懒加载 → 复查 loaded=true → 继续自检通过。"""
    calls = {"health": 0, "warmup": 0}

    def _fake_health(endpoint):
        calls["health"] += 1
        loaded = calls["health"] >= 2
        return {"status": "ok", "loaded": loaded, "device": "cuda", "cuda_graph": True}

    def _fake_warmup(endpoint, model="", **kw):
        calls["warmup"] += 1
        return {"elapsed_ms": 30.0}

    monkeypatch.setattr(js, "fetch_health", _fake_health)
    monkeypatch.setattr(js, "warmup_service", _fake_warmup)
    monkeypatch.setattr(js, "make_client", lambda endpoint, model, timeout_ms: object())

    async def _fake_collect(client, sample_texts, samples):
        return [_record(text, elapsed=5.0 + i) for i, text in enumerate(js.SAMPLE_TEXTS)]

    monkeypatch.setattr(js, "collect_results", _fake_collect)
    code = js.main(["--samples", "1", "--json"])
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert calls["warmup"] == 1
    assert calls["health"] == 2
    assert report["health"]["loaded"] is True
    assert report["ok"] is True
    # GPU 设备下未显式指定 timeout 时默认用 2000ms
    assert report["timeout_ms"] == js.DEFAULT_TIMEOUT_MS


def test_main_cpu_device_auto_relaxes_timeout(monkeypatch, capsys):
    """CPU 设备且未显式 --timeout-ms → 自动放宽到 DEFAULT_TIMEOUT_MS_CPU。"""
    _patch_success(monkeypatch)
    code = js.main(["--samples", "1", "--json"])
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["timeout_ms"] == js.DEFAULT_TIMEOUT_MS_CPU
