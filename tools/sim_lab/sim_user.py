"""模拟真实用户长期使用：文本对话 + 全双工语音 + 记忆写入/召回 + 时间加速 + 功能巡检。

产物：tools/sim_lab/.runtime/metrics.json（逐回合指标）与 summary 打印。
"""

from __future__ import annotations

import asyncio
import array
import base64
import hashlib
import json
import os
import random
import statistics
import struct
import subprocess
import time
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import websockets
from websockets.exceptions import ConnectionClosedError

BASE = "http://127.0.0.1:8000"
WS_BASE = "ws://127.0.0.1:8000"
ADMIN_KEY = os.getenv("SIM_ADMIN_KEY", "sim-admin-key-0001")
SIM_DIR = Path(__file__).resolve().parent
RUNTIME = SIM_DIR / ".runtime"
METRICS_PATH = RUNTIME / "metrics.json"

PROFILE = os.getenv("SIM_PROFILE", "long")
REAL = os.getenv("SIM_REAL") == "1"
DAYS = int(os.getenv("SIM_DAYS", "30" if PROFILE != "smoke" else "2"))
TURNS_PER_DAY = int(os.getenv("SIM_TURNS_PER_DAY", "3"))
VOICE_PER_DAY = int(os.getenv("SIM_VOICE_PER_DAY", "1"))
AGENT_ID = "default"

FACTS = [
    {"code": "CAT-7301", "text": "我养的猫叫布丁，最喜欢趴在窗台上晒太阳（档案号 CAT-7301）", "importance": 5,
     "keywords": ["布丁"]},
    {"code": "TEA-2245", "text": "我最喜欢的饮品是桂花乌龙，不加糖（档案号 TEA-2245）", "importance": 3,
     "keywords": ["桂花", "乌龙"]},
    {"code": "BADM-5512", "text": "我每周三晚上去打羽毛球，通常打到九点（档案号 BADM-5512）", "importance": 3,
     "keywords": ["羽毛球"]},
    {"code": "BDAY-0714", "text": "我的生日是 7 月 14 日，希望那天能收到手写卡片（档案号 BDAY-0714）", "importance": 5,
     "permanent": True, "keywords": ["7月14", "七月十四", "7 月 14"]},
    {"code": "PROJ-9910", "text": "我正在做一个叫星轨回廊的独立项目，主要写剧情和美术（档案号 PROJ-9910）", "importance": 4,
     "keywords": ["星轨回廊"]},
    {"code": "ALLR-3311", "text": "我对花生严重过敏，点外卖一定要备注（档案号 ALLR-3311）", "importance": 5,
     "keywords": ["花生", "过敏"]},
]

CHITCHAT = [
    "今天有点累，陪我聊两句吧。",
    "外面在下雨，你那边听起来怎么样？",
    "我刚看完一部番，结局有点意难平。",
    "晚上想吃点热的，有什么推荐吗？",
    "今天写代码卡了很久，终于跑通了。",
    "你最近在忙什么呀？",
    "我有点睡不着，说点轻松的吧。",
    "周末想出去走走，帮我随便聊聊目的地。",
]


def _pcm_speech(seconds: float = 2.4, sample_rate: int = 16000) -> List[bytes]:
    """合成"像人说话"的 PCM 帧（浊音基频 + 包络 + 轻微噪声），按 256ms 分帧。"""
    total = int(sample_rate * seconds)
    samples = []
    rnd = random.Random(42)
    for i in range(total):
        t = i / sample_rate
        env = 0.5 + 0.5 * abs((i % 3200) / 1600.0 - 1.0)
        voiced = 0.45 * env * __import__("math").sin(2 * 3.1415926 * 190 * t)
        harmonic = 0.18 * env * __import__("math").sin(2 * 3.1415926 * 380 * t)
        noise = 0.01 * (rnd.random() - 0.5)
        samples.append(int(max(-1.0, min(1.0, voiced + harmonic + noise)) * 12000))
    frame_len = 4096
    frames = []
    for start in range(0, len(samples), frame_len):
        chunk = samples[start:start + frame_len]
        frames.append(struct.pack("<%dh" % len(chunk), *chunk))
    return frames


def _pcm_silence(seconds: float = 1.28, sample_rate: int = 16000) -> List[bytes]:
    frame_len = 4096
    frames = []
    total = int(sample_rate * seconds)
    for start in range(0, total, frame_len):
        n = min(frame_len, total - start)
        frames.append(struct.pack("<%dh" % n, *([0] * n)))
    return frames


class Http:
    def __init__(self) -> None:
        self.client = httpx.AsyncClient(
            base_url=BASE, timeout=httpx.Timeout(180.0),
            headers={"x-api-key": ADMIN_KEY, "Content-Type": "application/json"},
            trust_env=False,
        )

    async def get(self, path: str, **kw):
        return await self.client.get(path, **kw)

    async def post(self, path: str, body: Any = None, **kw):
        return await self.client.post(path, json=body, **kw)

    async def close(self):
        await self.client.aclose()


def _pct(values: List[float], p: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 1)


