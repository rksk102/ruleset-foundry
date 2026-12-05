import asyncio
import logging
import os
import shutil
import sys
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import config_loader
import logger


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch):
    """测试不等待真实时间；需要观察退避的用例自行记录或推进替身时钟。"""
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    async def _async_sleep(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", _async_sleep)


@pytest.fixture(autouse=True)
def _isolate_config_loader(monkeypatch):
    monkeypatch.setattr(config_loader, "_CONFIG", None)
    monkeypatch.setattr(config_loader, "_CONFIG_FILE", Path("config.yaml"))


@pytest.fixture(autouse=True)
def _isolate_github_env(monkeypatch):
    """隔离 CI 运行标识与构建 SHA，避免依赖外部环境和本地 Git 状态。"""
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    monkeypatch.delenv("GITHUB_RUN_ATTEMPT", raising=False)
    monkeypatch.setenv("GITHUB_SHA", "a" * 40)


@pytest.fixture(autouse=True)
def _isolate_logger():
    log_dir = Path(__file__).resolve().parent.parent / ".tools" / "pytest-logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    previous = logger._LOG_FILE
    logger._LOG_FILE = log_dir / "run-test.log"
    yield
    for handler in logging.getLogger("mihomo-rules").handlers:
        handler.close()
    logging.getLogger("mihomo-rules").handlers.clear()
    logger._logger = None
    logger._log_file_handle = None
    logger._LOG_FILE = previous


@pytest.fixture
def work_dir():
    """供需要立即清理的测试使用；普通测试可使用仓库内 basetemp 下的 tmp_path。"""
    base = Path(__file__).resolve().parent.parent / ".tools" / "pytest-scratch"
    os.makedirs(base, exist_ok=True)
    path = base / uuid.uuid4().hex[:12]
    os.makedirs(path, exist_ok=True)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)
