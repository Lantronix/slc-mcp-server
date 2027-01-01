import json
import os
import logging
import re
import socket
import ssl

import requests
import urllib3

try:
    import pyotp as pyotp
except ImportError:
    pyotp = None  # type: ignore[assignment]

from slc_mcp.providers import CredentialError

log = logging.getLogger(__name__)

_TIMEOUT = int(os.getenv("SLC_REQUEST_TIMEOUT", "30"))
_PATH_PREFIX = os.getenv("SLC_API_PATH_PREFIX", "/api/v2")
_VERIFY_SSL = os.getenv("SLC_VERIFY_SSL", "true").lower() not in ("false", "0", "no")
_SCHEME = os.getenv("SLC_URL_SCHEME", "https")
# /config/batch runs every command before it answers, so it gets a longer timeout.
_BATCH_TIMEOUT = int(os.getenv("SLC_BATCH_TIMEOUT", "90"))

if not _VERIFY_SSL:
    log.warning(
        "SLC_VERIFY_SSL is disabled, TLS certificate verification is OFF. "
        "Only use this for lab devices with self-signed certificates; never in production."
    )
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


def _url(ip: str, path: str) -> str:
    return f"{_SCHEME}://{ip}{_PATH_PREFIX}{path}"


def _ok(data: dict) -> dict:
    return {"ok": True, "data": data}


def _err(message: str, status_code: int = 0, code: str = "") -> dict:
    result: dict = {"ok": False, "error": message}
    if status_code:
        result["status_code"] = status_code
    if code:
        result["code"] = code
    return result


def _message_text(body: dict) -> str:
    """The device's error text from a JSON body. message is a string or a list of strings."""
    for key in ("error", "message", "description"):
        value = body.get(key)
        if isinstance(value, list):
            value = "; ".join(str(v) for v in value if v)
        if value:
            return str(value)
    return ""


def _extract_error_message(response: requests.Response) -> str:
    try:
        return _message_text(response.json()) or f"HTTP {response.status_code}"
    except Exception:
        return f"HTTP {response.status_code}"


def _auth_error(status: int, ip: str, body: dict | None) -> dict:
    """The error for a 401 or 403.

    A 403 with code NOT_ALLOWED is the device refusing the action right now (for example
    while managed devices have critical work in progress, or while the TPM is degraded),
    not a permissions problem, so the device's own text is passed on.
    """
    if status == 401:
        return _err(
            "Authentication failed (HTTP 401). Credentials may be invalid or the session expired. "
            "Check the credential provider configuration.",
            401,
        )
    body = body if isinstance(body, dict) else {}
    text = _message_text(body)
    if body.get("code") == "NOT_ALLOWED":
        return _err(
            f"The device refused this action (HTTP 403): {text or 'not allowed right now'}. "
            "This is not a permissions problem; retry once the condition clears.",
            403,
            "NOT_ALLOWED",
        )
    return _err(
        f"Access denied (HTTP 403). The credentials used do not have sufficient permissions "
        f"for this operation on {ip}. Check the user role configuration on the device."
        + (f" Device message: {text}" if text else ""),
        403,
        str(body.get("code") or ""),
    )


def _result(status: int, body: object, ip: str) -> dict:
    """Envelope for an HTTP status and parsed JSON body.

    The SLC API can answer HTTP 200 with an error in the body ({"status": 400, "code":
    "INVALID_COMMAND", "message": [...]}); the larger of the two statuses decides.
    """
    body_status = body.get("status") if isinstance(body, dict) else None
    effective = status
    if isinstance(body_status, int) and not isinstance(body_status, bool) and body_status > status:
        effective = body_status
    if effective in (401, 403):
        return _auth_error(effective, ip, body if isinstance(body, dict) else None)
    if effective >= 400:
        text = _message_text(body) if isinstance(body, dict) else ""
        code = str(body.get("code") or "") if isinstance(body, dict) else ""
        return _err(text or f"HTTP {effective}", effective, code)
    return _ok(body if body is not None else {})


def _host_port(address: str) -> tuple[str, int]:
    """Split "host", "host:port", "[v6]" or "[v6]:port"."""
    default = 443 if _SCHEME == "https" else 80
    if address.startswith("["):
        host, _, rest = address[1:].partition("]")
        return host, int(rest[1:]) if rest.startswith(":") else default
    if address.count(":") == 1:
        host, _, port = address.partition(":")
        return host, int(port)
    return address, default


def _dechunk(data: bytes) -> bytes:
    out = b""
    while data:
        size_line, _, rest = data.partition(b"\r\n")
        size = int(size_line.split(b";")[0].strip() or b"0", 16)
        if size == 0:
            break
        out += rest[:size]
        data = rest[size + 2:]
    return out