async def chat_text(http: Http, text: str) -> Dict[str, Any]:
    t0 = time.perf_counter()
    resp = await http.post("/api/chat", {"message": text, "agent_id": AGENT_ID})
    elapsed = (time.perf_counter() - t0) * 1000
    data = resp.json() if resp.status_code == 200 else {}
    return {"ok": resp.status_code == 200, "status": resp.status_code,
            "latency_ms": round(elapsed, 1), "reply": data.get("response", "")[:400]}


async def chat_stream_ttft(http: Http, text: str) -> Dict[str, Any]:
    t0 = time.perf_counter()
    first = None
    full = ""
    async with http.client.stream("POST", "/api/chat/stream", json={"message": text, "agent_id": AGENT_ID}) as resp:
        async for line in resp.aiter_lines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("data:"):
                line = line[5:].strip()
            if line == "[DONE]":
                break
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if payload.get("type") == "content" and payload.get("content"):
                if first is None:
                    first = (time.perf_counter() - t0) * 1000
                full += payload.get("content", "")
    return {"ttft_ms": round(first or 0, 1),
            "total_ms": round((time.perf_counter() - t0) * 1000, 1),
            "reply": full[:80]}


async def _synth_user_audio(http: Http, text: str) -> List[bytes]:
    """真实服务模式：用系统中文语音（SAPI）合成用户这句话，再当作"麦克风"喂回去。"""
    RUNTIME.mkdir(parents=True, exist_ok=True)
    key = hashlib.md5(text.encode("utf-8")).hexdigest()[:10]
    path = RUNTIME / f"utt_{key}.wav"
    if not path.exists():
        txt = RUNTIME / f"utt_{key}.txt"
        txt.write_text(text, encoding="utf-8")
        script = (
            "Add-Type -AssemblyName System.Speech; "
            "$s=New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            "try { $s.SelectVoice('Microsoft Huihui Desktop') } catch {}; "
            "$fmt=New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000,"
            "[System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,"
            "[System.Speech.AudioFormat.AudioChannel]::Mono); "
            f"$s.SetOutputToWaveFile('{path}',$fmt); "
            f"$t=Get-Content -Raw -Encoding UTF8 '{txt}'; $s.Speak($t); $s.Dispose()"
        )
        subprocess.run(["powershell", "-NoProfile", "-Command", script],
                       capture_output=True, timeout=60)
        if not path.exists():
            raise RuntimeError("SAPI 合成失败")

    with wave.open(str(path), "rb") as wf:
        rate = wf.getframerate()
        channels = wf.getnchannels()
        raw = wf.readframes(wf.getnframes())
    samples = array.array("h")
    samples.frombytes(raw)
    if channels > 1:
        samples = samples[::channels]
    if rate != 16000 and samples:
        ratio = rate / 16000.0
        out = array.array("h")
        for i in range(int(len(samples) / ratio)):
            pos = i * ratio
            i0 = int(pos)
            frac = pos - i0
            nxt = samples[i0 + 1] if i0 + 1 < len(samples) else samples[i0]
            out.append(int(samples[i0] * (1 - frac) + nxt * frac))
        samples = out
    frame_len = 4096
    frames = []
    for start in range(0, len(samples), frame_len):
        chunk = samples[start:start + frame_len]
        frames.append(struct.pack("<%dh" % len(chunk), *chunk))
    return frames


