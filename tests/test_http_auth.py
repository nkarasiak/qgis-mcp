"""The streamable-http endpoint's bearer token (QGIS_MCP_HTTP_TOKEN)."""

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from qgis_mcp.server import BearerTokenMiddleware, http_token, mcp


def test_no_tokens_keeps_the_open_endpoint():
    assert http_token({}) is None


def test_the_http_token_is_used_when_set():
    assert http_token({"QGIS_MCP_HTTP_TOKEN": " t0k "}) == "t0k"
    assert http_token({"QGIS_MCP_HTTP_TOKEN": "t0k", "QGIS_MCP_TOKEN": "s"}) == "t0k"


@pytest.mark.parametrize(
    "environ",
    [
        {"QGIS_MCP_TOKEN": "socket-secret"},
        {"QGIS_MCP_REQUIRE_TOKEN": "1"},
        {"QGIS_MCP_MODE": "restricted"},
    ],
)
def test_a_locked_socket_refuses_an_open_http_endpoint(environ):
    """The endpoint forwards with the socket token attached: open, it would undo it."""
    with pytest.raises(SystemExit, match="QGIS_MCP_HTTP_TOKEN"):
        http_token(environ)


def _client():
    async def ok(_request):
        return PlainTextResponse("ok")

    async def ws(websocket):
        await websocket.accept()
        await websocket.send_text("ok")
        await websocket.close()

    app = Starlette(routes=[Route("/mcp", ok, methods=["GET", "POST"]), WebSocketRoute("/ws", ws)])
    return TestClient(BearerTokenMiddleware(app, "s3cret"))


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong"},
        {"Authorization": "s3cret"},
        {"Authorization": "Basic s3cret"},
    ],
)
def test_requests_without_the_bearer_token_are_refused(headers):
    response = _client().post("/mcp", headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_the_bearer_token_lets_requests_through():
    response = _client().post("/mcp", headers={"Authorization": "Bearer s3cret"})
    assert response.status_code == 200
    assert response.text == "ok"


def test_a_websocket_needs_the_token_too():
    """Every non-HTTP scope passed unchecked, so a websocket route skipped the token."""
    with pytest.raises(WebSocketDisconnect) as refused, _client().websocket_connect("/ws"):
        pass
    assert refused.value.code == 1008
    with _client().websocket_connect("/ws", headers={"Authorization": "Bearer s3cret"}) as ws:
        assert ws.receive_text() == "ok"


def test_the_real_mcp_app_is_refused_without_the_token_and_served_with_it():
    """The app main() serves, lifespan and all: refused unauthenticated, served with the token.

    One test, because the app's session manager can be started only once.
    """
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"},
        },
    }
    accept = {"Accept": "application/json, text/event-stream"}
    app = BearerTokenMiddleware(mcp.streamable_http_app(), "s3cret")
    # A loopback Host: mcp's DNS-rebinding protection refuses "testserver" with 421.
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        refused = client.post("/mcp", json=request, headers=accept)
        served = client.post(
            "/mcp", json=request, headers={**accept, "Authorization": "Bearer s3cret"}
        )
    assert refused.status_code == 401
    assert served.status_code == 200, served.text
    assert "serverInfo" in served.text