def _send_once(
    ip: str,
    method: str,
    path: str,
    headers: dict[str, str],
    body: bytes,
    timeout: float,
) -> tuple[int, bytes]:
    """Send one HTTP request with the request line, headers and body in a single write.

    Some SLC API routes are CGI scripts that read the request body until end of input.
    On some firmware those scripts receive only what arrived in the first write, so a
    client that sends the headers and the body separately (requests, and http.client
    on current Python) leaves them waiting until the request times out. Sending the
    whole request at once avoids that on every firmware.

    Returns (HTTP status, response body). Raises OSError on connection failures.
    """
    host, port = _host_port(ip)
    lines = [f"{method} {_PATH_PREFIX}{path} HTTP/1.1", f"Host: {ip}"]
    lines += [f"{k}: {v}" for k, v in headers.items()]
    lines += [f"Content-Length: {len(body)}", "Connection: close", "", ""]
    request = "\r\n".join(lines).encode("utf-8") + body

    raw = socket.create_connection((host, port), timeout=timeout)
    try:
        if _SCHEME == "https":
            ctx = ssl.create_default_context()
            if not _VERIFY_SSL:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            sock = ctx.wrap_socket(raw, server_hostname=host)
        else:
            sock = raw
        try:
            sock.sendall(request)
            chunks = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        finally:
            if sock is not raw:
                sock.close()
    finally:
        raw.close()

    # CGI output can end its headers with a bare LF, so split on the first blank line.
    pieces = re.split(b"\r?\n\r?\n", b"".join(chunks), maxsplit=1)
    head = pieces[0]
    payload = pieces[1] if len(pieces) > 1 else b""
    head_lines = head.decode("iso-8859-1").splitlines()
    parts = head_lines[0].split(" ") if head_lines else []
    if len(parts) < 2 or not parts[1].isdigit():
        raise OSError(f"Malformed HTTP response: {(head_lines[0] if head_lines else '')[:80]!r}")
    if any(re.match(r"(?i)transfer-encoding:\s*chunked", h) for h in head_lines[1:]):
        payload = _dechunk(payload)
    return int(parts[1]), payload


def _send(
    session,
    method: str,
    path: str,
    body: bytes,
    content_type: str,
    timeout: float | None = None,
) -> dict:
    headers = {
        "X-auth-token": session.token,
        "Content-Type": content_type,
        "Accept": "application/json",
    }
    try:
        status, payload = _send_once(
            session.ip, method, path, headers, body, timeout or _TIMEOUT
        )
    except socket.timeout:
        return _err(f"Connection timed out to {session.ip}")
    except ssl.SSLError as exc:
        return _err(f"TLS error talking to {session.ip}: {exc}")
    except OSError:
        return _err(f"Connection refused to {session.ip}, is the device reachable?")
    text = payload.decode("utf-8", "replace").strip()
    if not text:
        parsed: object = {}
    else:
        try:
            parsed = _parse_json(text)
        except ValueError:
            if status >= 400:
                return _err(f"HTTP {status}", status)
            parsed = {"raw": text}
    return _result(status, parsed, session.ip)


def _send_json(session, method: str, path: str, body: dict | None, timeout: float | None = None) -> dict:
    data = json.dumps(body or {}, separators=(",", ":")).encode("utf-8")
    return _send(session, method, path, data, "application/json", timeout)


def _login_post(ip: str, payload: dict, during: str = "") -> tuple[int, dict]:
    """POST /user/login in a single write (the login handler, too, can see only the
    first write on some firmware and answer 400 "Invalid JSON syntax")."""
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    try:
        status, raw = _send_once(ip, "POST", "/user/login", headers, body, _TIMEOUT)
    except socket.timeout:
        raise CredentialError(f"Connection timed out to {ip}{during}")
    except OSError:
        raise CredentialError(f"Connection refused to {ip}{during}, is the device reachable?")
    try:
        data = json.loads(raw.decode("utf-8", "replace") or "{}")
    except ValueError:
        data = {}
    return status, data if isinstance(data, dict) else {}