async def voice_turn(ws, http: Http, text: str, speaker: Optional[str] = None) -> Dict[str, Any]:
    if REAL:
        frames = await _synth_user_audio(http, text)
    else:
        await http.post("http://127.0.0.1:8005/control/script",
                        {"text": text, "speaker_name": speaker})
        frames = _pcm_speech(2.6)
    req_id = f"sim-{int(time.time() * 1000)}"
    await ws.send(json.dumps({
        "type": "request", "request_id": req_id, "action": "voice.dual_stream",
        "data": {"init": True, "agent_id": AGENT_ID},
    }))

    # init 之后先清空上一轮残留消息，避免把旧 partial 计入本轮首包
    while True:
        try:
            await asyncio.wait_for(ws.recv(), timeout=0.15)
        except asyncio.TimeoutError:
            break

    out: Dict[str, Any] = {"partials": 0, "has_tts": False, "tts_bytes": 0}
    marks: Dict[str, float] = {}
    state = {"last": time.perf_counter(), "stop": False, "done": False}

    async def reader() -> None:
        while not state["stop"]:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=0.4)
            except asyncio.TimeoutError:
                continue
            except Exception:
                return
            now = time.perf_counter()
            state["last"] = now
            if isinstance(raw, (bytes, bytearray)):
                if "tts" not in marks:
                    marks["tts"] = now
                out["tts_bytes"] += len(raw)
                out["has_tts"] = True
                continue
            try:
                msg = json.loads(raw)
            except (TypeError, json.JSONDecodeError):
                continue
            mtype = msg.get("type") or ""
            data = msg.get("data") or {}
            if mtype == "voice.partial":
                out["partials"] += 1
                if "partial" not in marks:
                    marks["partial"] = now
                out["final_text"] = data.get("text", "")
            elif mtype == "voice.prefill_started":
                if "prefill" not in marks:
                    marks["prefill"] = now
            elif mtype == "voice.speaker":
                out["speaker"] = data.get("speaker_name") or data.get("speaker_id")
            elif mtype == "stream":
                audio = data.get("audio_data") or data.get("audio") or ""
                if audio:
                    if "tts" not in marks:
                        marks["tts"] = now
                    out["tts_bytes"] += int(len(audio) * 3 / 4)
                    out["has_tts"] = True
                if data.get("is_final") or msg.get("is_final"):
                    state["done"] = True
            elif mtype == "response":
                out["reply"] = (data.get("content") or data.get("text") or "")[:80]
            elif mtype == "error":
                out["error"] = str(msg.get("error"))[:120]

    task = asyncio.create_task(reader())

    t_speech_start = time.perf_counter()
    for frame in frames:
        await ws.send(json.dumps({
            "type": "request", "request_id": req_id, "action": "voice.dual_stream",
            "data": {"audio": base64.b64encode(frame).decode("ascii")},
        }))
        await asyncio.sleep(0.26)
    t_speech_end = time.perf_counter()

    # 尾部静音：让服务端 VAD 自然判定 speech_end（真实用户说完话也会留一点静音）
    for index, frame in enumerate(_pcm_silence(1.3)):
        await ws.send(json.dumps({
            "type": "request", "request_id": req_id, "action": "voice.dual_stream",
            "data": {"audio": base64.b64encode(frame).decode("ascii")},
        }))
        await asyncio.sleep(0.26)
        if "tts" in marks and index >= 1:
            break

    deadline = time.perf_counter() + 40
    while time.perf_counter() < deadline:
        await asyncio.sleep(0.1)
        if state["done"]:
            break
        if "tts" in marks and time.perf_counter() - state["last"] > 3.0:
            break
        if "partial" not in marks and time.perf_counter() - t_speech_end > 10:
            break
        if "tts" not in marks and time.perf_counter() - t_speech_end > 22:
            break
        if marks and time.perf_counter() - state["last"] > 15:
            break

    state["stop"] = True
    try:
        await asyncio.wait_for(task, timeout=2)
    except asyncio.TimeoutError:
        task.cancel()

    out.update({
        "partial_ms": round((marks["partial"] - t_speech_start) * 1000, 1) if "partial" in marks else None,
        "prefill_ms": round((marks["prefill"] - t_speech_start) * 1000, 1) if "prefill" in marks else None,
        "tts_ms_from_speech": round((marks["tts"] - t_speech_start) * 1000, 1) if "tts" in marks else None,
        "tts_ms_from_end": round((marks["tts"] - t_speech_end) * 1000, 1) if "tts" in marks else None,
        "speech_ms": round((t_speech_end - t_speech_start) * 1000, 1),
    })
    return out


async def seed_facts(http: Http, day: int) -> List[int]:
    ids = []
    for fact in FACTS:
        body = {
            "content": fact["text"],
            "type": "long_term",
            "importance": fact["importance"],
            "tags": ["sim", "seed", fact["code"].lower()],
            "agent_id": AGENT_ID,
            "permanent": bool(fact.get("permanent")),
        }
        resp = await http.post("/api/memories", body)
        if resp.status_code == 200:
            ids.append(resp.json().get("memory_id"))
    return ids


async def probe_recall(http: Http, code: str, day: int) -> Dict[str, Any]:
    """召回探针：问题里带稀有代号，回答命中代号或该事实的关键词都算召回。"""
    fact = next((f for f in FACTS if f["code"] == code), None)
    keywords = (fact or {}).get("keywords", [])
    question = f"你还记得档案号 {code} 记录的是什么吗？"
    result = await chat_text(http, question)
    reply = result.get("reply", "")
    recalled = code in reply or any(k and k in reply for k in keywords)
    return {"day": day, "code": code, "recalled": recalled,
            "latency_ms": result["latency_ms"], "reply": reply}


async def advance_time(http: Http, days: int) -> Dict[str, Any]:
    out = {}
    resp = await http.post("/api/memories/eval/time-travel",
                           {"agent_id": AGENT_ID, "shift_days": days, "tags": ["sim"]})
    out["time_travel"] = resp.status_code
    resp2 = await http.post("/api/memories/sync-decay")
    out["sync_decay"] = resp2.status_code
    return out


async def snapshot(http: Http) -> Dict[str, Any]:
    snap: Dict[str, Any] = {}
    for name, path in (("memory_stats", f"/api/memories/stats?workspace_id={AGENT_ID}"),
                       ("decay_stats", f"/api/memories/decay-stats?workspace_id={AGENT_ID}"),
                       ("voice_latency", "/api/stats/voice-latency")):
        try:
            resp = await http.get(path)
            snap[name] = resp.json() if resp.status_code == 200 else {"status": resp.status_code}
        except Exception as exc:  # noqa: BLE001
            snap[name] = {"error": str(exc)}
    return snap


