import os
import socket
import threading
import sys
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

sys.path.append(str(Path(__file__).resolve().parent))
from harness import write_report  # noqa: E402

from cars.providers import configured_providers  # noqa: E402
from main import create_app  # noqa: E402


def live_enabled():
    return os.getenv("LIVE_EVAL") == "1" and bool(configured_providers())


@pytest.fixture(scope="session")
def live_runtime(tmp_path_factory):
    if not live_enabled():
        pytest.skip("LIVE_EVAL=1 and an API key for the selected provider are required")
    return tmp_path_factory.mktemp("live-runtime")


@pytest.fixture(scope="session")
def live_server(live_runtime):
    os.environ.setdefault("AI_MODE", "auto")
    os.environ.setdefault("EMBEDDINGS", "off")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        server = uvicorn.Server(uvicorn.Config(create_app(runtime=live_runtime), log_level="warning", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                try:
                    response = httpx.get(url + "/health", timeout=1)
                    if response.is_success:
                        if response.json()["answer_provider"] == "local":
                            pytest.fail("live backend is running in local mode; set AI_MODE=auto")
                        break
                except httpx.HTTPError:
                    time.sleep(0.05)
            else:
                pytest.fail("live backend failed to start")
            yield url
        finally:
            server.should_exit = True
            thread.join(10)


def pytest_sessionfinish(session, exitstatus):
    if live_enabled():
        write_report()
