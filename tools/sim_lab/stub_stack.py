"""沙盒推理桩服务：在无 GPU 模型的情况下模拟 LLM / Embedding / ASR / TTS 四个运行时。

端口约定（与 CX-O-SERVER/config.json 生产口径一致）：
- 8002  LLM（OpenAI 兼容 /v1/chat/completions，流式 + 非流式）
- 8101  Embedding（OpenAI 兼容 /v1/embeddings）
- 8005  ASR（WebSocket /ws/asr/stream + HTTP /api/v1/asr）
- 8094  TTS（OpenAI 兼容 /v1/audio/speech，PCM16 24k 流式）

设计要点：
- 延迟可注入（TTFT / 每 token / ASR partial 节奏 / TTS 首块），用于测量链路开销与抖动。
- LLM 是"确定性检索型"：若上下文中出现用户问题里的稀有代号，就复述该行，
  否则回答"记不清"。这样记忆召回率反映的是服务端检索/注入链路，而非模型智力。
- Embedding 用字符 n-gram 哈希，语义相近的中文句子向量也相近，支撑真实向量检索。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import random
import re
import struct
import threading
import time
from typing import Any, Dict, List, Optional

import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response, StreamingResponse

SIM_LLM_TTFT_MS = int(os.getenv("SIM_LLM_TTFT_MS", "110"))
SIM_LLM_TPOT_MS = int(os.getenv("SIM_LLM_TPOT_MS", "14"))
SIM_TTS_FIRST_MS = int(os.getenv("SIM_TTS_FIRST_MS", "170"))
SIM_TTS_CHUNK_MS = int(os.getenv("SIM_TTS_CHUNK_MS", "24"))
SIM_ASR_PARTIAL_MS = int(os.getenv("SIM_ASR_PARTIAL_MS", "220"))
SIM_ASR_FINAL_MS = int(os.getenv("SIM_ASR_FINAL_MS", "120"))
SAMPLE_RATE_TTS = 24000

STATS: Dict[str, Any] = {
    "llm_calls": 0,
    "llm_tokens": 0,
    "embed_calls": 0,
    "asr_utterances": 0,
    "tts_calls": 0,
    "tts_bytes": 0,
    "errors": [],
}


def _note_error(where: str, exc: Exception) -> None:
    STATS["errors"].append({"where": where, "error": f"{type(exc).__name__}: {exc}", "ts": time.time()})
    STATS["errors"] = STATS["errors"][-50:]


# --------------------------------------------------------------------------- #
# LLM
# --------------------------------------------------------------------------- #
app_llm = FastAPI()

RECALL_HINT = ("记得", "还记得", "之前说", "我说过", "我喜欢", "我叫", "生日", "代号", "是什么")


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        return "\n".join(parts)
    return ""


def _rare_tokens(text: str) -> List[str]:
    """抽取问题中的"稀有标识"：含数字/大写的代号，或 4 字以上的中文短语。"""
    found = re.findall(r"[A-Z]{1,4}[-_]?\d{2,}", text)
    found += re.findall(r"《[^》]{2,20}》", text)
    found += re.findall(r"[\u4e00-\u9fa5]{4,12}", text)
    return [t for t in found if len(t) >= 4][:8]


def _split_sentences(text: str) -> List[str]:
    return [s.strip() for s in re.split(r"[。！？\n；]", text) if s.strip()]


def _compose_reply(messages: List[Dict[str, Any]], body: Dict[str, Any]) -> str:
    system_text = "\n".join(_message_text(m.get("content")) for m in messages if m.get("role") == "system")
    user_text = ""
    for m in reversed(messages):
        if m.get("role") == "user":
            user_text = _message_text(m.get("content"))
            break

    lowered = (system_text + user_text).lower()
    if "json" in lowered and ("评分" in system_text or "判断" in system_text or "决策" in system_text):
        return (
            '{"interrupt": false, "should_interrupt": false, "is_interrupt": false, '
            '"importance": 3, "quality": 0.7, "score": 4, "reason": "sim-stub", '
            '"title": "沙盒回合", "mood": "平静", "action": "continue"}'
        )

    # 记忆召回：优先匹配问题里的稀有代号，命中即复述包含它的那句上下文
    wants_recall = any(k in user_text for k in RECALL_HINT)
    if wants_recall:
        tokens = _rare_tokens(user_text)
        for token in tokens:
            if token in system_text:
                for sentence in _split_sentences(system_text):
                    if token in sentence:
                        return f"记得的，{sentence}。"
        return "这个我确实记不清了，你能再提醒我一下吗？"

    if not user_text.strip():
        return "嗯，我在呢。"

    if "总结" in user_text or "摘要" in user_text:
        return "这段时间你和我聊了日常、心情和一些小计划，我都记下来了。"

    facts = [
        "嗯嗯，我在认真听，你说的这件事我记下了。",
        "好呀，那我陪你一起。今天也要开心一点。",
        "哈哈，听你这么说我也觉得很有意思，再多讲一点嘛。",
        "我知道啦，你放心，我会记得的。",
        "这样呀，那我把它放在心上，之后我们接着聊。",
    ]
    idx = int(hashlib.md5(user_text.encode("utf-8")).hexdigest()[:8], 16) % len(facts)
    return facts[idx]


def _chunk_text(text: str) -> List[str]:
    chunks: List[str] = []
    i = 0
    while i < len(text):
        step = 2 if i % 3 == 0 else 3
        chunks.append(text[i:i + step])
        i += step
    return chunks or [text]


@app_llm.get("/health")
async def llm_health():
    return {"status": "ok", "model": "sim-llm"}


@app_llm.get("/v1/models")
async def llm_models():
    return {"object": "list", "data": [{"id": "sim-llm", "object": "model", "owned_by": "sim"}]}


@app_llm.post("/v1/chat/completions")
async def llm_chat(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    messages = body.get("messages") or []
    stream = bool(body.get("stream"))
    reply = _compose_reply(messages, body)
    STATS["llm_calls"] += 1
    created = int(time.time())
    model = body.get("model", "sim-llm")

    if not stream:
        STATS["llm_tokens"] += len(reply)
        await asyncio.sleep(SIM_LLM_TTFT_MS / 1000.0)
        return JSONResponse({
            "id": f"chatcmpl-sim-{created}",
            "object": "chat.completion",
            "created": created,
            "model": model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": reply},
                "finish_reason": "stop",
            }],
            "usage": {
                "prompt_tokens": max(1, len(json.dumps(messages)) // 4),
                "completion_tokens": len(reply),
                "total_tokens": len(reply) + max(1, len(json.dumps(messages)) // 4),
            },
        })

    async def gen():
        await asyncio.sleep(SIM_LLM_TTFT_MS / 1000.0)
        for piece in _chunk_text(reply):
            STATS["llm_tokens"] += len(piece)
            payload = {
                "id": f"chatcmpl-sim-{created}",
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
            }
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
            await asyncio.sleep(SIM_LLM_TPOT_MS / 1000.0)
        payload = {
            "id": f"chatcmpl-sim-{created}",
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }
        yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


# --------------------------------------------------------------------------- #
# Embedding
# --------------------------------------------------------------------------- #
app_embed = FastAPI()
EMBED_DIM = 1024


def embed_text(text: str) -> List[float]:
    vec = [0.0] * EMBED_DIM
    cleaned = re.sub(r"\s+", "", text or "")
    if not cleaned:
        return vec
    for ch in cleaned:
        idx = int(hashlib.md5(ch.encode("utf-8")).hexdigest()[:8], 16) % EMBED_DIM
        vec[idx] += 1.0
    for i in range(len(cleaned) - 1):
        bg = cleaned[i:i + 2]
        idx = int(hashlib.md5(bg.encode("utf-8")).hexdigest()[:8], 16) % EMBED_DIM
        vec[idx] += 1.6
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


@app_embed.get("/health")
async def embed_health():
    return {"status": "ok", "dim": EMBED_DIM}


@app_embed.post("/v1/embeddings")
async def embeddings(request: Request):
    body = await request.json()
    raw = body.get("input", "")
    items = raw if isinstance(raw, list) else [raw]
    data = []
    for i, item in enumerate(items):
        data.append({"object": "embedding", "index": i, "embedding": embed_text(str(item))})
    STATS["embed_calls"] += 1
    return {
        "object": "list",
        "data": data,
        "model": body.get("model", "sim-embed"),
        "usage": {"prompt_tokens": sum(len(str(x)) for x in items), "total_tokens": sum(len(str(x)) for x in items)},
    }


# --------------------------------------------------------------------------- #
# ASR（容器协议：二进制 PCM 上行；JSON 下行）
# --------------------------------------------------------------------------- #
app_asr = FastAPI()
_script_queue: Optional[asyncio.Queue] = None


def _script_q() -> asyncio.Queue:
    global _script_queue
    if _script_queue is None:
        _script_queue = asyncio.Queue()
    return _script_queue


@app_asr.get("/health")
async def asr_health():
    return {"status": "ok", "scripts_pending": _script_q().qsize()}


@app_asr.post("/control/script")
async def asr_control_script(request: Request):
    """预置"这一句用户说了什么"；ASR 桩按真实音频时长推进 partial 文本。"""
    body = await request.json()
    text = str(body.get("text", ""))
    speaker = body.get("speaker_name")
    await _script_q().put({"text": text, "speaker_name": speaker})
    return {"status": "queued", "text": text}


@app_asr.post("/api/v1/asr")
async def asr_http(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    text = ""
    try:
        text = body.get("text") or (_script_q().get_nowait()["text"])
    except Exception:
        text = ""
    return {"text": text, "results": [{"text": text}], "language": "zh"}


@app_asr.websocket("/ws/asr/stream")
async def asr_ws(websocket: WebSocket):
    await websocket.accept()
    buffer_bytes = 0
    silent_bytes = 0
    script: Optional[Dict[str, Any]] = None
    partial_sent = 0
    last_partial_at = 0.0
    last_partial_len = 0

    async def next_script() -> Dict[str, Any]:
        return await _script_q().get()

    try:
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                break

            data = msg.get("bytes")
            if data:
                buffer_bytes += len(data)
                # 纯静音帧累计：超过 0.6s 视为一句话结束，自动收尾（对齐真实容器 VAD 行为）
                if all(b == 0 for b in data):
                    silent_bytes += len(data)
                else:
                    silent_bytes = 0
                if script is None:
                    try:
                        script = await asyncio.wait_for(next_script(), timeout=0.05)
                    except asyncio.TimeoutError:
                        script = None
                if script:
                    elapsed_ms = buffer_bytes / 32.0  # 16kHz * int16 = 32 B/ms
                    if elapsed_ms - last_partial_at >= SIM_ASR_PARTIAL_MS:
                        last_partial_at = elapsed_ms
                        text = script["text"]
                        ratio = min(0.9, max(0.15, elapsed_ms / 2600.0))
                        cut = max(1, int(len(text) * ratio))
                        if cut > last_partial_len:
                            last_partial_len = cut
                            partial_sent += 1
                            await websocket.send_json({"text": text[:cut], "is_final": False})
                    if silent_bytes > 19200 and partial_sent > 0:
                        await websocket.send_json({"text": script["text"], "is_final": True})
                        STATS["asr_utterances"] += 1
                        script = None
                        partial_sent = 0
                        last_partial_at = 0.0
                        last_partial_len = 0
                        buffer_bytes = 0
                        silent_bytes = 0
                continue

            text_msg = msg.get("text")
            if not text_msg:
                continue
            try:
                payload = json.loads(text_msg)
            except json.JSONDecodeError:
                continue
            if payload.get("action") == "final":
                if script is None:
                    try:
                        script = await asyncio.wait_for(next_script(), timeout=0.05)
                    except asyncio.TimeoutError:
                        script = None
                if script:
                    await asyncio.sleep(SIM_ASR_FINAL_MS / 1000.0)
                    if script.get("speaker_name"):
                        await websocket.send_json({
                            "type": "spk",
                            "speaker_id": script["speaker_name"],
                            "speaker_status": "ready",
                        })
                    await websocket.send_json({"text": script["text"], "is_final": True})
                    STATS["asr_utterances"] += 1
                script = None
                partial_sent = 0
                last_partial_at = 0.0
                last_partial_len = 0
                buffer_bytes = 0
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001
        _note_error("asr_ws", exc)


# --------------------------------------------------------------------------- #
# TTS
# --------------------------------------------------------------------------- #
app_tts = FastAPI()


def _wav_header(data_bytes: int, sample_rate: int = SAMPLE_RATE_TTS, channels: int = 1) -> bytes:
    byte_rate = sample_rate * channels * 2
    return (
        b"RIFF" + struct.pack("<I", 36 + data_bytes) + b"WAVEfmt " + struct.pack("<I", 16)
        + struct.pack("<HHIIHH", 1, channels, sample_rate, byte_rate, channels * 2, 16)
        + b"data" + struct.pack("<I", data_bytes)
    )


def _pcm_chunk(n_samples: int, freq: float, phase: float) -> bytes:
    out = bytearray()
    for i in range(n_samples):
        t = (phase + i) / SAMPLE_RATE_TTS
        env = min(1.0, (i + 1) / 240.0)
        val = int(3200 * env * math.sin(2 * math.pi * freq * t))
        out += struct.pack("<h", val)
    return bytes(out)


@app_tts.get("/health")
async def tts_health():
    return {"status": "ok"}


@app_tts.post("/v1/audio/speech")
async def tts_speech(request: Request):
    body = await request.json()
    text = str(body.get("input") or body.get("text") or "")
    fmt = str(body.get("response_format", "wav"))
    stream = bool(body.get("stream"))
    # 字长 -> 音频时长（约 90ms/字），限制单次最长 3s，模拟流式合成节奏
    total_ms = max(240, min(3000, int(len(text) * 90)))
    chunks = max(2, total_ms // 60)
    samples_per_chunk = int(SAMPLE_RATE_TTS * 0.06)
    STATS["tts_calls"] += 1

    def chunk_bytes(index: int) -> bytes:
        return _pcm_chunk(samples_per_chunk, 210 + (index % 5) * 12, index * samples_per_chunk)

    if not stream:
        pcm = b"".join(chunk_bytes(i) for i in range(chunks))
        STATS["tts_bytes"] += len(pcm)
        await asyncio.sleep((SIM_TTS_FIRST_MS + total_ms) / 1000.0)
        if fmt == "wav":
            return Response(content=_wav_header(len(pcm)) + pcm, media_type="audio/wav")
        return Response(content=pcm, media_type="application/octet-stream")

    async def gen():
        await asyncio.sleep(SIM_TTS_FIRST_MS / 1000.0)
        if fmt == "wav":
            yield _wav_header(samples_per_chunk * chunks)
        for i in range(chunks):
            data = chunk_bytes(i)
            STATS["tts_bytes"] += len(data)
            yield data
            await asyncio.sleep(SIM_TTS_CHUNK_MS / 1000.0)

    return StreamingResponse(gen(), media_type="audio/wav" if fmt == "wav" else "application/octet-stream")


# --------------------------------------------------------------------------- #
# 统一启动
# --------------------------------------------------------------------------- #
@app_llm.get("/__stub/stats")
@app_embed.get("/__stub/stats")
@app_asr.get("/__stub/stats")
@app_tts.get("/__stub/stats")
async def stub_stats():
    return STATS


def _serve(app: FastAPI, port: int) -> None:
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)


def start_all() -> List[threading.Thread]:
    """后台线程启动四个桩服务（同进程、各自事件循环）。"""
    targets = [(app_llm, 8002), (app_embed, 8101), (app_asr, 8005), (app_tts, 8094)]
    threads = []
    for app, port in targets:
        th = threading.Thread(target=_serve, args=(app, port), daemon=True, name=f"stub-{port}")
        th.start()
        threads.append(th)
    return threads


if __name__ == "__main__":
    for t in start_all():
        pass
    print("stub stack: 8002 llm / 8101 embed / 8005 asr / 8094 tts")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
