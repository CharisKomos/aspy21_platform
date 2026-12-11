"""Self-test for relay mode: the gateway keeps no historian connection.

In relay mode the calling application owns every connection -- address,
username, password -- and sends it with each request. This checks that:

* nothing from the environment is held (a stray ASPY21_PASSWORD is ignored);
* a machine call without a connection is refused, never answered from the mock;
* the interactive dashboard's operations are off;
* the connection test asks the historian for one tag, not five or five hundred;
* the historian's address does not reach the log.

Like ``selftest_live.py`` it stands up a real localhost server speaking the
IP.21 wire format. Nothing leaves the machine.

Usage:
    .venv\\Scripts\\python.exe selftest_relay.py

Exits 0 on success, 1 on any failure.
"""

from __future__ import annotations

import base64
import logging
import os
import sys
import threading
import time

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from mock_backend import MockBackend

PORT = 8732
USER = "relay_operator"
PASSWORD = "not-a-real-password"
EXPECTED_AUTH = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()

failures: list[str] = []


def check(condition: bool, label: str) -> None:
    print(f"  [{'pass' if condition else 'FAIL'}] {label}")
    if not condition:
        failures.append(label)


# --------------------------------------------------------------------------
# A fake historian that records what it was asked
# --------------------------------------------------------------------------
engine = MockBackend()
browse_max: list[str] = []


async def browse(request: Request) -> Response:
    browse_max.append(request.query_params.get("max", ""))
    if request.headers.get("authorization", "") != EXPECTED_AUTH:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    proxied = httpx.Request(request.method, str(request.url))
    result = engine._handle_browse(proxied)
    return Response(
        result.content,
        status_code=result.status_code,
        media_type=result.headers.get("content-type", "application/json"),
    )


fake_ip21 = Starlette(routes=[Route("/ProcessData/Browse", browse, methods=["GET"])])


def start_server() -> uvicorn.Server:
    server = uvicorn.Server(
        uvicorn.Config(fake_ip21, host="127.0.0.1", port=PORT, log_level="error")
    )
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(200):
        if server.started:
            return server
        time.sleep(0.05)
    sys.exit("the fake IP.21 server did not start")


server = start_server()

# Relay mode, with credentials lying around in the environment that it must
# not pick up. config reads the environment once, at import.
os.environ.update(
    ASPY21_MODE="relay",
    ASPY21_BASE_URL=f"http://127.0.0.1:{PORT}/ProcessData",
    ASPY21_USERNAME=USER,
    ASPY21_PASSWORD="must-not-be-held",
)


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


capture = _Capture()
logging.getLogger().addHandler(capture)

from fastapi.testclient import TestClient  # noqa: E402

from config import SETTINGS  # noqa: E402
from main import app  # noqa: E402

client = TestClient(app)

print("relay mode holds nothing")
check(SETTINGS.mode == "relay", "ASPY21_MODE=relay is accepted")
check(SETTINGS.base_url == "", "no base URL is kept, even with ASPY21_BASE_URL set")
check(SETTINGS.username == "", "no username is kept, even with ASPY21_USERNAME set")
check(SETTINGS.password == "", "no password is kept, even with ASPY21_PASSWORD set")

health = client.get("/api/health").json()
check(health.get("status") == "ok" and health.get("relay") is True, "health reports relay mode")
check(health.get("real_network_calls") == 0, "health makes no historian call")

print("\nwithout a connection, nothing is answered")
res = client.post("/api/execute", json={"operation": "read_snapshot", "params": {}})
check(res.status_code == 409, "the dashboard's operations are refused (409)")
check(client.get("/api/tags").status_code == 409, "the dashboard's tag picker is refused (409)")

res = client.post(
    "/api/v1/series",
    json={"tags": ["ATI1111"], "from": "2026-01-01T00:00:00Z", "to": "2026-01-01T01:00:00Z"},
)
detail = (res.json() or {}).get("detail", {})
check(res.status_code == 502, "a series read without a connection is refused")
check(
    isinstance(detail, dict) and detail.get("error_kind") == "configuration",
    "...as a configuration problem, not mock data",
)

res = client.post("/api/v1/tags", json={"pattern": "*", "limit": 10})
check(res.status_code == 502, "a tag browse without a connection is refused")

print("\nthe connection test asks for one tag")
capture.lines.clear()
browse_max.clear()
res = client.post(
    "/api/v1/connection/test",
    json={
        "connection": {
            "host": f"http://127.0.0.1:{PORT}/ProcessData",
            "datasource": "IP21_PROD",
            "username": USER,
            "password": PASSWORD,
            "auth_scheme": "basic",
        }
    },
)
body = res.json()
check(res.status_code == 200 and body.get("ok") is True, "a good connection passes")
check(browse_max == ["1"], f"exactly one browse, limited to one tag (saw max={browse_max})")
check(body.get("tags_visible") == 1, "the result reports the one tag it saw")

res = client.post(
    "/api/v1/connection/test",
    json={
        "connection": {
            "host": f"http://127.0.0.1:{PORT}/ProcessData",
            "datasource": "IP21_PROD",
            "username": USER,
            "password": "wrong",
        }
    },
)
body = res.json()
check(body.get("ok") is False, "a wrong password fails")
check(body.get("failed_step") == "credentials", "...and names the credentials step")

print("\nthe historian's address stays out of the log")
leaks = [line for line in capture.lines if "127.0.0.1" in line or PASSWORD in line]
check(not leaks, f"no log line names the host or password ({len(leaks)} found)")
for line in leaks[:5]:
    print(f"      {line[:160]}")

server.should_exit = True

print("\n" + "=" * 60)
if failures:
    print(f"{len(failures)} FAILED:")
    for failure in failures:
        print(f"  - {failure}")
    sys.exit(1)
print("ALL CHECKS PASSED")
