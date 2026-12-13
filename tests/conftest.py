"""Tests always run offline: fixture search/fetch and the deterministic LLM stand-ins, on a throwaway DB."""
import os
import tempfile
from pathlib import Path

_tmp = Path(tempfile.mkdtemp(prefix="citecheck-tests-"))
os.environ["DB_PATH"] = str(_tmp / "test.sqlite3")
os.environ["LLM_MODE"] = "offline"
os.environ["FIXTURE_MODE"] = "1"
os.environ.pop("ANTHROPIC_API_KEY", None)
os.environ.pop("SEARCH_API_KEY", None)

import pytest  # noqa: E402

from citecheck import db, web  # noqa: E402

db.init()


@pytest.fixture
def fixture_server():
    web.start_fixture_server()   # idempotent; a TestClient lifespan may have stopped it
    return f"http://127.0.0.1:{web.S.fixture_port}"


@pytest.fixture
def anyio_backend():
    return "asyncio"
