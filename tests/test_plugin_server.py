"""QgisMCPServer's read loop against a stubbed qgis, driven over a socketpair.

Covers the paths that never reach a handler: the auth lockout, batch shape checks,
and a handler result json cannot encode. Each used to drop the connection or leak
a traceback instead of answering.
"""

import json
import selectors
import socket
import time

import pytest
from conftest import FakeQVariant

from qgis_mcp.protocol import HEADER_STRUCT


@pytest.fixture
def server_module(plugin_handlers):
    import qgis_mcp_plugin.server as mod

    return mod


@pytest.fixture
def server(server_module):
    srv = server_module.QgisMCPServer()
    srv.running = True
    return srv


@pytest.fixture
def peer(server):
    """The client end of a connected pair; the server end is registered as a client."""
    ours, theirs = socket.socketpair()
    ours.setblocking(False)
    theirs.settimeout(1)
    server.clients[ours] = bytearray()
    yield theirs
    ours.close()
    theirs.close()


def _frame(obj):
    data = json.dumps(obj).encode("utf-8")
    return HEADER_STRUCT.pack(len(data)) + data


def _read_frame(sock):
    (length,) = HEADER_STRUCT.unpack(sock.recv(4))
    return json.loads(sock.recv(length))


def test_repeated_bad_tokens_disconnect_the_client(server, server_module, peer, monkeypatch):
    monkeypatch.setenv("QGIS_MCP_TOKEN", "right")
    peer.sendall(_frame({"type": "ping", "token": "wrong"}) * server.MAX_AUTH_FAILURES)

    server.process_server()

    assert server.clients == {} and server._auth_failures == {}
    for _ in range(server.MAX_AUTH_FAILURES - 1):
        assert _read_frame(peer)["message"] == server_module.AUTH_FAILED_MESSAGE
    assert peer.recv(4) == b"", "the server closed its end"


def test_accepted_command_resets_the_failure_count(server, peer, monkeypatch):
    monkeypatch.setenv("QGIS_MCP_TOKEN", "right")
    bad = _frame({"type": "ping", "token": "wrong"})
    good = _frame({"type": "ping", "token": "right"})
    peer.sendall(bad * (server.MAX_AUTH_FAILURES - 1) + good + bad)

    server.process_server()

    assert len(server.clients) == 1
    assert list(server._auth_failures.values()) == [1]


def test_a_non_object_frame_does_not_reset_the_failure_count(server, peer, monkeypatch):
    monkeypatch.setenv("QGIS_MCP_TOKEN", "right")
    bad = _frame({"type": "ping", "token": "wrong"})
    peer.sendall((bad * (server.MAX_AUTH_FAILURES - 1) + _frame([])) * 2)

    server.process_server()

    assert server.clients == {}, "refused before auth, so it cannot vouch for the peer"


def test_a_batch_entry_with_a_non_string_type_fails_alone(server):
    results = server.batch([{"type": []}, {"type": "ping"}])

    assert results[0]["status"] == "error" and "internal" not in results[0]
    assert results[1] == {"status": "success", "result": {"pong": True}}


@pytest.mark.parametrize("error", ["CommandError", "RuntimeError"])
def test_error_messages_do_not_leak_a_connection_password(
    server, server_module, monkeypatch, error
):
    exc = getattr(server_module, error, None) or RuntimeError
    message = "Connection failed: dbname='x' host=h user='u' password='s3cret' sslmode=disable"

    def failing(**kwargs):
        raise exc(message)

    monkeypatch.setattr(server, "ping", failing)
    log = server_module.QgsMessageLog.logMessage
    log.reset_mock()

    response = server._dispatch({"type": "ping"})

    assert response["status"] == "error"
    assert "s3cret" not in response["message"] and "host=h" in response["message"]
    assert all("s3cret" not in str(call) for call in log.call_args_list)


