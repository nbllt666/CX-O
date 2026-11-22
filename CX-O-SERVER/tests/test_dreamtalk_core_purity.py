"""DreamTalk 核心层纯度测试：核心不得依赖任何基础设施。

扫描范围：``server/autonomy/dreamtalk/core/**`` 与 ``server/autonomy/dreamtalk/ports.py``。
禁止导入 fastapi / uvicorn / httpx / sqlite3 / dotenv / os，禁止直接读环境变量，
也禁止反向依赖 CX-O 其他服务端模块（``server.*``）。

运行：python -m pytest tests/test_dreamtalk_core_purity.py -q
"""

from __future__ import annotations

import ast
from pathlib import Path

_SERVER_ROOT = Path(__file__).resolve().parents[1]
_PACKAGE_DIR = _SERVER_ROOT / "server" / "autonomy" / "dreamtalk"
_CORE_DIR = _PACKAGE_DIR / "core"

FORBIDDEN_MODULES = {"fastapi", "uvicorn", "httpx", "sqlite3", "dotenv", "os"}


def _core_files():
    """核心层待扫描文件：core 下全部 .py + 包根 ports.py。"""
    files = sorted(_CORE_DIR.glob("*.py"))
    files.append(_PACKAGE_DIR / "ports.py")
    return files


def _import_roots(path: Path):
    """提取文件内所有 import 的顶层模块名。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                yield node.module.split(".")[0]


def test_core_files_exist():
    """核心层文件齐全（errors / models / modes / filter / personas / dialogue / ports）。"""
    names = {path.name for path in _core_files()}
    expected = {
        "__init__.py",
        "errors.py",
        "models.py",
        "modes.py",
        "filter.py",
        "personas.py",
        "dialogue.py",
        "ports.py",
    }
    assert expected <= names, "缺少核心文件: {0}".format(expected - names)


def test_core_has_no_infrastructure_imports():
    """核心层与端口层不得导入基础设施依赖。"""
    for path in _core_files():
        roots = set(_import_roots(path))
        overlap = roots & FORBIDDEN_MODULES
        assert not overlap, "{0} 引入了基础设施依赖: {1}".format(path.name, overlap)


def test_core_does_not_read_environment():
    """核心层不得直接读取环境变量。"""
    for path in _core_files():
        source = path.read_text(encoding="utf-8")
        assert "os.environ" not in source, path.name
        assert "getenv(" not in source, path.name


def test_core_does_not_import_other_server_modules():
    """核心层只能依赖自身 core/ports，不得反向导入 CX-O 其他模块。"""
    for path in _core_files():
        roots = set(_import_roots(path))
        assert "server" not in roots, "{0} 反向依赖了 server.* 模块".format(path.name)