async def feature_sweep(http: Http) -> List[Dict[str, Any]]:
    """巡检主要功能面；404 记为缺失端点，不视为失败。"""
    checks: List[Dict[str, Any]] = []
    gets = [
        ("stats", "/api/stats"), ("voice_latency", "/api/stats/voice-latency"),
        ("interrupt_stats", "/api/stats/interrupt"), ("agents", "/api/agents"),
        ("agent_default", "/api/agents/default"), ("memory_stats", "/api/memories/stats"),
        ("memory_permanent", "/api/memories/permanent"), ("decay_stats", "/api/memories/decay-stats"),
        ("memory_agents", "/api/memories/agents"), ("knowledge_health", "/api/knowledge/health"),
        ("knowledge_items", "/api/knowledge/items"), ("autonomy_status", "/api/autonomy/status"),
        ("autonomy_config", "/api/autonomy/config"), ("dream_status", "/api/dream/status"),
        ("dream_config", "/api/dream/config"), ("vector_status", "/api/vector/status"),
        ("vector_stats", "/api/vector/stats"), ("vector_config", "/api/vector/config"),
        ("tools", "/api/tools"), ("tools_stats", "/api/tools/stats"),
        ("tools_plugins", "/api/tools/plugins"), ("mcp_servers", "/api/tools/mcp/servers"),
        ("acp_stats", "/api/acp/stats"), ("acp_connections", "/api/acp/connections"),
        ("cluster_state", "/api/cluster/state"), ("graph_stats", "/api/graph/stats"),
        ("ref_audio_list", "/api/ref-audio-assets"), ("ref_audio_current", "/api/ref-audio-assets/current"),
        ("knowledge_documents", "/api/knowledge/documents"),
    ]
    for name, path in gets:
        try:
            resp = await http.get(path)
            checks.append({"name": name, "path": path, "status": resp.status_code,
                           "ok": resp.status_code < 400, "missing": resp.status_code == 404})
        except Exception as exc:  # noqa: BLE001
            checks.append({"name": name, "path": path, "error": str(exc), "ok": False})

    # Agent 全生命周期
    try:
        resp = await http.post("/api/agents", {"name": f"沙盒角色{int(time.time()) % 1000}",
                                               "description": "sim", "system_prompt": "你是沙盒角色。"})
        ok = resp.status_code == 200
        agent_id = resp.json().get("id") or resp.json().get("agent_id")
        checks.append({"name": "agent_create", "status": resp.status_code, "ok": ok, "id": agent_id})
        if agent_id:
            g = await http.get(f"/api/agents/{agent_id}")
            checks.append({"name": "agent_get", "status": g.status_code, "ok": g.status_code == 200})
            u = await http.client.put(f"/api/agents/{agent_id}", json={"description": "sim-updated"})
            checks.append({"name": "agent_update", "status": u.status_code, "ok": u.status_code < 400})
            d = await http.client.delete(f"/api/agents/{agent_id}")
            checks.append({"name": "agent_delete", "status": d.status_code, "ok": d.status_code < 400})
    except Exception as exc:  # noqa: BLE001
        checks.append({"name": "agent_lifecycle", "error": str(exc), "ok": False})

    # 记忆写入 / 搜索 / 3D 召回
    try:
        resp = await http.post("/api/memories", {"content": "沙盒功能巡检：周末去看了花火大会（档案号 SHOW-8080）",
                                                 "importance": 3, "tags": ["sim", "sweep"], "agent_id": AGENT_ID})
        checks.append({"name": "memory_create", "status": resp.status_code, "ok": resp.status_code == 200})
        s = await http.post("/api/memories/search", {"query": "花火大会", "limit": 5, "agent_id": AGENT_ID})
        hits = s.json().get("memories", []) if s.status_code == 200 else []
        checks.append({"name": "memory_search", "status": s.status_code, "ok": s.status_code == 200,
                       "hits": len(hits)})
        d3 = await http.post("/api/memories/3d", {"query": "花火大会", "limit": 5, "agent_id": AGENT_ID})
        checks.append({"name": "memory_3d", "status": d3.status_code, "ok": d3.status_code == 200})
    except Exception as exc:  # noqa: BLE001
        checks.append({"name": "memory_flow", "error": str(exc), "ok": False})

    # 知识库写入 / 检索
    try:
        resp = await http.post("/api/knowledge/entries", {
            "agent_id": AGENT_ID, "title": "沙盒经验：语音链路排查",
            "content": "当首包延迟升高时，先看 ASR partial 节奏，再看 TTS 首块，最后看 LLM 首 token。",
            "tags": ["sim", "latency"], "importance": 4})
        checks.append({"name": "knowledge_entry", "status": resp.status_code, "ok": resp.status_code == 200})
        srch = await http.post("/api/knowledge/search", {"agent_id": AGENT_ID, "query": "首包延迟怎么排查", "top_k": 5})
        checks.append({"name": "knowledge_search", "status": srch.status_code, "ok": srch.status_code == 200,
                       "hits": len(srch.json().get("hits", [])) if srch.status_code == 200 else 0})
    except Exception as exc:  # noqa: BLE001
        checks.append({"name": "knowledge_flow", "error": str(exc), "ok": False})

    # 直连 TTS 流式合成（验证首块延迟）
    try:
        t0 = time.perf_counter()
        first = None
        total_bytes = 0
        async with http.client.stream("POST", "/api/tts/synthesize-stream",
                                      json={"text": "今天也要开开心心的呀。"}) as resp:
            async for chunk in resp.aiter_bytes():
                if chunk and first is None:
                    first = (time.perf_counter() - t0) * 1000
                total_bytes += len(chunk)
        checks.append({"name": "tts_stream", "status": resp.status_code, "ok": resp.status_code < 400,
                       "first_chunk_ms": round(first or 0, 1), "bytes": total_bytes})
    except Exception as exc:  # noqa: BLE001
        checks.append({"name": "tts_stream", "error": str(exc), "ok": False})

    # 自主系统启停 + 梦话服务健康
    try:
        a1 = await http.post("/api/autonomy/control", {"action": "enable"})
        a2 = await http.post("/api/autonomy/control", {"action": "disable"})
        checks.append({"name": "autonomy_control", "status": [a1.status_code, a2.status_code],
                       "ok": a1.status_code < 400 and a2.status_code < 400})
        dt = await http.get("/api/dreamtalk/health")
        checks.append({"name": "dreamtalk_health", "status": dt.status_code,
                       "ok": dt.status_code < 400, "body": dt.text[:120]})
    except Exception as exc:  # noqa: BLE001
        checks.append({"name": "autonomy_dreamtalk", "error": str(exc), "ok": False})

    return checks


