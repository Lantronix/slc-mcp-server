import json
import importlib

import pytest
import responses as resp_lib
from unittest.mock import patch, MagicMock
from dataclasses import dataclass

import slc_mcp.client as client


@dataclass
class FakeSession:
    ip: str = "10.0.0.1"
    token: str = "test-token-abc"
    valid: bool = True


def test_ok_envelope():
    result = client._ok({"key": "value"})
    assert result == {"ok": True, "data": {"key": "value"}}


def test_err_envelope_no_code():
    result = client._err("something failed")
    assert result == {"ok": False, "error": "something failed"}
    assert "status_code" not in result


def test_err_envelope_with_code():
    result = client._err("not found", 404)
    assert result == {"ok": False, "error": "not found", "status_code": 404}


def test_url_builds_correctly():
    url = client._url("10.0.0.1", "/system/status")
    assert url.startswith("https://10.0.0.1")
    assert url.endswith("/system/status")


def test_verify_ssl_defaults_true_when_env_var_unset(monkeypatch):
    monkeypatch.delenv("SLC_VERIFY_SSL", raising=False)
    reloaded = importlib.reload(client)
    try:
        assert reloaded._VERIFY_SSL is True
    finally:
        importlib.reload(client)  # restore module state for subsequent tests


def test_verify_ssl_false_logs_warning(monkeypatch, caplog):
    monkeypatch.setenv("SLC_VERIFY_SSL", "false")
    with caplog.at_level("WARNING", logger="slc_mcp.client"):
        reloaded = importlib.reload(client)
    try:
        assert reloaded._VERIFY_SSL is False
        assert any("TLS certificate verification is OFF" in rec.message for rec in caplog.records)
    finally:
        monkeypatch.delenv("SLC_VERIFY_SSL", raising=False)
        importlib.reload(client)  # restore module state for subsequent tests


def _replies(*replies):
    """_send_once stand-in returning (status, JSON body) pairs in order; records requests."""
    queue = list(replies)
    sent = []

    def send(ip, method, path, headers, data, timeout):
        sent.append({"ip": ip, "method": method, "path": path, "body": json.loads(data)})
        status, body = queue.pop(0)
        return status, json.dumps(body).encode()

    return send, sent


def test_login_success():
    send, sent = _replies((200, {"token": "tok123", "expires_in": 3600, "user": {"username": "admin"}}))
    with patch.object(client, "_send_once", side_effect=send):
        token = client.login("10.0.0.1", "admin", "password")
    assert token == "tok123"
    assert sent[0]["path"] == "/user/login"
    assert sent[0]["body"] == {"username": "admin", "password": "password"}


def test_login_failure_raises():
    send, _ = _replies((401, {"error": "invalid credentials"}))
    from slc_mcp.providers import CredentialError
    with patch.object(client, "_send_once", side_effect=send):
        with pytest.raises(CredentialError, match="Authentication failed"):
            client.login("10.0.0.1", "admin", "wrong")


def test_login_400_includes_device_text():
    send, _ = _replies((400, {"status": 400, "code": "VALIDATION_FAILED", "message": ["Invalid JSON syntax"]}))
    from slc_mcp.providers import CredentialError
    with patch.object(client, "_send_once", side_effect=send):
        with pytest.raises(CredentialError, match="Invalid JSON syntax"):
            client.login("10.0.0.1", "admin", "password")


def test_login_unreachable_raises():
    import socket as _socket
    from slc_mcp.providers import CredentialError
    with patch.object(client, "_send_once", side_effect=_socket.timeout()):
        with pytest.raises(CredentialError, match="timed out"):
            client.login("10.0.0.1", "admin", "password")
    with patch.object(client, "_send_once", side_effect=ConnectionRefusedError()):
        with pytest.raises(CredentialError, match="refused"):
            client.login("10.0.0.1", "admin", "password")


def test_login_2fa_totp_success():
    """Challenge returned with totp_secret provided -> second POST -> token extracted."""
    send, sent = _replies(
        (200, {
            "challenge_required": True,
            "challenge_type": "tokencode",
            "challenge_id": "chall-123",
            "challenge_state": "pending",
        }),
        (200, {"token": "tok-2fa", "expires_in": 3600}),
    )
    mock_totp = MagicMock()
    mock_totp.now.return_value = "123456"
    with patch.object(client, "_send_once", side_effect=send):
        with patch.object(client, "pyotp") as mock_pyotp_mod:
            mock_pyotp_mod.TOTP.return_value = mock_totp
            token = client.login("10.0.0.1", "admin", "password", totp_secret="JBSWY3DPEHPK3PXP")
    assert token == "tok-2fa"
    assert sent[1]["body"]["challenge_code"] == "123456"
    assert sent[1]["body"]["challenge_id"] == "chall-123"


