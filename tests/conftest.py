import os
import sys
from pathlib import Path

os.environ.setdefault("DEEPSEEK_API_KEY", "test-key-not-real")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from fastapi.testclient import TestClient

import app as app_module


@pytest.fixture(autouse=True)
def reset_state(monkeypatch):
    app_module.JOBS.clear()
    app_module.CLIENT_TASK_JOBS.clear()
    app_module.CLIENT_TASK_LOCKS.clear()
    monkeypatch.setattr(app_module, "RETRY_BACKOFF_SECONDS", (0, 0, 0, 0))
    # Tests mock ASR; a stray proxy env would break httpx client creation.
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(var, raising=False)
    yield
    app_module.JOBS.clear()
    app_module.CLIENT_TASK_JOBS.clear()
    app_module.CLIENT_TASK_LOCKS.clear()


@pytest.fixture
def client():
    return TestClient(app_module.app)