def _rss_mb(pid: int) -> Optional[float]:
    try:
        import psutil  # type: ignore

        root = psutil.Process(pid)
        procs = [root] + root.children(recursive=True)
        return round(sum(p.memory_info().rss for p in procs if p.is_running()) / 1024 / 1024, 1)
    except Exception:
        return None


async def burst_test(http: Http, clients: int = 0, per_client: int = 0) -> Dict[str, Any]:
    """并发压力：多个"用户"同时说话，观察延迟与失败率（规模可由 env 覆盖）。"""
    clients = clients or int(os.getenv("SIM_BURST_CLIENTS", "5"))
    per_client = per_client or int(os.getenv("SIM_BURST_PER_CLIENT", "8"))
    async def one(client_id: int) -> List[Dict[str, Any]]:
        rows = []
        for i in range(per_client):
            rows.append(await chat_text(http, f"并发测试 {client_id}-{i}：今天有点忙，陪我随便说两句。"))
        return rows

    started = time.perf_counter()
    results = await asyncio.gather(*[one(i) for i in range(clients)], return_exceptions=True)
    wall = time.perf_counter() - started
    flat: List[Dict[str, Any]] = []
    errors = 0
    for item in results:
        if isinstance(item, Exception):
            errors += 1
            continue
        flat.extend(item)
    lat = [r["latency_ms"] for r in flat if r.get("ok")]
    return {"clients": clients, "requests": clients * per_client,
            "wall_s": round(wall, 1), "errors": errors + sum(1 for r in flat if not r.get("ok")),
            "p50": _pct(lat, 50), "p95": _pct(lat, 95), "p100": _pct(lat, 100),
            "qps": round(len(lat) / wall, 2) if wall else 0}


async def memory_scale_test(http: Http, count: int = 0, queries: int = 0) -> Dict[str, Any]:
    """记忆规模：批量写入后测检索延迟与命中（规模可由 env 覆盖）。"""
    count = count or int(os.getenv("SIM_SCALE_COUNT", "200"))
    queries = queries or int(os.getenv("SIM_SCALE_QUERIES", "20"))
    started = time.perf_counter()
    sem = asyncio.Semaphore(10)

    async def write(idx: int) -> bool:
        async with sem:
            resp = await http.post("/api/memories", {
                "content": f"规模测试记忆 {idx}：编号 SCALE-{1000 + idx}，用于验证大批量检索性能。",
                "importance": (idx % 5) + 1, "tags": ["sim", "scale"], "agent_id": AGENT_ID,
            })
            return resp.status_code == 200

    write_ok = sum(1 for r in await asyncio.gather(*[write(i) for i in range(count)]) if r)
    write_s = time.perf_counter() - started

    lat: List[float] = []
    hits: List[int] = []
    for i in range(queries):
        code = 1000 + (i * 7) % count
        t0 = time.perf_counter()
        resp = await http.post("/api/memories/search",
                               {"query": f"SCALE-{code}", "limit": 5, "agent_id": AGENT_ID})
        lat.append((time.perf_counter() - t0) * 1000)
        if resp.status_code == 200:
            hits.append(len(resp.json().get("memories", [])))
    return {"written": write_ok, "write_s": round(write_s, 1),
            "search_p50": _pct(lat, 50), "search_p95": _pct(lat, 95),
            "avg_hits": round(sum(hits) / len(hits), 1) if hits else 0}