def test_login_2fa_no_totp_secret_raises():
    """Challenge returned but no totp_secret -> CredentialError with env var instruction."""
    send, _ = _replies((200, {
        "challenge_required": True,
        "challenge_type": "passcode",
        "challenge_id": "chall-456",
        "challenge_state": "pending",
    }))
    from slc_mcp.providers import CredentialError
    with patch.object(client, "_send_once", side_effect=send):
        with pytest.raises(CredentialError, match="TOTP_SECRET"):
            client.login("10.0.0.1", "admin", "password", totp_secret=None)


def test_login_2fa_pin_setup_challenge_raises():
    """PIN setup challenge type -> CredentialError with web UI instruction."""
    send, _ = _replies((200, {
        "challenge_required": True,
        "challenge_type": "pin_setup",
        "challenge_id": "chall-789",
        "challenge_state": "setup",
    }))
    from slc_mcp.providers import CredentialError
    with patch.object(client, "_send_once", side_effect=send):
        with pytest.raises(CredentialError, match="web UI"):
            client.login("10.0.0.1", "admin", "password", totp_secret="JBSWY3DPEHPK3PXP")


@resp_lib.activate
def test_get_success():
    resp_lib.add(
        resp_lib.GET,
        "https://10.0.0.1/api/v2/system/status",
        json={"status": "ok"},
        status=200,
    )
    with patch.object(client, "_VERIFY_SSL", False):
        result = client.get(FakeSession(), "/system/status")
    assert result["ok"] is True
    assert result["data"]["status"] == "ok"


@resp_lib.activate
def test_get_401_returns_err():
    resp_lib.add(
        resp_lib.GET,
        "https://10.0.0.1/api/v2/system/status",
        json={},
        status=401,
    )
    with patch.object(client, "_VERIFY_SSL", False):
        result = client.get(FakeSession(), "/system/status")
    assert result["ok"] is False
    assert result["status_code"] == 401
    assert "401" in result["error"]


@resp_lib.activate
def test_get_error_body_parsed():
    """Non-2xx responses parse error field from response body."""
    resp_lib.add(
        resp_lib.GET,
        "https://10.0.0.1/api/v2/firmware/check",
        json={"error": "INVALID_URI", "message": "Not found"},
        status=404,
    )
    with patch.object(client, "_VERIFY_SSL", False):
        result = client.get(FakeSession(), "/firmware/check")
    assert result["ok"] is False
    assert result["status_code"] == 404
    assert result["error"] == "INVALID_URI"


def _fake_send(status=200, body=b'{"status": 200, "code": "SUCCESS", "message": []}'):
    calls = []

    def send(ip, method, path, headers, data, timeout):
        calls.append({"ip": ip, "method": method, "path": path, "headers": headers,
                      "body": data, "timeout": timeout})
        return status, body

    return send, calls


def test_post_success():
    send, calls = _fake_send(body=b'{"status": 200, "code": "SUCCESS", "message": ["2 out of 2 total groups saved"]}')
    with patch.object(client, "_send_once", side_effect=send):
        result = client.post(FakeSession(), "/config/save", {})
    assert result["ok"] is True
    assert result["data"]["code"] == "SUCCESS"
    assert calls[0]["method"] == "POST"
    assert calls[0]["path"] == "/config/save"
    assert calls[0]["headers"]["X-auth-token"] == "test-token-abc"
    assert calls[0]["headers"]["Content-Type"] == "application/json"
    assert calls[0]["body"] == b"{}"


def test_put_success():
    send, calls = _fake_send(body=b'{"bank": 2}')
    with patch.object(client, "_send_once", side_effect=send):
        result = client.put(FakeSession(), "/firmware/bootbank", {"bank": 2})
    assert result["ok"] is True
    assert result["data"]["bank"] == 2
    assert calls[0]["method"] == "PUT"
    assert json.loads(calls[0]["body"]) == {"bank": 2}


@resp_lib.activate
def test_delete_204_returns_ok():
    resp_lib.add(
        resp_lib.DELETE,
        "https://10.0.0.1/api/v2/user/login",
        body="",
        status=204,
    )
    with patch.object(client, "_VERIFY_SSL", False):
        result = client.delete(FakeSession(), "/user/login")
    assert result["ok"] is True
    assert result["data"] == {}


def test_patch_success():
    send, calls = _fake_send(body=b'{"username": "sysadmin", "allow_dialback": true}')
    with patch.object(client, "_send_once", side_effect=send):
        result = client.patch(FakeSession(), "/users/sysadmin", {"allow_dialback": True})
    assert result["ok"] is True
    assert result["data"]["allow_dialback"] is True
    assert calls[0]["method"] == "PATCH"


