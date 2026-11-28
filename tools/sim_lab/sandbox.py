"""CX-O 长期使用沙盒：隔离数据 + 可控推理桩 + 一键起停。

用法（在 c:\\CX-O 下执行，使用项目自带 py311 解释器）：
    .\\py311\\Scripts\\python.exe tools\\sim_lab\\sandbox.py start     # 备份数据、改写配置、起桩与后端
    .\\py311\\Scripts\\python.exe tools\\sim_lab\\sandbox.py stop      # 停后端并还原数据/配置
    .\\py311\\Scripts\\python.exe tools\\sim_lab\\sandbox.py status
    .\\py311\\Scripts\\python.exe tools\\sim_lab\\sandbox.py run       # start -> 全量模拟 -> stop

沙盒语义：
- 数据隔离：启动前把 CX-O-SERVER/data 与 config.json 备份到 tools/sim_lab/.runtime/backup，
  退出时原样还原，模拟产生的记忆/会话不会留在生产数据里。
- 推理隔离：LLM/Embedding/ASR/TTS 全部走本机桩（8002/8101/8005/8094），
  延迟可注入，用于测量链路自身开销与稳定性。
- 向量库：复用本机 Docker 的 Weaviate（8090/50061，collection 前缀 SimMemory 隔离）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parents[2]
SERVER_DIR = ROOT / "CX-O-SERVER"
SIM_DIR = Path(__file__).resolve().parent
RUNTIME = SIM_DIR / ".runtime"
BACKUP = RUNTIME / "backup"
CONFIG = SERVER_DIR / "config.json"
DATA = SERVER_DIR / "data"
ADMIN_KEY = os.getenv("SIM_ADMIN_KEY", "sim-admin-key-0001")
REAL = os.getenv("SIM_REAL") == "1"
BACKEND_PORT = 8000
PID_FILE = RUNTIME / "backend.pid"
META_FILE = RUNTIME / "sandbox.json"


def _http(method: str, url: str, body: Any = None, timeout: float = 5.0, headers: Dict[str, str] | None = None):
    data = None
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    if body is not None:
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        return resp.status, (json.loads(raw.decode("utf-8")) if raw[:1] in (b"{", b"[") else raw)


def _wait_http(url: str, timeout: float = 180.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            status, _ = _http("GET", url, timeout=2.0)
            if status < 500:
                return True
        except Exception:
            pass
        time.sleep(1.0)
    return False


def _backup() -> None:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    if BACKUP.exists():
        return
    BACKUP.mkdir(parents=True)
    shutil.copytree(DATA, BACKUP / "data")
    shutil.copy2(CONFIG, BACKUP / "config.json")
    print(f"[sandbox] 已备份 data({sum(1 for _ in (DATA).rglob('*'))} 项) 与 config.json -> {BACKUP}")


def _restore() -> None:
    if not BACKUP.exists():
        print("[sandbox] 无备份，跳过还原")
        return
    if DATA.exists():
        shutil.rmtree(DATA)
    shutil.copytree(BACKUP / "data", DATA)
    shutil.copy2(BACKUP / "config.json", CONFIG)
    print("[sandbox] 已还原生产 data 与 config.json")


def _sandbox_config(base: Dict[str, Any]) -> Dict[str, Any]:
    cfg = json.loads(json.dumps(base))
    mem = cfg.setdefault("memory", {})
    if not REAL:
        cfg.setdefault("llm", {})
        cfg["llm"].update({"provider": "vllm", "host": "http://127.0.0.1:8002", "model": "sim-llm",
                           "max_tokens": 2048, "stream": True, "api_key": None})
        models = cfg.setdefault("models", {})
        for key in ("main", "summary", "memory", "dream"):
            models[key] = {"provider": "vllm", "host": "http://127.0.0.1:8002", "port": 8000,
                           "model": "sim-llm", "temperature": 0.7, "max_tokens": 2048,
                           "timeout": 60, "top_p": None, "api_key": None}
        models["defaults"] = {"summary": "main", "memory": "main", "dream": "main"}

        mem.update({
            "vector_enabled": True,
            "vector_backend": "weaviate",
            "embedding_provider": "vllm",
            "embedding_model": "sim-embed",
            "embedding_api_base": "http://127.0.0.1:8101",
            "embedding_api_key": None,
            "decay_enabled": True,
            "batch_interval": 3600,
        })
        mem.setdefault("weaviate", {}).update({"host": "127.0.0.1", "port": 8090, "grpc_port": 50061,
                                               "embedded": False, "vector_size": 1024,
                                               "schema_class": "SimMemory", "api_key": None})

        cfg.setdefault("asr", {}).update({
            "mode": "remote",
            "device": "cpu",
            "remote_url": "http://127.0.0.1:8005",
            "ws_url": "ws://127.0.0.1:8005/ws/asr/stream",
            "voiceprint_enabled": True,
            "spk_sim_threshold": 0.65,
        })
        cfg.setdefault("services", {}).setdefault("asr", {})["url"] = "http://127.0.0.1:8005"
        cfg["services"].setdefault("tts", {})["url"] = "http://127.0.0.1:8094"
        cfg.setdefault("tts", {}).update({"mode": "remote", "device": "cpu", "remote_url": "http://127.0.0.1:8094"})
        qwen = cfg.setdefault("qwen3_tts", {})
        qwen["enabled"] = True
        qwen["runtime"] = "cosyvoice"
        qwen.setdefault("cosyvoice", {}).update({"base_url": "http://127.0.0.1:8094",
                                                  "model": "sim-cosyvoice", "timeout_seconds": 60.0,
                                                  "sample_rate": 24000})
        qwen.setdefault("default", {}).update({"voice": "vivian", "language": "", "output_format": "pcm", "speed": 1.0})
    else:
        # 真实服务模式：沿用生产 LLM/ASR/TTS 配置，只把向量库固定到沙盒 Weaviate
        mem.setdefault("weaviate", {}).update({"host": "127.0.0.1", "port": 8090, "grpc_port": 50061,
                                               "embedded": False})

    cfg.setdefault("admin", {}).update({"enabled": True, "bind": "127.0.0.1", "rate_limit_per_sec": 50.0})
    cfg.setdefault("cluster", {})["enabled"] = False
    cfg.setdefault("acp", {}).setdefault("discovery", {})["enabled"] = False
    cfg.setdefault("cxfc", {}).update({"enabled": True, "discovery_enabled": False, "auto_connect_on_startup": False})
    cfg["mcp_servers"] = []
    cfg.setdefault("graph", {}).update({"enabled": True})
    cfg["graph"].setdefault("weaviate", {})["url"] = "http://127.0.0.1:8090"
    cfg.setdefault("autonomy", {}).update({"enabled": True, "auto_start": False})
    cfg.setdefault("dream", {}).update({"enabled": True})
    cfg.setdefault("meeting", {})["enabled"] = True
    cfg.setdefault("system", {})["log_level"] = "INFO"
    limits = cfg.setdefault("limits", {}).setdefault("memory", {})
    limits["inject_memories_count"] = 8
    limits["min_score_threshold"] = 0.1
    return cfg


def _start_stubs() -> None:
    sys.path.insert(0, str(SIM_DIR))
    import stub_stack  # noqa: WPS433

    stub_stack.start_all()
    for url in ("http://127.0.0.1:8002/health", "http://127.0.0.1:8101/health",
                "http://127.0.0.1:8005/health", "http://127.0.0.1:8094/health"):
        if not _wait_http(url, timeout=30):
            raise RuntimeError(f"桩服务未就绪: {url}")
    print("[sandbox] 推理桩已就绪: llm 8002 / embed 8101 / asr 8005 / tts 8094")


def _wait_real_services() -> None:
    checks = [
        ("LLM(vLLM)", "http://127.0.0.1:8002/v1/models", 240),
        ("Embedding", "http://127.0.0.1:8101/v1/models", 180),
        ("ASR", "http://127.0.0.1:8005/health", 120),
        ("TTS(CosyVoice)", "http://127.0.0.1:8094/health", 180),
        ("Weaviate", "http://127.0.0.1:8090/v1/.well-known/ready", 90),
    ]
    for name, url, timeout in checks:
        if not _wait_http(url, timeout=timeout):
            raise RuntimeError(f"真实服务未就绪: {name} {url}")
        print(f"[sandbox] 真实服务就绪: {name}")


def _reset_weaviate() -> None:
    """清空沙盒向量库集合，避免上一轮残留与还原后的 SQL 数据错配。"""
    try:
        status, schema = _http("GET", "http://127.0.0.1:8090/v1/schema", timeout=10)
        classes = [c.get("class") for c in (schema or {}).get("classes", []) if c.get("class")]
        for name in classes:
            req = urllib.request.Request(f"http://127.0.0.1:8090/v1/schema/{name}", method="DELETE")
            urllib.request.urlopen(req, timeout=15).read()
        print(f"[sandbox] 已清理 Weaviate 集合: {classes or '无'}")
    except Exception as exc:  # noqa: BLE001
        print(f"[sandbox] 警告：清理 Weaviate 失败（{exc}）")


def _start_backend() -> subprocess.Popen:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    log_path = RUNTIME / "backend.log"
    env = os.environ.copy()
    env["ADMIN_API_KEY"] = ADMIN_KEY
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    # 真实推理栈会占用大量提交内存，限制 BLAS/OMP 线程可显著降低后端进程的常驻分配
    env.setdefault("OPENBLAS_NUM_THREADS", "4")
    env.setdefault("OMP_NUM_THREADS", "4")
    env.setdefault("MKL_NUM_THREADS", "4")
    env.setdefault("NUMEXPR_NUM_THREADS", "4")
    log = open(log_path, "ab", buffering=0)
    proc = subprocess.Popen(
        [str(ROOT / "py311" / "Scripts" / "python.exe"), "-m", "uvicorn", "server.main:app",
         "--host", "127.0.0.1", "--port", str(BACKEND_PORT), "--log-level", "info"],
        cwd=str(SERVER_DIR), env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    PID_FILE.write_text(str(proc.pid), encoding="utf-8")
    print(f"[sandbox] 后端启动 pid={proc.pid} 日志={log_path}")
    if not _wait_http(f"http://127.0.0.1:{BACKEND_PORT}/health", timeout=360):
        tail = ""
        if log_path.exists():
            tail = "\n".join(log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-40:])
        raise RuntimeError(f"后端未在 360s 内就绪\n{tail}")
    print("[sandbox] 后端 /health 就绪")
    return proc


def _stop_backend() -> None:
    if PID_FILE.exists():
        try:
            pid = int(PID_FILE.read_text(encoding="utf-8").strip())
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
            print(f"[sandbox] 已停止后端 pid={pid}")
        except Exception as exc:  # noqa: BLE001
            print(f"[sandbox] 停止后端失败: {exc}")
        PID_FILE.unlink(missing_ok=True)


def _seed_weaviate_check() -> None:
    try:
        status, _ = _http("GET", "http://127.0.0.1:8090/v1/.well-known/ready", timeout=3)
        print(f"[sandbox] Weaviate ready={status == 200}")
    except Exception as exc:  # noqa: BLE001
        print(f"[sandbox] 警告：Weaviate 不可用（{exc}），记忆将退化为 SQLite 路径")


def start(with_backend: bool = True) -> None:
    _backup()
    (RUNTIME / "backend.log").unlink(missing_ok=True)
    base = json.loads((BACKUP / "config.json").read_text(encoding="utf-8"))
    CONFIG.write_text(json.dumps(_sandbox_config(base), ensure_ascii=False, indent=4), encoding="utf-8")
    META_FILE.write_text(json.dumps({"started_at": time.time(), "admin_key": ADMIN_KEY, "real": REAL}),
                         encoding="utf-8")
    _seed_weaviate_check()
    if REAL:
        _wait_real_services()
        _reset_weaviate()
    else:
        _start_stubs()
    if with_backend:
        _start_backend()


def stop() -> None:
    _stop_backend()
    _restore()


def status() -> None:
    rows = {}
    for name, url in (("stub-llm", "http://127.0.0.1:8002/health"),
                      ("stub-embed", "http://127.0.0.1:8101/health"),
                      ("stub-asr", "http://127.0.0.1:8005/health"),
                      ("stub-tts", "http://127.0.0.1:8094/health"),
                      ("weaviate", "http://127.0.0.1:8090/v1/.well-known/ready"),
                      ("backend", f"http://127.0.0.1:{BACKEND_PORT}/health")):
        try:
            st, _ = _http("GET", url, timeout=2)
            rows[name] = st
        except Exception:
            rows[name] = None
    print(json.dumps(rows, indent=2, ensure_ascii=False))


def run() -> None:
    start()
    try:
        from sim_user import run_decay_scenario, run_scenario, run_voice_check  # noqa: WPS433

        profile = os.getenv("SIM_PROFILE")
        if profile == "decay":
            asyncio.run(run_decay_scenario())
        elif profile == "voice":
            asyncio.run(run_voice_check(int(os.getenv("SIM_VOICE_TURNS", "10"))))
        else:
            asyncio.run(run_scenario())
    finally:
        stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="CX-O 沙盒")
    parser.add_argument("cmd", choices=["start", "stop", "status", "run", "serve", "start-backend-only"])
    args = parser.parse_args()
    if args.cmd == "start":
        start()
    elif args.cmd == "serve":
        start()
        print("[sandbox] serve 模式：Ctrl+C 结束（结束后请手动执行 stop 还原数据）")
        try:
            while True:
                time.sleep(5)
        except KeyboardInterrupt:
            pass
    elif args.cmd == "start-backend-only":
        start(with_backend=True)
    elif args.cmd == "stop":
        stop()
    elif args.cmd == "status":
        status()
    elif args.cmd == "run":
        run()


if __name__ == "__main__":
    main()