async def restart_and_verify(http: Http) -> Dict[str, Any]:
    """真实用户场景：关掉应用再打开，检查记忆是否还在、链路是否恢复。"""
    import sandbox as sb  # noqa: WPS433

    result: Dict[str, Any] = {}
    sb._stop_backend()
    await asyncio.sleep(3)
    started = time.perf_counter()
    sb._start_backend()
    result["restart_seconds"] = round(time.perf_counter() - started, 1)
    health = await http.get("/health")
    result["health"] = health.status_code
    result["probes"] = [await probe_recall(http, fact["code"], -1) for fact in FACTS]
    ws_url = f"{WS_BASE}/api/ws/{AGENT_ID}?token={ADMIN_KEY}"
    async with websockets.connect(ws_url, origin="http://localhost:3100",
                                  max_size=8 * 1024 * 1024, ping_interval=None, open_timeout=30) as ws:
        result["voice"] = await voice_turn(ws, http, "重启之后你还记得我吗？")
    return result


async def run_scenario() -> Dict[str, Any]:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    http = Http()
    metrics: Dict[str, Any] = {
        "profile": PROFILE, "days": DAYS, "started_at": time.time(), "real": REAL,
        "text_turns": [], "voice_turns": [], "probes": [], "timeline": [],
        "features": [], "snapshots": {}, "stability": {},
    }
    pid = int((RUNTIME / "backend.pid").read_text(encoding="utf-8").strip())

    try:
        health = await http.get("/health")
        print(f"[sim] 后端 health={health.status_code}")
        metrics["stability"]["rss_start_mb"] = _rss_mb(pid)

        global AGENT_ID
        created = await http.post("/api/agents", {
            "name": f"沙盒用户{int(time.time()) % 10000}",
            "description": "长期使用模拟专用角色（跑完即删）",
            "system_prompt": "你是 CX-O，一位温柔、细心、说话自然的 AI 伙伴，会用中文口语回应，并记得用户说过的事。",
            "use_memory": True,
            "use_tools": True,
        })
        if created.status_code == 200:
            payload = created.json()
            agent_block = payload.get("agent") if isinstance(payload.get("agent"), dict) else payload
            AGENT_ID = agent_block.get("id") or payload.get("id") or AGENT_ID
        metrics["agent_id"] = AGENT_ID
        print(f"[sim] 使用隔离角色 agent_id={AGENT_ID} (create={created.status_code})")

        seeded = await seed_facts(http, 0)
        print(f"[sim] 已种入 {len(seeded)} 条长期记忆")

        ws_url = f"{WS_BASE}/api/ws/{AGENT_ID}?token={ADMIN_KEY}"
        ws = await websockets.connect(ws_url, origin="http://localhost:3100",
                                      max_size=8 * 1024 * 1024, ping_interval=None, open_timeout=30)
        try:
            for day in range(1, DAYS + 1):
                day_row: Dict[str, Any] = {"day": day, "events": []}

                # 白天：文本闲聊 + 流式首 token
                for idx in range(TURNS_PER_DAY):
                    text = random.choice(CHITCHAT)
                    row = await chat_text(http, text)
                    metrics["text_turns"].append({"day": day, **row})
                    if idx == 0:
                        srow = await chat_stream_ttft(http, text)
                        metrics["text_turns"][-1]["stream_ttft_ms"] = srow["ttft_ms"]
                    await asyncio.sleep(0.2)

                # 傍晚：全双工语音（第 1 天带说话人标签，验证声纹旁路）
                for voice_idx in range(VOICE_PER_DAY):
                    utter = random.choice(CHITCHAT)
                    try:
                        vrow = await voice_turn(ws, http, utter,
                                                speaker="小明" if (day == 1 and voice_idx == 0) else None)
                    except (websockets.ConnectionClosed, ConnectionClosedError):
                        print(f"[sim] day {day:02d} WebSocket 断开，重连后重试")
                        try:
                            await ws.close()
                        except Exception:
                            pass
                        ws = await websockets.connect(ws_url, origin="http://localhost:3100",
                                                      max_size=8 * 1024 * 1024,
                                                      ping_interval=None, open_timeout=30)
                        vrow = await voice_turn(ws, http, utter)
                    metrics["voice_turns"].append({"day": day, "text": utter, **vrow})
                    day_row["events"].append({"voice": vrow.get("tts_ms_from_speech")})

                # 夜间：召回探针（全部 6 条事实）
                for fact in FACTS:
                    probe = await probe_recall(http, fact["code"], day)
                    metrics["probes"].append(probe)

                # 时间加速 +1 天（仅 sim 标签记忆）
                adv = await advance_time(http, 1)
                day_row["advance"] = adv

                # 每周一次"梦话"会话（梦境整理 + 醒来记忆）
                if day % 7 == 0:
                    try:
                        ds = await http.post(f"/api/dreamtalk/sessions?agent_id={AGENT_ID}", {"mode": "auto"})
                        day_row["dreamtalk"] = ds.status_code
                        if ds.status_code == 200:
                            sid = ds.json().get("session_id") or ds.json().get("id")
                            if sid:
                                await http.post(f"/api/dreamtalk/sessions/{sid}/message?agent_id={AGENT_ID}",
                                                {"message": "今晚想梦见白天的那些小事。"})
                                rec = await http.get(f"/api/dreamtalk/sessions/{sid}/recall?agent_id={AGENT_ID}")
                                day_row["dreamtalk_recall"] = rec.status_code
                    except Exception as exc:  # noqa: BLE001
                        day_row["dreamtalk"] = f"error:{exc}"

                if day % 7 == 0 or day == DAYS:
                    metrics["snapshots"][f"day{day}"] = await snapshot(http)
                    metrics["stability"][f"rss_day{day}_mb"] = _rss_mb(pid)

                metrics["timeline"].append(day_row)
                recalled = sum(1 for p in metrics["probes"] if p["day"] == day and p["recalled"])
                print(f"[sim] day {day:02d} 召回 {recalled}/{len(FACTS)} 文本P50="
                      f"{_pct([t['latency_ms'] for t in metrics['text_turns'] if t['day'] == day], 50)}ms")
        finally:
            try:
                await ws.close()
            except Exception:
                pass

        # 并发压力 + 记忆规模
        try:
            metrics["burst"] = await burst_test(http)
            print(f"[sim] 并发: {metrics['burst']}")
        except Exception as exc:  # noqa: BLE001
            metrics["burst"] = {"error": str(exc)}
        try:
            metrics["scale"] = await memory_scale_test(http)
            print(f"[sim] 记忆规模: {metrics['scale']}")
        except Exception as exc:  # noqa: BLE001
            metrics["scale"] = {"error": str(exc)}

        # 重启后持久化验证（真实用户关掉再打开）
        try:
            metrics["restart"] = await restart_and_verify(http)
            pid = int((RUNTIME / "backend.pid").read_text(encoding="utf-8").strip())
            print(f"[sim] 重启验证: {sum(1 for p in metrics['restart']['probes'] if p['recalled'])}/6 记忆保留, "
                  f"启动 {metrics['restart']['restart_seconds']}s")
        except Exception as exc:  # noqa: BLE001
            metrics["restart"] = {"error": str(exc)}
            print(f"[sim] 重启验证失败: {exc}")

        # 功能巡检
        metrics["features"] = await feature_sweep(http)
        try:
            stats_resp = await http.get("/api/stats")
            metrics["stability"]["total_messages"] = stats_resp.json().get("data", {}).get("total_messages")
        except Exception:
            pass
        metrics["snapshots"]["final"] = await snapshot(http)
        metrics["stability"]["rss_end_mb"] = _rss_mb(pid)

        log_path = RUNTIME / "backend.log"
        if log_path.exists():
            text = log_path.read_text(encoding="utf-8", errors="replace")
            metrics["stability"]["log_errors"] = text.count(" - ERROR - ")
            metrics["stability"]["log_warnings"] = text.count(" - WARNING - ")
            metrics["stability"]["log_lines"] = text.count("\n")

    finally:
        if AGENT_ID != "default":
            try:
                await http.client.delete(f"/api/agents/{AGENT_ID}")
            except Exception:
                pass
        await http.close()

    # 汇总
    text_lat = [t["latency_ms"] for t in metrics["text_turns"] if t.get("ok")]
    voice_tts = [v["tts_ms_from_speech"] for v in metrics["voice_turns"] if v.get("tts_ms_from_speech")]
    partial = [v["partial_ms"] for v in metrics["voice_turns"] if v.get("partial_ms")]
    probes = metrics["probes"]
    summary = {
        "text_p50": _pct(text_lat, 50), "text_p95": _pct(text_lat, 95),
        "voice_partial_p50": _pct(partial, 50), "voice_first_tts_p50": _pct(voice_tts, 50),
        "voice_first_tts_p95": _pct(voice_tts, 95),
        "recall_rate": round(sum(1 for p in probes if p["recalled"]) / max(1, len(probes)), 3),
        "voice_turns": len(metrics["voice_turns"]),
        "text_turns": len(text_lat),
        "features_ok": sum(1 for f in metrics["features"] if f.get("ok")),
        "features_total": len(metrics["features"]),
    }
    metrics["summary"] = summary
    METRICS_PATH.write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")
    print("[sim] 汇总:", json.dumps(summary, ensure_ascii=False))
    print(f"[sim] 明细已写入 {METRICS_PATH}")
    return metrics