def test_an_oversized_response_is_answered_with_an_error(server, server_module, peer, monkeypatch):
    """Dropping the connection instead would leave the client free to re-run the command."""
    monkeypatch.setattr(server_module, "MAX_OUTBOUND_BYTES", 1000)
    (ours,) = server.clients

    server._send_response(ours, {"status": "success", "result": "x" * 5000})

    reply = _read_frame(peer)
    assert reply["status"] == "error"
    assert reply["message"].startswith("Response too large: ")
    assert ours in server.clients


def test_batch_rejects_malformed_shapes(server, server_module):
    with pytest.raises(server_module.CommandError):
        server.batch("ping")

    results = server.batch([42, {"type": "batch", "params": {"commands": []}}])

    assert [r["status"] for r in results] == ["error", "error"]
    assert "object" in results[0]["message"]
    assert "'batch'" in results[1]["message"]


def test_unserializable_result_is_answered_not_dropped(server, peer):
    (ours,) = server.clients

    server._send_response(ours, {"status": "success", "result": {1, 2}})

    reply = _read_frame(peer)
    assert reply["status"] == "error" and reply["internal"] is True
    assert "serializable" in reply["message"]
    assert ours in server.clients


def test_misspelled_parameter_is_rejected_not_silently_ignored(server):
    """Nearly every handler ends in **kwargs, which swallows a typo otherwise."""
    response = server._dispatch({"type": "get_layers", "params": {"limits": 5}})

    assert response["status"] == "error"
    assert "limits" in response["message"]
    assert "limit, offset" in response["message"], "the accepted names are the hint"
    assert "internal" not in response, "a caller mistake, not a plugin defect"


def test_known_parameters_still_reach_the_handler(server):
    assert server._dispatch({"type": "ping", "params": {}}) == {
        "status": "success",
        "result": {"pong": True},
    }
    assert server._dispatch({"type": "ping"})["status"] == "success"


def test_frames_split_across_recv_chunks_are_reassembled(server, peer):
    """One request arriving in pieces must be answered once, not dropped."""
    (ours,) = server.clients
    payload = _frame({"type": "ping"})
    peer.sendall(payload[:3])

    server.process_server()
    assert bytes(server.clients[ours]) == payload[:3], "held until the frame completes"

    peer.sendall(payload[3:] + _frame({"type": "ping"}))
    server.process_server()

    assert _read_frame(peer)["result"] == {"pong": True}
    assert _read_frame(peer)["result"] == {"pong": True}
    assert bytes(server.clients[ours]) == b"", "consumed bytes are dropped"


def test_convert_attribute_turns_qt_dates_into_iso_strings(server):
    import datetime

    class FakeQDate:
        def toPyDate(self):
            return datetime.date(2020, 1, 2)

    class FakeQDateTime:
        def toPyDateTime(self):
            return datetime.datetime(2021, 3, 4, 5, 6, 7)

    class NullVariant(FakeQVariant):
        def isNull(self):
            return True

    assert server._convert_attribute(NullVariant()) is None
    assert server._convert_attribute(FakeQDate()) == "2020-01-02"
    assert server._convert_attribute(FakeQDateTime()) == "2021-03-04T05:06:07"
    assert server._convert_attribute(datetime.date(2020, 1, 2)) == "2020-01-02"
    assert server._convert_attribute(3.5) == 3.5


@pytest.mark.parametrize("host", ["", "0.0.0.0"])
def test_all_interfaces_bind_needs_a_token(server_module, host, monkeypatch):
    # "" binds INADDR_ANY just like 0.0.0.0, so it must not pass as loopback.
    monkeypatch.delenv("QGIS_MCP_TOKEN", raising=False)
    srv = server_module.QgisMCPServer(host=host)

    assert srv.start() is False
    assert "Refusing to bind" in srv.start_error


def _ipv6_loopback():
    try:
        with socket.socket(socket.AF_INET6) as probe:
            probe.bind(("::1", 0))
        return True
    except OSError:
        return False


@pytest.mark.skipif(not _ipv6_loopback(), reason="no IPv6 loopback here")
def test_an_ipv6_loopback_host_binds(server_module, monkeypatch):
    # "::1" passed the loopback check, then failed to bind on an AF_INET socket.
    monkeypatch.delenv("QGIS_MCP_TOKEN", raising=False)
    srv = server_module.QgisMCPServer(host="::1", port=0)
    try:
        assert srv.start() is True, srv.start_error
        assert srv.socket.family == socket.AF_INET6
    finally:
        srv.stop()


