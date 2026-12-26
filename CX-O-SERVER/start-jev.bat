@echo off
chcp 65001 > nul
cd /d "%~dp0"

echo ========================================
echo CX-O 类 JEV 判定服务启动脚本（Qwen3-0.6B）
echo ========================================
echo 服务地址: http://127.0.0.1:8010
echo 首次加载模型约 20-40 秒（含 CUDA Graph 三桶捕获约 2-3 秒）
echo 就绪判断: 先发一条判定触发加载，再 GET http://127.0.0.1:8010/health 返回 loaded=true
echo 运维自检: python tools\jev_selfcheck.py --samples 2 --long-check --json
echo ========================================

REM 解释器选择优先级：含 torch+CUDA 且依赖齐全的解释器 > 仅含依赖的 CPU 回退
REM 注意：cmd 的 PATH 中 python 可能指向无 torch 的 Anaconda，故显式探测常见 CUDA Python 安装路径
set "PY_EXE="
for %%P in (python "C:\Python314\python.exe" "C:\Python312\python.exe" "..\py311\Scripts\python.exe") do (
    if not defined PY_EXE (
        "%%~P" -c "import torch, transformers, fastapi, uvicorn; raise SystemExit(0 if torch.cuda.is_available() else 1)" >nul 2>&1
        if not errorlevel 1 set "PY_EXE=%%~P"
    )
)
if not defined PY_EXE (
    for %%P in (python "C:\Python314\python.exe" "C:\Python312\python.exe" "..\py311\Scripts\python.exe") do (
        if not defined PY_EXE (
            "%%~P" -c "import torch, transformers, fastapi, uvicorn" >nul 2>&1
            if not errorlevel 1 set "PY_EXE=%%~P"
        )
    )
)
if not defined PY_EXE (
    echo [错误] 未找到同时安装 torch/transformers/fastapi/uvicorn 的 Python 解释器。
    echo        请确认系统 Python 或 ..\py311 虚拟环境依赖完整（GPU 推理需安装 CUDA 版 torch）。
    pause
    exit /b 1
)

echo 使用解释器: %PY_EXE%
"%PY_EXE%" -m server.services.interrupt_jev_server --host 127.0.0.1 --port 8010

pause