def test_post_body_status_error_is_not_ok():
    # Current firmware answers HTTP 200 with the error in the body.
    body = b'{"status": 400, "code": "INVALID_COMMAND", "message": ["Unsupported command (only configuration commands are allowed): show px status"]}'
    send, _ = _fake_send(body=body)
    with patch.object(client, "_send_once", side_effect=send):
        result = client.post_batch(FakeSession(), ["show px status"])
    assert result["ok"] is False
    assert result["status_code"] == 400
    assert result["code"] == "INVALID_COMMAND"
    assert "show px status" in result["error"]


def test_post_string_body_status_is_ignored():
    send, _ = _fake_send(body=b'{"status": "ok"}')
    with patch.object(client, "_send_once", side_effect=send):
        result = client.post(FakeSession(), "/config/batch", {})
    assert result["ok"] is True


def test_post_batch_joins_commands_and_uses_batch_timeout():
    send, calls = _fake_send()
    with patch.object(client, "_send_once", side_effect=send):
        client.post_batch(FakeSession(), ["set a b", "set c d"])
    assert json.loads(calls[0]["body"]) == {"commands": "set a b\nset c d"}
    assert calls[0]["path"] == "/config/batch"
    assert calls[0]["timeout"] == client._BATCH_TIMEOUT


def test_post_403_not_allowed_passes_device_text():
    body = b'{"status": 403, "code": "NOT_ALLOWED", "message": ["This operation is deferred while managed devices have critical work in progress or scheduled soon."]}'
    send, _ = _fake_send(403, body)
    with patch.object(client, "_send_once", side_effect=send):
        result = client.post(FakeSession(), "/firmware/update", {})
    assert result["ok"] is False
    assert result["code"] == "NOT_ALLOWED"
    assert "deferred while managed devices" in result["error"]
    assert "not a permissions problem" in result["error"]


def test_post_403_permission_keeps_role_hint():
    send, _ = _fake_send(403, b'{"status": 403, "code": "FORBIDDEN", "message": ["no rights"]}')
    with patch.object(client, "_send_once", side_effect=send):
        result = client.post(FakeSession(), "/system/reboot", {})
    assert result["status_code"] == 403
    assert "user role configuration" in result["error"]
    assert "no rights" in result["error"]


def test_post_401_returns_auth_error():
    send, _ = _fake_send(401, b'{"status": 401, "code": "VALIDATION_FAILED", "message": ["x"]}')
    with patch.object(client, "_send_once", side_effect=send):
        result = client.post(FakeSession(), "/config/save", {})
    assert result["status_code"] == 401
    assert "Authentication failed" in result["error"]


def test_post_non_json_error_body():
    send, _ = _fake_send(500, b"<html>oops</html>")
    with patch.object(client, "_send_once", side_effect=send):
        result = client.post(FakeSession(), "/config/save", {})
    assert result == {"ok": False, "error": "HTTP 500", "status_code": 500}


def test_post_timeout_and_refused():
    import socket as _socket
    with patch.object(client, "_send_once", side_effect=_socket.timeout()):
        assert "timed out" in client.post(FakeSession(), "/x", {})["error"]
    with patch.object(client, "_send_once", side_effect=ConnectionRefusedError()):
        assert "Connection refused" in client.post(FakeSession(), "/x", {})["error"]


@resp_lib.activate
def test_get_invalid_json_returns_raw_text():
    resp_lib.add(
        resp_lib.GET,
        "https://10.0.0.1/api/v2/firmware/update_status",
        body='"message": [\nUpdate Start: 12/12/26 22:39,\nFirmware update failed.,\n]\n',
        status=200,
    )
    with patch.object(client, "_VERIFY_SSL", False):
        result = client.get(FakeSession(), "/firmware/update_status")
    assert result["ok"] is True
    assert "Firmware update failed." in result["data"]["raw"]


@pytest.mark.parametrize(
    "address,expected",
    [
        ("10.0.0.1", ("10.0.0.1", 443)),
        ("10.0.0.1:8443", ("10.0.0.1", 8443)),
        ("[fe80::1]", ("fe80::1", 443)),
        ("[fe80::1]:8443", ("fe80::1", 8443)),
        ("slc.example.com", ("slc.example.com", 443)),
    ],
)
def test_host_port(address, expected):
    assert client._host_port(address) == expected