def test_restricted_mode_refuses_before_the_command_runs(server, monkeypatch):
    called = []
    monkeypatch.setattr(server, "execute_code", lambda **kw: called.append(kw), raising=False)
    monkeypatch.setattr(server, "_allowed", frozenset({"ping", "batch"}))

    refused = server._dispatch({"type": "execute_code", "params": {"nope": 1}})
    assert refused["status"] == "error" and "restricted" in refused["message"]
    assert "nope" not in refused["message"]  # says nothing about its parameters
    assert server._dispatch({"type": "ping"})["status"] == "success"
    # each entry of a batch is checked on its own
    results = server.batch(commands=[{"type": "ping"}, {"type": "get_layers"}])
    assert [r["status"] for r in results] == ["success", "error"]
    assert not called


def test_required_token_refuses_to_start_without_one(server, monkeypatch):
    monkeypatch.setenv("QGIS_MCP_REQUIRE_TOKEN", "1")
    monkeypatch.delenv("QGIS_MCP_TOKEN", raising=False)
    assert server.start() is False
    assert "QGIS_MCP_TOKEN" in server.start_error


# --- Client slots: silent or token-less peers must not lock real clients out ---


@pytest.fixture
def listening(server, monkeypatch):
    """The server bound to a loopback port, with a clock the test moves."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(32)
    listener.setblocking(False)
    server.socket = listener
    clock = [1000.0]
    monkeypatch.setattr(server_module_time(server), "monotonic", lambda: clock[0])
    peers = []

    def connect():
        sock = socket.create_connection(listener.getsockname(), timeout=1)
        peers.append(sock)
        return sock

    yield server, connect, clock
    for sock in peers:
        sock.close()
    for sock in list(server.clients):
        sock.close()
    listener.close()


def server_module_time(server):
    import sys

    return sys.modules[type(server).__module__].time


def _tick(server, times=3):
    """Poll the server, giving what a peer just sent a moment to arrive.

    Loopback delivery is immediate on Linux but not on macOS, where a tick right after
    `sendall` could read nothing and leave the test waiting for a reply.
    """
    for _ in range(times):
        with selectors.DefaultSelector() as selector:
            for sock in (server.socket, *server.clients):
                selector.register(sock, selectors.EVENT_READ)
            selector.select(0.05)
        time.sleep(0.005)  # several peers may have sent: let the others arrive too
        server.process_server()


def test_a_silent_connection_is_dropped_after_the_auth_deadline(listening):
    server, connect, clock = listening
    connect()
    _tick(server)
    assert len(server.clients) == 1
    clock[0] += server.AUTH_DEADLINE + 1
    _tick(server)
    assert server.clients == {}


def test_a_client_whose_command_was_accepted_is_kept_past_the_deadline(listening):
    server, connect, clock = listening
    client = connect()
    _tick(server)
    client.sendall(_frame({"type": "ping"}))
    _tick(server)
    assert _read_frame(client)["status"] == "success"
    clock[0] += 3600
    _tick(server)
    assert len(server.clients) == 1


def test_time_spent_on_another_clients_command_does_not_count_against_the_deadline(
    listening, monkeypatch
):
    """A client that connected during a long command was dropped with its request unread."""
    server, connect, clock = listening
    busy = connect()
    _tick(server)
    busy.sendall(_frame({"type": "ping"}))
    _tick(server)
    _read_frame(busy)

    original = server.execute_command

    def slow(command):
        if command.get("type") == "slow":
            clock[0] += server.AUTH_DEADLINE * 6
            return {"status": "success", "result": None}
        return original(command)

    monkeypatch.setattr(server, "execute_command", slow)
    late = connect()
    _tick(server)
    busy.sendall(_frame({"type": "slow"}))
    _tick(server, 1)
    _read_frame(busy)

    late.sendall(_frame({"type": "ping"}))
    _tick(server)
    assert _read_frame(late)["status"] == "success"


def test_a_full_server_evicts_the_oldest_unauthenticated_client_for_a_newcomer(
    listening, monkeypatch
):
    """With a token set, peers without it filled every slot and kept the real MCP server out."""
    monkeypatch.setenv("QGIS_MCP_TOKEN", "s3cret")
    server, connect, clock = listening
    squatters = []
    for _ in range(server.MAX_CLIENTS):
        squatters.append(connect())
        _tick(server, 1)
        clock[0] += 0.1
    assert len(server.clients) == server.MAX_CLIENTS

    real = connect()
    _tick(server)
    real.sendall(_frame({"type": "ping", "token": "s3cret"}))
    _tick(server)

    assert _read_frame(real)["status"] == "success"
    assert len(server.clients) == server.MAX_CLIENTS
    assert squatters[0].recv(1) == b"", "the oldest squatter made room"


def test_a_server_full_of_authenticated_clients_turns_the_newcomer_away(listening):
    server, connect, _clock = listening
    clients = []
    for _ in range(server.MAX_CLIENTS):
        client = connect()
        _tick(server, 1)
        client.sendall(_frame({"type": "ping"}))
        _tick(server, 1)
        _read_frame(client)
        clients.append(client)

    late = connect()
    _tick(server)
    assert late.recv(1) == b""
    clients[0].sendall(_frame({"type": "ping"}))
    _tick(server)
    assert _read_frame(clients[0])["status"] == "success", "no accepted client was evicted"


def test_clients_that_hung_up_do_not_cost_a_newcomer_its_slot(listening):
    """New connections are taken before the reads that notice a hang-up.

    The slots of the clients just gone still counted, so a newcomer with its
    command waiting was evicted and told that QGIS may have run it.
    """
    server, connect, _clock = listening
    half = server.MAX_CLIENTS // 2
    clients = [connect() for _ in range(half + 1)]
    _tick(server, 1)
    for client in clients:
        client.sendall(_frame({"type": "ping"}))
    _tick(server)
    for client in clients:
        assert _read_frame(client)["status"] == "success"

    stays, *leaving = clients
    for client in leaving:
        client.close()
    newcomers = [connect() for _ in range(half)]
    for client in newcomers:
        client.sendall(_frame({"type": "ping"}))
    _tick(server)

    for client in newcomers:
        assert _read_frame(client)["status"] == "success"
    stays.sendall(_frame({"type": "ping"}))
    _tick(server)
    assert _read_frame(stays)["status"] == "success"
    assert len(server.clients) == half + 1


def test_a_request_of_exactly_the_maximum_size_is_read(server, server_module):
    """The buffer check counted the 4-byte header against the message limit."""
    size = server_module.MAX_MESSAGE_SIZE
    ours = object()
    server.clients[ours] = bytearray()
    data = HEADER_STRUCT.pack(size) + b"x" * size
    assert [len(m) for m in server._read_frames(ours, data)] == [size]


def test_an_unknown_command_type_is_echoed_shortened(server):
    response = server.execute_command({"type": "x" * 100000})
    assert response["status"] == "error"
    assert len(response["message"]) < 200 and "100000 chars" in response["message"]


def test_set_setting_cannot_turn_macros_on_when_execute_code_is_refused(server, server_module):
    """Denying execute_code, then enabling macros and loading a project, ran Python anyway."""
    server._allowed = frozenset({"set_setting", "load_project"})
    with pytest.raises(server_module.CommandError, match="execute_code is not allowed"):
        server.set_setting("qgis/enableMacros", "Always")


def test_set_setting_can_turn_macros_on_when_execute_code_is_allowed(server, monkeypatch):
    import qgis_mcp_plugin.handlers.system as system

    written = {}
    monkeypatch.setattr(
        system,
        "QgsSettings",
        lambda: type("S", (), {"setValue": lambda self, k, v: written.update({k: v})})(),
    )
    server._allowed = None
    assert server.set_setting("qgis/enableMacros", "Always")["ok"] is True
    assert written == {"qgis/enableMacros": "Always"}
