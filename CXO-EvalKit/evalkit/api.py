"""CXO-EvalKit FastAPI 应用。"""
from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field

from evalkit import __version__
from evalkit.config import EvalConfig, load_config
from evalkit.report import read_report, write_report
from evalkit.runner import start_run
from evalkit.store import TERMINAL_STATUSES, EvalStore
from evalkit.suites import list_suites

logger = logging.getLogger(__name__)

# 启动恢复写入的 error 摘要：run 由 daemon 线程执行，进程退出后线程消失，状态需人工/启动兜底回收
_RESTART_ERROR = "服务重启：run 执行被中断（启动恢复将残留 running 状态置为 error）"


class RunRequest(BaseModel):
    """POST /api/v1/runs 请求体。"""

    suite: str
    config_overrides: Dict[str, Any] = Field(default_factory=dict)


def _recover_interrupted_runs(store: EvalStore) -> None:
    """启动恢复：把上个进程遗留的 running run 置为 error 终态并写入 error 摘要。

    run 由 daemon 线程执行，进程崩溃/重启后线程消失但库里仍是 running，前端会一直轮询且
    无法拉取报告。此处统一回收为 error，使前端能拿到终态。异常仅告警，不阻断启动。
    """
    db_path = os.path.join(store.data_dir, "evalkit.db")
    try:
        conn = sqlite3.connect(db_path, timeout=5)
        try:
            with conn:
                cursor = conn.execute(
                    "UPDATE runs SET status = 'error', finished_at = ?, error = ? "
                    "WHERE status = 'running'",
                    (datetime.now(timezone.utc).isoformat(), _RESTART_ERROR),
                )
            if cursor.rowcount:
                logger.warning("启动恢复：%d 个遗留 running run 已置为 error", cursor.rowcount)
        finally:
            conn.close()
    except Exception as exc:  # 恢复失败不得阻断启动
        logger.warning("启动恢复失败，遗留 running run 未回收: %s", exc)


def create_app(config: Optional[EvalConfig] = None) -> FastAPI:
    """应用工厂，便于测试注入隔离配置。config 为 None 时走 load_config 默认链。"""
    cfg = config if config is not None else load_config(None)
    store = EvalStore(cfg.data_dir)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        """启动时回收上个进程遗留的 running run（无终态会导致前端一直转圈）。"""
        _recover_interrupted_runs(store)
        yield

    app = FastAPI(title="CXO-EvalKit", version=__version__, lifespan=lifespan)

    @app.get("/api/v1/health")
    def health() -> Dict[str, Any]:
        return {"status": "ok", "version": __version__, "suites": list_suites()}

    @app.get("/api/v1/suites")
    def suites() -> Dict[str, Any]:
        return {"suites": list_suites()}

    @app.post("/api/v1/runs", status_code=202)
    def create_run(req: RunRequest) -> Dict[str, Any]:
        try:
            run_id = start_run(store, req.suite, req.config_overrides, base_config=cfg)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"run_id": run_id}

    @app.get("/api/v1/runs")
    def runs() -> Dict[str, Any]:
        return {"runs": store.list_runs()}

    @app.get("/api/v1/runs/{run_id}")
    def run_detail(run_id: str) -> Dict[str, Any]:
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"run 不存在: {run_id}")
        return run

    @app.get("/api/v1/runs/{run_id}/report")
    def run_report(run_id: str) -> Response:
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"run 不存在: {run_id}")
        content = read_report(cfg.data_dir, run_id)
        if content is None and run.get("status") in TERMINAL_STATUSES:
            # 报告"到达终态即可拉取"：终态 run 报告缺失时现生成；生成失败回退 404
            try:
                write_report(cfg, run_id)
                content = read_report(cfg.data_dir, run_id)
            except Exception:
                content = None
        if content is None:
            raise HTTPException(status_code=404, detail=f"report.md 尚未生成: {run_id}")
        return Response(content=content, media_type="text/markdown; charset=utf-8")

    return app


# uvicorn evalkit.api:app 入口（默认配置链：config.json → 纯默认值）
app = create_app()