def _one_shot_server(reply: bytes):
    """A TCP server that reads exactly once and answers.

    It stands in for an SLC CGI that sees only the first write: if the client
    sent the headers and the body in separate writes, the body isn't there.
    """
    import socket as _socket
    import threading

    srv = _socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    seen = {}

    def serve():
        conn, _ = srv.accept()
        import time as _time
        _time.sleep(0.2)  # let every write from the client arrive
        seen["first_read"] = conn.recv(65536)
        conn.sendall(reply)
        conn.close()
        srv.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    return srv.getsockname()[1], seen, t


class _RecordingSocket:
    """Wraps a socket and records every write, so a split request is visible."""

    def __init__(self, sock, writes):
        self._sock = sock
        self._writes = writes

    def sendall(self, data):
        self._writes.append(bytes(data))
        return self._sock.sendall(data)

    def send(self, data):
        self._writes.append(bytes(data))
        return self._sock.send(data)

    def __getattr__(self, name):
        return getattr(self._sock, name)


def test_send_once_puts_headers_and_body_in_one_write():
    import socket as _socket

    port, _, t = _one_shot_server(
        b"HTTP/1.1 200 OK\nContent-Type: application/json\n\n"
        b'{"status": 200, "code": "SUCCESS", "message": ["ok"]}'
    )
    writes: list[bytes] = []
    real = _socket.create_connection

    def recording(*args, **kwargs):
        return _RecordingSocket(real(*args, **kwargs), writes)

    with patch.object(client, "_SCHEME", "http"), patch.object(client.socket, "create_connection", side_effect=recording):
        result = client.post_batch(FakeSession(ip=f"127.0.0.1:{port}"), ["set a b"])
    t.join(5)
    assert len(writes) == 1
    head, _, body = writes[0].partition(b"\r\n\r\n")
    assert head.startswith(b"POST /api/v2/config/batch HTTP/1.1")
    assert b"Content-Length: %d" % len(body) in head
    assert json.loads(body) == {"commands": "set a b"}
    # The reply ended its headers with a bare LF, as CGI output can.
    assert result["ok"] is True
    assert result["data"]["message"] == ["ok"]


def test_send_once_decodes_chunked_reply():
    port, _, t = _one_shot_server(
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
        b"7\r\n{\"a\": 1\r\n1\r\n}\r\n0\r\n\r\n"
    )
    with patch.object(client, "_SCHEME", "http"):
        result = client.post(FakeSession(ip=f"127.0.0.1:{port}"), "/x", {})
    t.join(5)
    assert result == {"ok": True, "data": {"a": 1}}


def test_send_once_malformed_reply_is_an_error():
    port, _, t = _one_shot_server(b"garbage")
    with patch.object(client, "_SCHEME", "http"):
        result = client.post(FakeSession(ip=f"127.0.0.1:{port}"), "/x", {})
    t.join(5)
    assert result["ok"] is False


def test_get_connection_refused():
    import requests.exceptions
    with patch("requests.get", side_effect=requests.exceptions.ConnectionError()):
        result = client.get(FakeSession(), "/system/status")
    assert result["ok"] is False
    assert "Connection refused" in result["error"]


def test_get_timeout():
    import requests.exceptions
    with patch("requests.get", side_effect=requests.exceptions.Timeout()):
        result = client.get(FakeSession(), "/system/status")
    assert result["ok"] is False
    assert "timed out" in result["error"]


_HELD_PORTS_BODY = (
    '{"total_ports": 2, "ports": [\n{"id": 1, "status": "Idle", "discovery_state": "Unidentified"},\n'
    '{"id": 7, "status": "Idle", "discovery_state": "Quarantine", "discovery_event": '
    '"Quarantine Reason: Repeated device authentication failures (3)\n"}]}'
)


@resp_lib.activate
def test_get_accepts_a_line_break_inside_a_value():
    resp_lib.add(resp_lib.GET, "https://10.0.0.1/api/v2/ports", body=_HELD_PORTS_BODY, status=200)
    with patch.object(client, "_VERIFY_SSL", False):
        result = client.get(FakeSession(), "/ports")
    assert [p["id"] for p in result["data"]["ports"]] == [1, 7]


def test_post_accepts_a_line_break_inside_a_value():
    with patch.object(client, "_send_once", return_value=(200, _HELD_PORTS_BODY.encode())):
        result = client.post(FakeSession(), "/x", {})
    assert result["data"]["ports"][1]["discovery_state"] == "Quarantine"


@resp_lib.activate
def test_logout_ends_the_session_and_ignores_an_unreachable_device():
    resp_lib.add(resp_lib.DELETE, "https://10.0.0.1/api/v2/user/login", json={"status": 200}, status=200)
    with patch.object(client, "_VERIFY_SSL", False):
        client.logout(FakeSession())
        assert resp_lib.calls[0].request.headers["X-auth-token"] == FakeSession().token
        resp_lib.reset()
        client.logout(FakeSession())
