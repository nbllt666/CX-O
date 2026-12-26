"""全双工 WS 探针单测：主动视觉帧可选探针（默认关闭零行为变化）。"""
from __future__ import annotations

import json
import queue
import threading
import wave
from typing import Any, Dict, List

from evalkit.config import EvalConfig, WSFullDuplexConfig
from evalkit.ws_probe import (
    DEFAULT_VISION_FRAME_DATA_URL,
    FullDuplexProbe,
    _vad_speech_start_info,
    build_vision_frame_message,
)


def _write_wav(path: Any, seconds: float = 0.2, rate: int = 16000) -> None:
    frames = int(rate * seconds)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * frames)


class _FakeWs:
    """run_turn 注入用同步 WS 替身：init 立即应答；首帧 audio 后模拟服务端下发事件。"""

    def __init__(self, utterance_seq: int = 7):
        self._inbox: "queue.Queue[str]" = queue.Queue()
        self.sent: List[Dict[str, Any]] = []
        self.closed = False
        self._seq = utterance_seq
        self._audio_seen = 0
        self._lock = threading.Lock()

    def send(self, raw: str) -> None:
        msg = json.loads(raw)
        data = msg.get("data")
        data = data if isinstance(data, dict) else {}
        with self._lock:
            self.sent.append(msg)
            audio = "audio" in data
            first_audio = audio and self._audio_seen == 0
            if audio:
                self._audio_seen += 1
        if data.get("init"):
            self._inbox.put(
                json.dumps({"action": "voice.dual_stream", "data": {"status": "initialized"}})
            )
        elif first_audio:
            self._inbox.put(
                json.dumps(
                    {
                        "type": "vad_status",
                        "data": {"status": "speech_start", "utterance_seq": self._seq},
                    }
                )
            )
            self._inbox.put(
                json.dumps(
                    {"action": "voice.partial", "data": {"text": "hello", "is_final": True}}
                )
            )
            self._inbox.put(
                json.dumps(
                    {
                        "type": "stream",
                        "action": "voice.tts_chunk",
                        "data": {"audio_data": "AAAA", "text_segment": "hi"},
                    }
                )
            )
            self._inbox.put(
                json.dumps(
                    {
                        "type": "stream",
                        "action": "voice.tts_chunk",
                        "is_final": True,
                        "data": {"text_segment": "hi"},
                    }
                )
            )

    def recv(self, timeout: Any = None) -> str:
        try:
            return self._inbox.get(timeout=timeout)
        except queue.Empty as exc:
            raise TimeoutError("no message") from exc

    def close(self) -> None:
        self.closed = True


def _vision_cfg(wav_path: Any, send_vision_frame: bool) -> EvalConfig:
    return EvalConfig.model_validate(
        {
            "latency": {
                "ws_full_duplex": {
                    "utterance_wav": str(wav_path),
                    "frame_ms": 30,
                    "turn_timeout_seconds": 0.4,
                    "real_time_pacing": False,
                    "send_vision_frame": send_vision_frame,
                }
            }
        }
    )


def test_send_vision_frame_defaults_false():
    assert WSFullDuplexConfig().send_vision_frame is False
    assert EvalConfig().latency.ws_full_duplex.send_vision_frame is False


def test_vad_speech_start_info_variants():
    assert _vad_speech_start_info(
        {"type": "vad_status", "data": {"status": "speech_start", "utterance_seq": 7}}
    ) == {"utterance_seq": 7}
    assert _vad_speech_start_info(
        {"type": "vad_status", "data": {"status": "speech_start"}}
    ) == {}
    assert (
        _vad_speech_start_info(
            {"type": "vad_status", "data": json.dumps({"status": "speech_start", "utterance_seq": 3})}
        )
        == {"utterance_seq": 3}
    )
    assert _vad_speech_start_info({"type": "vad_status", "data": {"status": "speech_end"}}) is None
    assert (
        _vad_speech_start_info({"action": "voice.partial", "data": {"status": "speech_start"}})
        is None
    )


def test_build_vision_frame_message_shape():
    msg = build_vision_frame_message("rid-1", utterance_seq=5, ts=123.5)
    assert msg == {
        "request_id": "rid-1",
        "action": "voice.dual_stream",
        "data": {
            "vision_frame": {
                "utterance_seq": 5,
                "source": "screen",
                "image": DEFAULT_VISION_FRAME_DATA_URL,
                "ts": 123.5,
            }
        },
    }
    assert DEFAULT_VISION_FRAME_DATA_URL.startswith("data:image/jpeg;base64,")

    no_seq = build_vision_frame_message("rid-2", ts=1.0)
    frame = no_seq["data"]["vision_frame"]
    assert "utterance_seq" not in frame
    assert frame["source"] == "screen"
    assert frame["image"].startswith("data:image/jpeg;base64,")
    assert frame["ts"] == 1.0


def test_probe_default_send_vision_frame_false_sends_no_vision_frame(tmp_path):
    wav = tmp_path / "u.wav"
    _write_wav(wav)
    cfg = _vision_cfg(wav, send_vision_frame=False)
    fake = _FakeWs()
    probe = FullDuplexProbe(cfg, connect_factory=lambda url: fake)

    turn = probe.run_turn("agent-1", 0)

    assert turn["error"] is None
    vision_msgs = [
        m for m in fake.sent if isinstance(m.get("data"), dict) and "vision_frame" in m["data"]
    ]
    assert vision_msgs == []
    # 既有 init + audio 发送保持不变
    assert any((m.get("data") or {}).get("init") for m in fake.sent)
    assert any("audio" in (m.get("data") or {}) for m in fake.sent)


def test_probe_send_vision_frame_true_sends_frame_after_speech_start(tmp_path):
    wav = tmp_path / "u.wav"
    _write_wav(wav)
    cfg = _vision_cfg(wav, send_vision_frame=True)
    fake = _FakeWs(utterance_seq=7)
    probe = FullDuplexProbe(cfg, connect_factory=lambda url: fake)

    turn = probe.run_turn("agent-1", 0)

    assert turn["error"] is None
    vision_msgs = [
        m for m in fake.sent if isinstance(m.get("data"), dict) and "vision_frame" in m["data"]
    ]
    assert len(vision_msgs) == 1
    msg = vision_msgs[0]
    assert msg["action"] == "voice.dual_stream"
    assert isinstance(msg.get("request_id"), str) and msg["request_id"]
    assert "audio" not in msg["data"]
    frame = msg["data"]["vision_frame"]
    assert frame["utterance_seq"] == 7
    assert frame["source"] == "screen"
    assert frame["image"] == DEFAULT_VISION_FRAME_DATA_URL
    assert isinstance(frame["ts"], float)
    # 既有指标口径不受影响：仍记录既有事件
    assert "asr_first_partial" in turn["timings"]
    assert "tts_first_audio" in turn["timings"]
    assert turn["timeout"] is False
