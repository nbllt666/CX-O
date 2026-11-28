"""临时 OpenAI 兼容轮询代理：把 /v1/* 请求轮流分发到两个 vLLM 副本（双卡加压用）。

用法: python llm_lb.py  # 监听 8002，后端默认 8003/8004
"""

from __future__ import annotations

import itertools
import json
import os

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

BACKENDS = [u.strip() for u in os.getenv(
    "SIM_LLM_BACKENDS", "http://127.0.0.1:8003,http://127.0.0.1:8004").split(",") if u.strip()]
PORT = int(os.getenv("SIM_LLM_LB_PORT", "8002"))
MODEL = os.getenv("SIM_LLM_MODEL", "gemma4-e4b")

app = FastAPI()
_counter = itertools.count()
_client = httpx.AsyncClient(timeout=httpx.Timeout(900.0), limits=httpx.Limits(max_connections=256))
_pass_headers = {"content-type", "authorization", "accept"}


@app.get("/health")
async def health():
    return {"ok": True, "backends": BACKENDS}


@app.get("/v1/models")
async def models():
    """用真实后端的就绪状态回答，避免代理先于 vLLM 报健康。"""
    for base in BACKENDS:
        try:
            resp = await _client.get(f"{base}/v1/models", timeout=3.0)
            if resp.status_code < 500:
                return JSONResponse(resp.json(), status_code=resp.status_code)
        except Exception:
            continue
    return JSONResponse({"error": "no backend ready"}, status_code=503)


@app.api_route("/v1/{path:path}", methods=["GET", "POST", "DELETE"])
async def proxy(path: str, request: Request):
    body = await request.body()
    # 笔记本量模型上下文较小：把超出上下文的 max_tokens 钳到安全值，避免 400
    cap = int(os.getenv("SIM_LLM_MAX_TOKENS_CAP", "0"))
    if cap and body:
        try:
            payload = json.loads(body)
            if isinstance(payload.get("max_tokens"), int) and payload["max_tokens"] > cap:
                payload["max_tokens"] = cap
                body = json.dumps(payload).encode("utf-8")
        except (ValueError, AttributeError):
            pass
    idx = next(_counter) % len(BACKENDS)
    target = f"{BACKENDS[idx]}/v1/{path}"
    headers = {k: v for k, v in request.headers.items() if k.lower() in _pass_headers}
    upstream = _client.build_request(request.method, target, content=body, headers=headers)
    resp = await _client.send(upstream, stream=True)
    out_headers = {k: v for k, v in resp.headers.items() if k.lower() in ("content-type", "cache-control")}
    return StreamingResponse(resp.aiter_raw(), status_code=resp.status_code,
                             headers=out_headers, background=BackgroundTask(resp.aclose))


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