def login(ip: str, username: str, password: str, totp_secret: str | None = None) -> str:
    """POST /user/login, return token string. Handles 2FA challenge if device requires it.
    Raises CredentialError on failure."""
    status, data = _login_post(ip, {"username": username, "password": password})

    if status >= 400:
        if status == 401:
            raise CredentialError(f"Authentication failed for {ip}: invalid username or password.")
        if status == 403:
            raise CredentialError(
                f"Access denied for {ip}: account may be locked or have insufficient permissions."
            )
        if status == 503:
            raise CredentialError(
                f"Authentication service unavailable on {ip}: device may still be starting up."
            )
        detail = _message_text(data)
        raise CredentialError(f"Login failed for {ip}: HTTP {status}" + (f" ({detail})" if detail else ""))

    if data.get("challenge_required"):
        challenge_type = data.get("challenge_type", "")
        if challenge_type in ("passcode", "tokencode"):
            if not totp_secret:
                raise CredentialError(
                    "2FA is enabled on this device. "
                    "Set SLC_{DEVICE_ID}_TOTP_SECRET in your environment with the device TOTP secret."
                )
            if pyotp is None:
                raise CredentialError(
                    "pyotp is required for 2FA: pip install pyotp"
                )
            code = pyotp.TOTP(totp_secret).now()
            status, data = _login_post(
                ip,
                {
                    "username": username,
                    "password": password,
                    "challenge_id": data["challenge_id"],
                    "challenge_state": data["challenge_state"],
                    "challenge_code": code,
                },
                " during 2FA challenge",
            )
            if status >= 400:
                raise CredentialError(f"2FA login failed for {ip}: HTTP {status}")
        else:
            raise CredentialError(
                f"2FA challenge type '{challenge_type}' requires manual setup. "
                "Complete 2FA configuration via the device web UI before using the MCP server."
            )

    token = data.get("token")
    if not token:
        raise CredentialError(f"Login failed for {ip}: the device returned no token.")
    return token


def logout(session, timeout: float = 5) -> None:
    """End the API session. Best effort: a device that doesn't answer is ignored."""
    try:
        requests.delete(
            _url(session.ip, "/user/login"),
            headers={"X-auth-token": session.token},
            timeout=timeout,
            verify=_VERIFY_SSL,
        )
    except requests.exceptions.RequestException:
        pass


def get(session, path: str) -> dict:
    try:
        r = requests.get(
            _url(session.ip, path),
            headers={"X-auth-token": session.token},
            timeout=_TIMEOUT,
            verify=_VERIFY_SSL,
        )
    except requests.exceptions.ConnectionError:
        return _err(f"Connection refused to {session.ip}, is the device reachable?")
    except requests.exceptions.Timeout:
        return _err(f"Connection timed out to {session.ip}")
    if r.status_code == 401:
        return _err(
            "Authentication failed (HTTP 401). Credentials may be invalid or the session expired. "
            "Check the credential provider configuration.",
            401,
        )
    if r.status_code == 403:
        return _err(
            f"Access denied (HTTP 403). The credentials used do not have sufficient permissions "
            f"for this operation on {session.ip}. Check the user role configuration on the device.",
            403,
        )
    if not r.ok:
        return _err(_extract_error_message(r), r.status_code)
    return _ok(_json_or_raw(r))


def _parse_json(text: str):
    """Parse a device answer. strict=False accepts line breaks inside a text value: firmware
    9.8.0.0 puts one in discovery_event for a port in Quarantine, which makes the whole
    /ports answer invalid to a strict parser. Raises ValueError on anything else."""
    return json.loads(text, strict=False)


def _json_or_raw(response: requests.Response):
    """The parsed JSON body, or {"raw": text} when the device returned invalid JSON
    (some firmware does, for example /firmware/update_status after an update)."""
    try:
        return _parse_json(response.text)
    except ValueError:
        return {"raw": response.text}


def post(session, path: str, body: dict | None = None, timeout: float | None = None) -> dict:
    return _send_json(session, "POST", path, body, timeout)


def put(session, path: str, body: dict | None = None) -> dict:
    return _send_json(session, "PUT", path, body)


def delete(session, path: str) -> dict:
    try:
        r = requests.delete(
            _url(session.ip, path),
            headers={"X-auth-token": session.token},
            timeout=_TIMEOUT,
            verify=_VERIFY_SSL,
        )
    except requests.exceptions.ConnectionError:
        return _err(f"Connection refused to {session.ip}, is the device reachable?")
    except requests.exceptions.Timeout:
        return _err(f"Connection timed out to {session.ip}")
    if r.status_code == 401:
        return _err(
            "Authentication failed (HTTP 401). Credentials may be invalid or the session expired. "
            "Check the credential provider configuration.",
            401,
        )
    if r.status_code == 403:
        return _err(
            f"Access denied (HTTP 403). The credentials used do not have sufficient permissions "
            f"for this operation on {session.ip}. Check the user role configuration on the device.",
            403,
        )
    if not r.ok:
        return _err(_extract_error_message(r), r.status_code)
    # DELETE may return 204 No Content
    if r.status_code == 204 or not r.content:
        return _ok({})
    return _ok(_json_or_raw(r))


def patch(session, path: str, body: dict | None = None) -> dict:
    return _send_json(session, "PATCH", path, body)


def post_batch(session, commands: list[str]) -> dict:
    """POST /config/batch with the commands joined by newlines."""
    return _send_json(session, "POST", "/config/batch", {"commands": "\n".join(commands)}, _BATCH_TIMEOUT)
