"""F1 修复回归：章节判定必须走 CX-S ``/v1/affect/decision``（判定与推理归 CX-S）。

覆盖：

1. ``AffectClient.decide``：POST ``/v1/affect/decision``、带 ``trace_id`` 与超时、
   返回 CX-S ``Decision`` 原样字典；
2. ``decide`` 失败归口：503 / 超时 / 服务端拒绝 / 非对象返回体一律
   ``AffectUnavailable``（**不伪造**判定，且失败不把请求键永久锁死）；
3. ``_build_chapter_decider``：CX-S 正常 → 用远端方向/强度/knob/intent_id 且
   ``source="cxs"``；CX-S 不可用 → 本地标签 + ``source="fallback_local"`` +
   ``degraded=True``；无客户端 → ``source="unavailable"``；
4. 断言本地标签永不自称 ``source="cxs"``（GN-004 缺陷的防回归闸门）。

运行：``& 'c:\\CX-O\\py311\\Scripts\\python.exe' -m pytest -q tests/test_dream_decider_cxs.py``
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from server.autonomy.core.affect import client as C
from server.main import _build_chapter_decider

#: 有 episode 证据的通道替身（效价为正、唤醒度高 → policy 标签 positive_high，两轴均值 0.7）。
EPISODE: Dict[str, Any] = {"valence": 0.8, "arousal": 0.6}


# --------------------------------------------------------------------------- #
# 测试替身
# --------------------------------------------------------------------------- #
class _Transport:
    """脚本化传输：按顺序回放 ``HttpResponse`` / 抛异常，并记录每次调用。"""

    def __init__(self, script: List[Any]) -> None:
        self.script = list(script)
        self.calls: List[Dict[str, Any]] = []

    def __call__(self, method: str, url: str, payload: Any, *, timeout_s: float) -> Any:
        """记录调用并按脚本回放（脚本耗尽后返回 200 空对象）。"""
        self.calls.append(
            {"method": method, "url": url, "payload": payload, "timeout_s": timeout_s}
        )
        item = self.script.pop(0) if self.script else C.HttpResponse(200, {})
        if isinstance(item, BaseException):
            raise item
        return item


class _Channel:
    """返回固定 episode 快照的通道替身。"""

    def __init__(self, episode: Any = EPISODE) -> None:
        self._episode = episode

    def current_episode(self) -> Any:
        """返回构造时给定的 episode（``None`` 模拟无证据）。"""
        return dict(self._episode) if isinstance(self._episode, dict) else self._episode


class _RecordingClient:
    """记录判定入参并返回固定 ``Decision`` / 抛固定异常的客户端替身。"""

    def __init__(self, decision: Any = None, error: BaseException | None = None) -> None:
        self.decision = decision
        self.error = error
        self.calls: List[Dict[str, Any]] = []

    def decide(self, state: Any, episode: Any, knob: Any = None, *, trace_id: Any = None) -> Any:
        """记录 ``(state, episode, knob, trace_id)`` 后返回/抛出脚本结果。"""
        self.calls.append(
            {"state": state, "episode": dict(episode or {}), "knob": knob, "trace_id": trace_id}
        )
        if self.error is not None:
            raise self.error
        return dict(self.decision or {})


def _decision(**over: Any) -> Dict[str, Any]:
    """CX-S ``Decision`` 形状的合格快照（只取章节判定用到的字段）。"""
    decision: Dict[str, Any] = {
        "emotion_word": "欣然",
        "dir_id": "valence_pos",
        "dir_slot": 0,
        "intensity": 0.42,
        "knob": {"emotion_intensity": 0.33, "c": 0.11, "inject": True},
        "intent": {"intent_id": "intent-9"},
        "trace_id": "trace-1",
        "unavailable": None,
    }
    decision.update(over)
    return decision


def _patch_channel(monkeypatch: pytest.MonkeyPatch, channel: Any) -> None:
    """把 ``get_affect_channel`` 替换为通道替身（装配层在函数内导入该符号）。"""
    import server.services.emotion_instruction_service as affect_service

    monkeypatch.setattr(affect_service, "get_affect_channel", lambda: channel)


# --------------------------------------------------------------------------- #
# 1. client.decide：端点、trace_id、超时、返回原样
# --------------------------------------------------------------------------- #
def test_decide_posts_decision_endpoint_with_trace_and_timeout():
    """POST ``/v1/affect/decision``，带 ``trace_id``/超时，返回 CX-S Decision 原样。"""
    transport = _Transport([C.HttpResponse(200, _decision())])
    client = C.AffectClient(base_url="http://127.0.0.1:8082", transport=transport, timeout_s=1.5)

    result = client.decide(None, EPISODE, knob=0.7, trace_id="dreamtalk-chapter:s1:c1")

    assert result["dir_id"] == "valence_pos"
    assert result["intent"]["intent_id"] == "intent-9"
    call = transport.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "http://127.0.0.1:8082/v1/affect/decision"
    assert call["timeout_s"] == pytest.approx(1.5)
    assert call["payload"]["state"] is None
    assert call["payload"]["episode"] == EPISODE
    assert call["payload"]["knob"] == pytest.approx(0.7)
    assert call["payload"]["trace_id"] == "dreamtalk-chapter:s1:c1"


def test_decide_503_raises_affect_unavailable():
    """503 → ``AffectUnavailable``（不返回伪造判定）。"""
    transport = _Transport([C.HttpResponse(503, {"error_code": "cx_s_unavailable"})] * 3)
    client = C.AffectClient(transport=transport, max_attempts=2)

    with pytest.raises(C.AffectUnavailable) as excinfo:
        client.decide(None, EPISODE, knob=0.5, trace_id="t-503")

    assert excinfo.value.error_code == "cx_s_unavailable"
    assert excinfo.value.retry == "same_request_limited"
    assert transport.calls and all(
        call["url"].endswith("/v1/affect/decision") for call in transport.calls
    )


def test_decide_timeout_raises_affect_unavailable():
    """超时 → ``AffectUnavailable``（归 affect 故障，不是聊天端点错误）。"""
    transport = _Transport([TimeoutError("判定超时")] * 2)
    client = C.AffectClient(transport=transport, max_attempts=2)

    with pytest.raises(C.AffectUnavailable):
        client.decide(None, EPISODE, knob=0.5)


def test_decide_rejection_keeps_error_code_and_does_not_fabricate():
    """服务端拒绝（422）→ ``AffectUnavailable``，原 ``error_code`` 保留在 details。"""
    body = {"error_code": "motivation_event_invalid", "message": "旋钮被拒", "retry": "no"}
    client = C.AffectClient(transport=_Transport([C.HttpResponse(422, body)]))

    with pytest.raises(C.AffectUnavailable) as excinfo:
        client.decide(None, EPISODE, knob=0.5)

    assert excinfo.value.details["error_code"] == "motivation_event_invalid"
    assert excinfo.value.details["reason"] == "decision_rejected"


def test_decide_non_object_body_raises_instead_of_faking():
    """200 但返回体非对象 → ``AffectUnavailable``（不把空壳当判定）。"""
    client = C.AffectClient(transport=_Transport([C.HttpResponse(200, "ok")]))

    with pytest.raises(C.AffectUnavailable):
        client.decide(None, EPISODE, knob=0.5)


def test_decide_failure_does_not_lock_out_later_calls():
    """失败后再次判定仍发起网络（同一请求键记账不跨调用累积）。"""
    transport = _Transport([C.HttpResponse(503, {}), C.HttpResponse(503, {})])
    client = C.AffectClient(transport=transport, max_attempts=1)

    with pytest.raises(C.AffectUnavailable):
        client.decide(None, EPISODE)
    with pytest.raises(C.AffectUnavailable):
        client.decide(None, EPISODE)

    assert len(transport.calls) == 2


# --------------------------------------------------------------------------- #
# 2. decider：CX-S 正常 → 远端结果
# --------------------------------------------------------------------------- #
def test_decider_uses_cxs_decision(monkeypatch):
    """CX-S 可用：方向/强度/knob/intent_id 取自 Decision，标 ``source=cxs``。"""
    _patch_channel(monkeypatch, _Channel())
    client = _RecordingClient(decision=_decision())

    result = _build_chapter_decider(client)({"chapter": {"chapter_id": "s1:c1"}})

    assert result["direction"] == "valence_pos"
    assert result["intensity"] == pytest.approx(0.42)
    assert result["knob"] == pytest.approx(0.33)
    assert result["intent_id"] == "intent-9"
    assert result["source"] == "cxs"
    assert result["degraded"] is False
    call = client.calls[0]
    assert call["state"] is None
    assert call["episode"] == EPISODE
    assert call["knob"] == pytest.approx(0.7)
    assert call["trace_id"] == "dreamtalk-chapter:s1:c1"


def test_decider_uses_real_client_over_http(monkeypatch):
    """真实 ``AffectClient`` + 传输替身：装配路径确实走 CX-S 判定端点。"""
    _patch_channel(monkeypatch, _Channel())
    transport = _Transport([C.HttpResponse(200, _decision(intensity=0.55))])
    client = C.AffectClient(transport=transport)

    result = _build_chapter_decider(client)({"chapter": {"chapter_id": "s2:c3"}})

    assert result["source"] == "cxs"
    assert result["intensity"] == pytest.approx(0.55)
    assert transport.calls[0]["url"].endswith("/v1/affect/decision")
    assert transport.calls[0]["payload"]["trace_id"] == "dreamtalk-chapter:s2:c3"


# --------------------------------------------------------------------------- #
# 3. decider：CX-S 不可用 → 本地降级并标 degraded
# --------------------------------------------------------------------------- #
def test_decider_falls_back_on_cxs_503(monkeypatch):
    """CX-S 503：回退 policy 标签口径，``source=fallback_local`` 且 ``degraded=True``。"""
    _patch_channel(monkeypatch, _Channel())
    client = C.AffectClient(
        transport=_Transport([C.HttpResponse(503, {})] * 2), max_attempts=2
    )

    result = _build_chapter_decider(client)({"chapter": {}})

    assert result["direction"] == "positive_high"
    assert result["intensity"] == pytest.approx(0.7)
    assert result["knob"] == pytest.approx(0.7)
    assert result["intent_id"] is None
    assert result["source"] == "fallback_local"
    assert result["degraded"] is True


def test_decider_falls_back_on_cxs_timeout(monkeypatch):
    """CX-S 超时：同上降级口径，且绝不把本地标签标成 ``cxs``。"""
    _patch_channel(monkeypatch, _Channel())
    client = _RecordingClient(error=C.AffectUnavailable("判定超时"))

    result = _build_chapter_decider(client)({"chapter": {"chapter_id": "s1:c1"}})

    assert result["source"] == "fallback_local"
    assert result["degraded"] is True
    assert result["direction"] == "positive_high"
    assert result["source"] != "cxs"


def test_decider_without_client_marks_unavailable(monkeypatch):
    """未装配客户端：本地标签 + ``source=unavailable``（不自称 CX-S 判定）。"""
    _patch_channel(monkeypatch, _Channel())

    result = _build_chapter_decider()({"chapter": {}})

    assert result["direction"] == "positive_high"
    assert result["intensity"] == pytest.approx(0.7)
    assert result["source"] == "unavailable"
    assert result["degraded"] is True


def test_decider_returns_none_without_episode(monkeypatch):
    """无 episode 证据：返回 ``None``（由 ChapterBinder 回退，不发判定请求）。"""
    _patch_channel(monkeypatch, _Channel(episode=None))
    client = _RecordingClient(decision=_decision())

    assert _build_chapter_decider(client)({"chapter": {}}) is None
    assert client.calls == []


def test_decider_rejects_cxs_decision_without_direction(monkeypatch):
    """CX-S 返回但没有方向：按"无判定"降级（不补造方向）。"""
    _patch_channel(monkeypatch, _Channel())
    client = _RecordingClient(decision=_decision(dir_id=None, emotion_word=None))

    result = _build_chapter_decider(client)({"chapter": {}})

    assert result["source"] == "fallback_local"
    assert result["degraded"] is True
    assert result["direction"] == "positive_high"