DECAY_FACTS = [
    ("我的工位在 12 楼靠窗，编号 D-1201", 1, False),
    ("上周借给同事一支黑色钢笔，编号 P-3302", 1, False),
    ("楼下的便利店周二关东煮半价，编号 C-4403", 2, False),
    ("我下载了一个叫「云雀」的番茄钟，编号 Y-5504", 2, False),
    ("同事姓周，负责后端接口，编号 Z-6605", 3, False),
    ("我常去的自习室在图书馆四层，编号 L-7706", 3, False),
    ("我最近在追的番叫《夏夜列车》，编号 A-8807", 4, False),
    ("我养的多肉叫团子，编号 S-9908", 4, False),
    ("我对芒果过敏，编号 M-1010", 5, False),
    ("妈妈的生日是 3 月 2 日，编号 B-2020", 5, True),
    ("我的常用邮箱前缀是 hoshino，编号 E-3030", 4, False),
    ("我在学吉他，目前会弹《小星星》，编号 G-4040", 2, False),
]


async def run_decay_scenario() -> Dict[str, Any]:
    """长周期记忆劣化：12 条不同重要度事实，时间跳跃 180 天，逐点测召回。"""
    RUNTIME.mkdir(parents=True, exist_ok=True)
    http = Http()
    global AGENT_ID
    out: Dict[str, Any] = {"profile": "decay", "checkpoints": [], "started_at": time.time()}
    try:
        created = await http.post("/api/agents", {
            "name": f"沙盒劣化{int(time.time()) % 10000}",
            "description": "记忆劣化专用角色（跑完即删）",
            "system_prompt": "你是 CX-O，回答要简短、口语化。",
            "use_memory": True,
        })
        if created.status_code == 200:
            payload = created.json()
            block = payload.get("agent") if isinstance(payload.get("agent"), dict) else payload
            AGENT_ID = block.get("id") or AGENT_ID
        out["agent_id"] = AGENT_ID

        for text, importance, permanent in DECAY_FACTS:
            await http.post("/api/memories", {
                "content": text, "type": "long_term", "importance": importance,
                "tags": ["sim", "decay"], "agent_id": AGENT_ID, "permanent": permanent,
            })

        plan = [0, 7, 30, 60, 90, 180]
        elapsed = 0
        for target in plan:
            step = target - elapsed
            if step > 0:
                await advance_time(http, step)
                elapsed = target
            rows = []
            for text, importance, permanent in DECAY_FACTS:
                code = text.split("编号 ")[-1]
                probe = await probe_recall(http, code, target)
                rows.append({"code": code, "importance": importance, "permanent": permanent,
                             "recalled": probe["recalled"]})
            stats = await http.get("/api/memories/decay-stats")
            out["checkpoints"].append({
                "day": target, "rows": rows,
                "recalled": sum(1 for r in rows if r["recalled"]),
                "decay_stats": stats.json().get("statistics", {}) if stats.status_code == 200 else {},
            })
            print(f"[decay] day {target:3d} 召回 {sum(1 for r in rows if r['recalled'])}/{len(rows)}")
    finally:
        if AGENT_ID != "default":
            try:
                await http.client.delete(f"/api/agents/{AGENT_ID}")
            except Exception:
                pass
        await http.close()
    (RUNTIME / "metrics_decay.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


async def run_voice_check(turns: int = 10) -> Dict[str, Any]:
    """纯语音链路复测：连续 N 轮全双工对话，输出首包/首 TTS 分布。"""
    http = Http()
    global AGENT_ID
    out: Dict[str, Any] = {"profile": "voice", "turns": [], "started_at": time.time()}
    try:
        created = await http.post("/api/agents", {
            "name": f"沙盒语音{int(time.time()) % 10000}",
            "description": "语音链路复测角色（跑完即删）",
            "system_prompt": "你是 CX-O，回答简短、口语化。",
            "use_memory": True,
        })
        if created.status_code == 200:
            payload = created.json()
            block = payload.get("agent") if isinstance(payload.get("agent"), dict) else payload
            AGENT_ID = block.get("id") or AGENT_ID
        out["agent_id"] = AGENT_ID
        out["text_stream"] = []
        for _ in range(5):
            row = await chat_stream_ttft(http, random.choice(CHITCHAT))
            out["text_stream"].append(row)
            print(f"[voice] 文本流式 ttft={row['ttft_ms']}ms total={row['total_ms']}ms")
            await asyncio.sleep(0.2)
        ws_url = f"{WS_BASE}/api/ws/{AGENT_ID}?token={ADMIN_KEY}"
        async with websockets.connect(ws_url, origin="http://localhost:3100",
                                      max_size=8 * 1024 * 1024, ping_interval=None, open_timeout=30) as ws:
            for i in range(turns):
                utter = random.choice(CHITCHAT)
                row = await voice_turn(ws, http, utter, speaker="小明" if i == 0 else None)
                out["turns"].append({"i": i, **row})
                print(f"[voice] {i+1:02d} partial={row.get('partial_ms')} tts={row.get('tts_ms_from_speech')} "
                      f"tts_from_end={row.get('tts_ms_from_end')} bytes={row.get('tts_bytes')}")
                await asyncio.sleep(0.4)
    finally:
        if AGENT_ID != "default":
            try:
                await http.client.delete(f"/api/agents/{AGENT_ID}")
            except Exception:
                pass
        await http.close()
    (RUNTIME / "metrics_voice.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


if __name__ == "__main__":
    if PROFILE == "decay":
        asyncio.run(run_decay_scenario())
    elif PROFILE == "voice":
        asyncio.run(run_voice_check(int(os.getenv("SIM_VOICE_TURNS", "10"))))
    else:
        asyncio.run(run_scenario())
