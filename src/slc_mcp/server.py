import asyncio
import functools
import logging
import os
import re
import sys
import time
import weakref
from urllib.parse import quote, urlsplit

from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware
from mcp.types import ToolAnnotations

load_dotenv()
logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(levelname)s %(name)s %(message)s",
)
log = logging.getLogger(__name__)


mcp = FastMCP("slc-mcp-server")

from slc_mcp import cli_policy, client, px, ssh_cli, write_policy
from slc_mcp.cli_policy import CLIPolicyViolation
from slc_mcp.providers import CredentialError, get_provider
from slc_mcp.session import SessionManager

_sessions = SessionManager()

# ---------------------------------------------------------------------------
# Read and write tools
# ---------------------------------------------------------------------------
# Every tool is declared with @read_tool or @write_tool, never with mcp.tool
# directly. A write tool changes the device, its sessions, or this server's own
# state. Read-only mode (MCP_READ_ONLY) registers read tools only, and the write
# window (MCP_WRITES_UNTIL) turns write tools off at a set time. See write_policy.

READ_ANNOTATIONS = ToolAnnotations(readOnlyHint=True)
WRITE_ANNOTATIONS = ToolAnnotations(readOnlyHint=False, destructiveHint=True)

READ_TOOLS: set[str] = set()
WRITE_TOOLS: set[str] = set()

# Decided once, at import: write tools are registered only if writes are allowed
# at start-up. The write window can close them later; nothing reopens them
# without a restart.
write_policy.mark_start()
WRITES_AT_START = write_policy.writes_allowed()
log.info("slc-mcp-server: %s", write_policy.describe())


def read_tool(fn):
    """Register fn as a read tool (readOnlyHint true)."""
    READ_TOOLS.add(fn.__name__)
    mcp.tool(annotations=READ_ANNOTATIONS)(fn)
    return fn


def write_tool(fn):
    """Register fn as a write tool (readOnlyHint false, destructiveHint true).

    Not registered at all when writes are off at start-up. The returned function
    also refuses to run while writes are off, so a direct call is refused too.
    """
    name = fn.__name__
    WRITE_TOOLS.add(name)

    @functools.wraps(fn)
    def guarded(*args, **kwargs):
        if not write_policy.writes_allowed():
            return client._err(write_policy.refusal(name))
        return fn(*args, **kwargs)

    if WRITES_AT_START:
        mcp.tool(annotations=WRITE_ANNOTATIONS)(guarded)
    return guarded


def _write_gate(name: str) -> dict | None:
    """An error dict when writes are off. Multi-step write tools call it before each device write."""
    if not write_policy.writes_allowed():
        return client._err(write_policy.refusal(name))
    return None


# Sessions that have sent at least one message, so a tools/list_changed
# notification can reach each of them when the write window closes.
_live_sessions: weakref.WeakSet = weakref.WeakSet()


class WritePolicyMiddleware(Middleware):
    """Refuses write tool calls by name while writes are off.

    Runs before the tool lookup, so a client with a cached tool list gets a
    clear "read-only" error rather than "unknown tool".
    """

    async def on_message(self, context, call_next):
        _start_write_timer()
        ctx = context.fastmcp_context
        if ctx is not None and ctx.request_context is not None:
            try:
                _live_sessions.add(ctx.session)
            except (RuntimeError, TypeError):
                pass
        return await call_next(context)

    async def on_call_tool(self, context, call_next):
        name = context.message.name
        if name in WRITE_TOOLS and not write_policy.writes_allowed():
            raise ToolError(write_policy.refusal(name))
        return await call_next(context)

    async def on_list_tools(self, context, call_next):
        # Catches a window that closed while the timer slept (host suspend, clock change).
        if WRITES_AT_START and not _write_window_closed and not write_policy.writes_allowed():
            await close_write_window()
        return await call_next(context)


mcp.add_middleware(WritePolicyMiddleware())

_write_window_closed = False


async def close_write_window() -> None:
    """Disable every write tool and tell connected clients the tool list changed."""
    global _write_window_closed
    if _write_window_closed:
        return
    _write_window_closed = True
    mcp.disable(names=set(WRITE_TOOLS))
    log.info("slc-mcp-server: %s passed, write tools disabled", write_policy.WRITES_UNTIL_ENV)
    for session in list(_live_sessions):
        try:
            await session.send_tool_list_changed()
        except Exception as exc:  # a closed session must not stop the others
            log.debug("tools/list_changed not delivered: %s", exc)


async def enforce_write_window(sleep=asyncio.sleep, max_step: float = 60.0) -> None:
    """Wait for MCP_WRITES_UNTIL, then close the write window.

    Sleeps in steps of at most max_step seconds and re-reads both clocks after
    each, so a host clock change or suspend is honored.
    """
    if not WRITES_AT_START or write_policy.read_only():
        return
    if write_policy.seconds_left() is None:
        return
    while True:
        remaining = write_policy.seconds_left()
        if remaining is None or remaining <= 0:
            break
        await sleep(min(remaining, max_step))
    await close_write_window()


_write_timer: asyncio.Task | None = None


def _start_write_timer() -> None:
    """Start enforce_write_window once per event loop, on the first message.

    Started from middleware rather than a server lifespan, so an application
    that mounts mcp.http_app() without running its lifespan still works.
    """
    global _write_timer
    if not WRITES_AT_START or _write_window_closed:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _write_timer is not None and not _write_timer.done() and _write_timer.get_loop() is loop:
        return
    _write_timer = loop.create_task(enforce_write_window())

_SENSITIVE_CLI_PATTERN = re.compile(r"\b(password|secret|token|community|snmp)\b", re.IGNORECASE)


def _redact_command(cmd: str) -> str:
    """Redact an entire CLI command if it references a sensitive keyword."""
    return "[REDACTED]" if _SENSITIVE_CLI_PATTERN.search(cmd) else cmd


def _audit(tool_name: str, device_id: str, **details) -> None:
    """Greppable audit line for a device-modifying tool. Call only after the
    confirm/policy gate passes, right before the outbound device call."""
    detail_str = " ".join(f"{k}={v}" for k, v in details.items())
    log.info("AUDIT tool=%s device_id=%s %s", tool_name, device_id, detail_str)


def _check_cli_write(tool_name: str) -> dict | None:
    """Return an error dict if CLI write access is disabled, else return None."""
    if not cli_policy.cli_write_enabled():
        return client._err(
            f"{tool_name} sends write commands to the device. "
            "Set SLC_CLI_WRITE_ENABLED=true on the server to enable this tool."
        )
    return None


def _call_get(device_id: str, path: str) -> dict:
    try:
        session = _sessions.get_or_create(device_id)
    except CredentialError as exc:
        return client._err(str(exc))
    result = client.get(session, path)
    if not result["ok"] and result.get("status_code") == 401:
        _sessions.invalidate(device_id)
    return result


def _call_post(
    device_id: str, path: str, body: dict | None = None, timeout: float | None = None
) -> dict:
    try:
        session = _sessions.get_or_create(device_id)
    except CredentialError as exc:
        return client._err(str(exc))
    result = client.post(session, path, body, timeout) if timeout else client.post(session, path, body)
    if not result["ok"] and result.get("status_code") == 401:
        _sessions.invalidate(device_id)
    return result


def _call_put(device_id: str, path: str, body: dict | None = None) -> dict:
    try:
        session = _sessions.get_or_create(device_id)
    except CredentialError as exc:
        return client._err(str(exc))
    result = client.put(session, path, body)
    if not result["ok"] and result.get("status_code") == 401:
        _sessions.invalidate(device_id)
    return result


def _call_client(device_id: str, fn, *args) -> dict:
    """Run a client function with the device's session; drop the session on a 401."""
    try:
        session = _sessions.get_or_create(device_id)
    except CredentialError as exc:
        return client._err(str(exc))
    result = fn(session, *args)
    if not result["ok"] and result.get("status_code") == 401:
        _sessions.invalidate(device_id)
    return result


# Lines current SLC firmware accepts in /config/batch. Earlier firmware accepted other
# commands too (show, for example); current firmware rejects the whole batch with
# code INVALID_COMMAND when any line falls outside this list.
BATCH_ALLOWED_PATTERNS = (
    r"^set\s+",
    r"^admin\s+banner\s+",
    r"^admin\s+events\s+",
    r"^admin\s+ftp\s+",
    r"^admin\s+site\s+",
    r"^admin\s+system\s+",
    r"^admin\s+web\s+",
    r"^connect\s+global\s+",
)


def batch_unsupported_lines(commands: list[str]) -> list[str]:
    """Lines that firmware enforcing the batch allowlist rejects."""
    return [
        c.strip() for c in commands
        if c.strip() and not any(re.match(p, c.strip(), re.IGNORECASE) for p in BATCH_ALLOWED_PATTERNS)
    ]


def _batch(device_id: str, commands: list[str]) -> dict:
    return _call_client(device_id, client.post_batch, commands)


def _batch_rejected(result: dict) -> bool:
    return not result["ok"] and result.get("code") == "INVALID_COMMAND"


_PX_STATUS_UNAVAILABLE = (
    "This SLC firmware doesn't run show commands through the API, and reading the "
    "Percepxion client status over SSH failed: {reason} Run 'show px status' on the "
    "device CLI, or check the device in Percepxion."
)


def _open_cli(device_id: str) -> "ssh_cli.SlcCli":
    """An open SSH CLI session to the device, using its API credentials.

    Raises CredentialError or ssh_cli.SSHCLIError.
    """
    creds = _sessions._provider.get_credentials(device_id)
    return ssh_cli.SlcCli(creds["ip"], creds["username"], creds["password"]).open()


def _cli_show(device_id: str, command: str) -> dict:
    """Run one validated show command over SSH and return the envelope."""
    try:
        cli = _open_cli(device_id)
    except (CredentialError, ssh_cli.SSHCLIError) as exc:
        return client._err(str(exc), code="SSH_FAILED")
    try:
        output = cli.run(command)
    except ssh_cli.SSHCLIError as exc:
        return client._err(str(exc), code="SSH_FAILED")
    finally:
        cli.close()
    error = ssh_cli.cli_error(output)
    if error:
        return client._err(f"The device CLI refused '{command}': {error}", code="CLI_ERROR")
    return client._ok({"command": command, "output": output, "source": "ssh"})


def _px_status_ssh(device_id: str) -> dict:
    result = _cli_show(device_id, "show px status")
    if not result["ok"]:
        return client._err(
            _PX_STATUS_UNAVAILABLE.format(reason=result["error"]),
            result.get("status_code", 0),
            result.get("code", ""),
        )
    output = result["data"]["output"]
    return client._ok({
        "message": [output],
        "parsed": ssh_cli.parse_px_status(output),
        "source": "ssh",
    })


def _call_delete(device_id: str, path: str) -> dict:
    try:
        session = _sessions.get_or_create(device_id)
    except CredentialError as exc:
        return client._err(str(exc))
    result = client.delete(session, path)
    if not result["ok"] and result.get("status_code") == 401:
        _sessions.invalidate(device_id)
    return result


def _call_patch(device_id: str, path: str, body: dict | None = None) -> dict:
    try:
        session = _sessions.get_or_create(device_id)
    except CredentialError as exc:
        return client._err(str(exc))
    result = client.patch(session, path, body)
    if not result["ok"] and result.get("status_code") == 401:
        _sessions.invalidate(device_id)
    return result


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------

@write_tool
def configure_provider(provider: str) -> dict:
    """Switch the active credential provider and clear all cached sessions.
    Valid values: env, percepxion, vault, aws, azure, cyberark, command."""
    if REMOTE_TRANSPORT:
        # One process serves every remote client: one of them must not change where the
        # credentials for all of them come from. Set SLC_CREDENTIAL_PROVIDER instead.
        return client._err(
            "configure_provider is disabled on the HTTP transports. Set "
            "SLC_CREDENTIAL_PROVIDER in the server's environment and restart it."
        )
    valid = ("env", "percepxion", "vault", "aws", "azure", "cyberark", "command")
    if provider not in valid:
        return client._err(
            f"Invalid provider {provider!r}. Valid values: {', '.join(valid)}"
        )
    previous = os.environ.get("SLC_CREDENTIAL_PROVIDER")
    os.environ["SLC_CREDENTIAL_PROVIDER"] = provider
    try:
        new_provider = get_provider()
    except CredentialError as exc:
        if previous is None:
            os.environ.pop("SLC_CREDENTIAL_PROVIDER", None)
        else:
            os.environ["SLC_CREDENTIAL_PROVIDER"] = previous
        return client._err(f"Provider {provider!r} failed to initialize: {exc}")
    _sessions.set_provider(new_provider)
    return client._ok({"provider": provider, "sessions_cleared": True})


# ---------------------------------------------------------------------------
# Auth & Sessions
# ---------------------------------------------------------------------------

@write_tool
def logout_device(device_id: str) -> dict:
    """Invalidate the current API session token for the device."""
    return _call_delete(device_id, "/user/login")


@read_tool
def get_sessions(device_id: str) -> dict:
    """List all active sessions (web UI, API, WebTerm) on the device."""
    return _call_get(device_id, "/sessions")


@read_tool
def get_session(device_id: str, session_id: str) -> dict:
    """Get details for a specific active session by session ID."""
    return _call_get(device_id, f"/sessions/{session_id}")


@write_tool
def terminate_session(device_id: str, session_id: str, confirm: bool = False) -> dict:
    """Forcibly terminate an active session by session ID. Requires confirm=True."""
    if not confirm:
        return {"ok": False, "error": "Set confirm=True to terminate this session."}
    return _call_delete(device_id, f"/sessions/{session_id}")


# ---------------------------------------------------------------------------
# System
# ---------------------------------------------------------------------------

@read_tool
def get_system_status(device_id: str) -> dict:
    """Get system status for an SLC device."""
    return _call_get(device_id, "/system/status")


@read_tool
def get_system_version(device_id: str) -> dict:
    """Get firmware and software version information for an SLC device."""
    return _call_get(device_id, "/system/version")


@read_tool
def get_system_identity(device_id: str) -> dict:
    """Get device identity: hostname, description, contact, location."""
    return _call_get(device_id, "/system/identity")


IDENTITY_FIELDS = ("hostname", "site_tag", "rack_row", "rack_cluster", "rack")


@write_tool
def update_system_identity(
    device_id: str,
    hostname: str | None = None,
    site_tag: str | None = None,
    rack_row: int | None = None,
    rack_cluster: int | None = None,
    rack: int | None = None,
    confirm: bool = False,
) -> dict:
    """Update the device's hostname, site tag or rack location. Requires confirm=True.

    Pass only the fields you want to change; at least one is required. The device
    takes the whole identity in one write, so the tool reads the current values
    and sends them back with your changes. rack_row, rack_cluster and rack are
    1-999. device_id and serial_number are read-only.
    """
    if not confirm:
        return {"ok": False, "error": "Set confirm=True to update system identity."}
    changes = {
        k: v for k, v in {
            "hostname": hostname, "site_tag": site_tag, "rack_row": rack_row,
            "rack_cluster": rack_cluster, "rack": rack,
        }.items() if v is not None
    }
    if not changes:
        return client._err(
            "Pass at least one of hostname, site_tag, rack_row, rack_cluster or rack."
        )
    current = _call_get(device_id, "/system/identity")
    if not current["ok"]:
        return current
    data = current.get("data") or {}
    body: dict = {}
    for field in IDENTITY_FIELDS:
        value = changes.get(field, data.get(field))
        if field.startswith("rack") and isinstance(value, str) and value.strip().isdigit():
            value = int(value)
        if value is not None:
            body[field] = value
    _audit("update_system_identity", device_id, fields=sorted(changes))
    return _call_post(device_id, "/system/identity", body)


@write_tool
def reboot_device(device_id: str, confirm: bool = False) -> dict:
    """Reboot the device. Requires confirm=True.

    Returns 400 if a firmware update is in progress. The account needs the Reboot &
    Shutdown right (full administrator rights before firmware 9.8.0.0). The device can
    also refuse with code NOT_ALLOWED while managed devices have critical work in
    progress or scheduled soon. The device will be unreachable for approximately 60-90 seconds
    while it restarts.
    """
    if not confirm:
        return {"ok": False, "error": "Set confirm=True to reboot the device."}
    _audit("reboot_device", device_id)
    return _call_post(device_id, "/system/reboot", {})


@read_tool
def get_ztp_status(device_id: str) -> dict:
    """Get Zero Touch Provisioning status for an SLC device."""
    return _call_get(device_id, "/system/ztp")


_NEEDS_9_8 = "{} needs SLC9000 firmware 9.8.0.0 or later; this device doesn't have it."

# What POST /tpm/action accepts. Zeroize and decommission are deliberately not tools.
TPM_CHECKS = ("info", "selftest", "selftest_full", "health", "health_full", "partstate", "config")


@read_tool
def get_tpm_status(device_id: str) -> dict:
    """Get the state of the SLC's security chip (TPM) and its encrypted configuration storage.

    Returns data.tpm: present, firmware, manufacturer, model, partition_state,
    config_partition (Encrypted or Non-Encrypted), health_ok, health_message,
    degraded_mode, degraded_reason and degraded_notice. In degraded mode the device
    refuses firmware updates. Needs SLC9000 firmware 9.8.0.0 or later and an
    administrator account.
    """
    result = _call_get(device_id, "/tpm/status")
    if result.get("status_code") == 404:
        return client._err(_NEEDS_9_8.format("get_tpm_status"), 404)
    return result


@read_tool
def run_tpm_check(device_id: str, check: str = "health") -> dict:
    """Run one diagnostic on the SLC's security chip (TPM) and return its output lines.

    check: health (default) or health_full; selftest or selftest_full; info (chip
    details); partstate (state of the encrypted storage); config (whether the
    configuration is stored encrypted). None of them changes the configuration; the
    device writes health and self-test runs to its audit log. Needs SLC9000 firmware
    9.8.0.0 or later and an administrator account.
    """
    check = (check or "").strip().lower()
    if check not in TPM_CHECKS:
        return client._err(f"check must be one of: {', '.join(TPM_CHECKS)}.")
    result = _call_post(device_id, "/tpm/action", {"action": check})
    if result.get("status_code") == 404:
        return client._err(_NEEDS_9_8.format("run_tpm_check"), 404)
    return result


# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------

@read_tool
def get_network_interfaces(device_id: str) -> dict:
    """Get all network interface configurations and status for an SLC device."""
    return _call_get(device_id, "/network/interfaces")


# ---------------------------------------------------------------------------
# Ports & Connections
# ---------------------------------------------------------------------------

# Discovery states that hold a port until someone reviews it (review_port_discovery).
HELD_PORT_STATES = ("Quarantine", "Error")
_PORT_STATE_RETRIES = 3
_PORT_STATE_RETRY_WAIT = 2.0


def _port_list(result: dict) -> list | None:
    """The ports in a /ports answer, or None when the answer has no port list."""
    ports = (result.get("data") or {}).get("ports")
    return ports if isinstance(ports, list) else None


@read_tool
def get_slc_ports(
    device_id: str,
    status_filter: str | None = None,
    held_only: bool = False,
) -> dict:
    """Get the serial device ports of an SLC and their status.

    Each port carries its name, signal states, byte and error counters, status (such as
    "Idle", "Direct to SSH" or "Managed") and the attached managed device (md_type,
    md_name). From SLC9000 firmware 9.8.0.0 it also carries what serial discovery found:
    cd, discovery_state (Disconnected, Identifying, Partially Identified, Identified,
    Unidentified, Authenticating, Managed, Quarantine or Error; Unknown for a moment
    between states, or when the SLC couldn't read the state; "User Driven" with
    discovery off), discovery_event (why a port is in Authenticating, Quarantine or
    Error), discovery_vendor, discovery_os, discovery_model, discovery_hostname,
    discovery_conf_score and discovery_update_time. Unidentified is normal for servers,
    PDUs and other devices that discovery doesn't classify. Empty values are the text
    "null". The list holds only the ports the account may use.

    status_filter: keep ports whose status or discovery_state contains this text, in
        any letter case, for example "SSH", "Idle" or "Unidentified". An Unidentified or
        Identified port has the status Idle, so its state is only in discovery_state.
    held_only: keep only ports in Quarantine or Error, which wait for
        review_port_discovery. Needs firmware 9.8.0.0 or later.

    A filtered answer lists ports whose state is Unknown in unknown_state_ports: they may
    match too, so ask again.
    """
    result = _call_get(device_id, "/ports")
    if not result["ok"] or not (status_filter or held_only):
        return result
    unreadable = client._err(
        "The device's port list couldn't be read, so the ports can't be filtered. "
        "Call get_slc_ports without a filter to see the raw answer."
    )
    ports = _port_list(result)
    # The SLC reports every state as Unknown when its discovery service doesn't answer it
    # in time. A filtered answer would then say that no port matches.
    for _ in range(_PORT_STATE_RETRIES):
        if not ports or not all(p.get("discovery_state") == "Unknown" for p in ports):
            break
        time.sleep(_PORT_STATE_RETRY_WAIT)
        result = _call_get(device_id, "/ports")
        if not result["ok"]:
            return result
        ports = _port_list(result)
    if ports is None:
        return unreadable
    unknown = [p.get("id") for p in ports if p.get("discovery_state") == "Unknown"]
    if held_only:
        if ports and not any("discovery_state" in p for p in ports):
            return client._err(
                "This SLC reports no discovery state for its ports. held_only needs SLC9000 "
                "firmware 9.8.0.0 or later."
            )
        if unknown and len(unknown) == len(ports):
            return client._err(
                "The SLC couldn't read its discovery states just now (every port shows "
                "Unknown), so held ports can't be listed. Try again in a few seconds."
            )
        ports = [p for p in ports if p.get("discovery_state") in HELD_PORT_STATES]
    if status_filter:
        # The device's own status_filter reads only the status, never the discovery state.
        text = status_filter.strip().lower()
        ports = [
            p for p in ports
            if text in str(p.get("status") or "").lower()
            or text in str(p.get("discovery_state") or "").lower()
        ]
    data = {"total_ports": len(ports), "ports": ports}
    if unknown:
        data["unknown_state_ports"] = unknown
    return client._ok(data)


@read_tool
def get_slc_port(device_id: str, port_id: str) -> dict:
    """Get status for a single serial port on an SLC device.
    port_id: port number as a string, e.g. '1' or '16'. Returns the fields that
    get_slc_ports describes."""
    return _call_get(device_id, f"/ports/{port_id}/status")


@read_tool
def get_connections(device_id: str) -> dict:
    """Get all active connections on an SLC device."""
    return _call_get(device_id, "/connections")


@read_tool
def get_managed_devices(device_id: str) -> dict:
    """Get the managed device records an SLC holds.

    The list can include records of devices that are no longer attached. For what is
    attached now, read get_slc_ports: discovery_state Managed, with md_name.
    last_operation is a display name such as "Pull Running Config" or "Device Reboot"
    from firmware 9.8.0.0 (earlier firmware returned names such as pull_config).
    """
    return _call_get(device_id, "/managed_devices")


@read_tool
def get_managed_device(device_id: str, managed_device_id: str) -> dict:
    """Get status of a single managed device connected to an SLC device."""
    return _call_get(device_id, f"/managed_devices/{managed_device_id}/status")


# ---------------------------------------------------------------------------
# Cellular
# ---------------------------------------------------------------------------

@read_tool
def get_cellular_status(device_id: str) -> dict:
    """Get cellular modem status for an SLC device.

    Returns current modem state including: firmware_revision, signal_strength, imei,
    iccid, model, serial_number, roaming_status, uptime, state, band, apn.

    carrier_ipv4_address and carrier_ipv6_address (firmware 9.8.0.0 and later) are the
    addresses the carrier assigned. ipv4_address, ipv4_mask, ipv6_global and
    ipv6_static are the internal USB link between the SLC and an NTC modem, not the
    address on the cellular network.
    """
    return _call_get(device_id, "/cellular/status")


# ---------------------------------------------------------------------------
# Firmware
# ---------------------------------------------------------------------------

@read_tool
def get_firmware_version(device_id: str) -> dict:
    """Get installed firmware version for an SLC device."""
    return _call_get(device_id, "/firmware/version")


@read_tool
def get_firmware_update_status(device_id: str) -> dict:
    """Get the status of an in-progress or completed firmware update.

    Returns data.status (none, downloading, updating, completed or error)
    and data.message, the lines of the update log so far.
    """
    result = _call_get(device_id, "/firmware/update_status")
    data = result.get("data")
    if result["ok"] and isinstance(data, dict) and isinstance(data.get("raw"), str):
        return client._ok(_parse_update_status(data["raw"]))
    return result


def _parse_update_status(text: str) -> dict:
    """An update status that isn't valid JSON. While an update runs, and after it until the
    device restarts, SLC firmware puts the log lines in the message list without quotes."""
    status = re.search(r'"status"\s*:\s*"([^"]*)"', text)
    body = re.search(r'"message"\s*:\s*\[(.*)\]', text, re.DOTALL)
    if not body:
        return {"raw": text}
    lines = [line.strip().rstrip(",").strip('"') for line in body.group(1).splitlines()]
    return {
        "status": status.group(1) if status else "unknown",
        "message": [line for line in lines if line],
    }


@read_tool
def check_firmware_updates(device_id: str) -> dict:
    """Check for available firmware updates on an SLC device."""
    return _call_get(device_id, "/firmware/check")


@read_tool
def get_firmware_bootbank(device_id: str) -> dict:
    """Get the active firmware boot bank (1 or 2). The device boots from the active bank."""
    return _call_get(device_id, "/firmware/bootbank")


@write_tool
def set_firmware_bootbank(device_id: str, bank: int, confirm: bool = False) -> dict:
    """Set the firmware boot bank for next reboot (1 or 2). Requires confirm=True.

    Change takes effect after the next reboot. Use reboot_device to apply immediately.
    """
    if not confirm:
        return {"ok": False, "error": "Set confirm=True to change the boot bank."}
    return _call_put(device_id, "/firmware/bootbank", {"bank": bank})


_FIRMWARE_KEY = re.compile(r"^[0-9A-Fa-f]{32}$")


def _url_file_name(url: str) -> str:
    """The file name from a URL's path, for logs: never its host credentials, query or fragment."""
    path = urlsplit(url).path
    return path.rsplit("/", 1)[-1] or "(none)"


@write_tool
def firmware_update(
    device_id: str,
    file_url: str,
    key: str,
    preserveconfig: bool = True,
    reboot_after_update: bool = False,
    description: str = "",
    confirm: bool = False,
) -> dict:
    """Update the device firmware from a URL. Requires confirm=True.

    file_url: http(s) URL of the firmware file, for example
    https://files.example.com/slc9update-x.x.x.xRx.tgz. The device downloads it.
    key: the 32-character checksum published with the firmware file.
    preserveconfig=True (default) copies the running configuration into the updated
    bank; False starts the updated bank from factory defaults.
    reboot_after_update=False (default) leaves the device on its current firmware
    until it reboots.
    description: optional note recorded with the update.

    The device refuses with code NOT_ALLOWED while its TPM is degraded or while
    managed devices have critical work in progress or scheduled soon.
    Monitor progress with get_firmware_update_status and get_firmware_log.
    """
    if not confirm:
        return {"ok": False, "error": "Set confirm=True to initiate firmware update."}
    if not file_url.lower().startswith(("http://", "https://")):
        return client._err("file_url must be an http:// or https:// URL.")
    if not _FIRMWARE_KEY.match(key or ""):
        return client._err("key must be the 32-character checksum published with the firmware file.")
    data = {
        "description": description,
        "key": key,
        "file_url": file_url,
        "reboot_after_update": reboot_after_update,
        "preserveconfig": preserveconfig,
    }
    _audit(
        "firmware_update",
        device_id,
        file=_url_file_name(file_url),
        preserveconfig=preserveconfig,
        reboot_after_update=reboot_after_update,
    )
    # The API documents multipart/form-data with a JSON "data" field; current firmware
    # rejects a multipart request without a browser Referer and accepts the same
    # parameters as a JSON body.
    return _call_post(device_id, "/firmware/update", data)


@read_tool
def get_firmware_log(device_id: str) -> dict:
    """Get the log from the most recent firmware update operation."""
    return _call_get(device_id, "/firmware/log")


# ---------------------------------------------------------------------------
# Config Management
# ---------------------------------------------------------------------------

@write_tool
def save_config(
    device_id: str,
    config_record: list[dict] | None = None,
    confirm: bool = False,
) -> dict:
    """Write configuration records to the device. Requires confirm=True.

    config_record: records in the form export_config_for_edit returns, each with a name
    and a field list of name and value. Include only the records and fields you want to
    change; other keys, such as labels and ranges, are dropped. Export a record, change
    a value, and pass it here. A record that still holds a "<redacted>" value is
    refused: leave that field out to keep the stored secret.

    The device skips a record with an invalid value and saves the rest. It then answers
    with an error (code VALIDATION_FAILED) that names each record it didn't save.

    There is no separate save step on an SLC: it stores each change as it's applied,
    apply_config_commands included. Without config_record there is nothing to write, and
    the tool says so without contacting the device.

    Writing records needs SLC_CLI_WRITE_ENABLED=true, like apply_config_commands. The
    tool refuses when the server sets SLC_CLI_DENY_COMMANDS or SLC_CLI_PERMIT_COMMANDS:
    those lists match commands and can't be checked against records.
    """
    if not confirm:
        return client._err(
            "save_config writes to device storage. Call again with confirm=True to proceed."
        )
    if not config_record:
        return client._ok({
            "saved": 0,
            "note": "Nothing to write. The SLC stores configuration changes as they are "
                    "applied, so no separate save is needed. Pass config_record to change settings.",
        })
    guard = _check_cli_write("save_config")
    if guard:
        return guard
    if cli_policy.command_lists_configured():
        return client._err(
            "save_config is off because this server limits CLI commands with "
            "SLC_CLI_DENY_COMMANDS or SLC_CLI_PERMIT_COMMANDS, and configuration records "
            "can't be checked against those lists. Use apply_config_commands."
        )
    try:
        records = px.save_records(config_record)
    except ValueError as exc:
        return client._err(str(exc))
    _audit(
        "save_config", device_id,
        fields=[f"{r['name']}.{f['name']}" for r in records for f in r["field"]],
    )
    return _call_post(device_id, "/config/save", {"config_record": records})


@read_tool
def export_config_commands(device_id: str) -> dict:
    """Export device configuration as a list of CLI commands that can be replayed.

    Useful for backup, drift detection, or applying config to another device via
    apply_config_commands.
    """
    return _call_get(device_id, "/config/commands")


@write_tool
def apply_config_commands(device_id: str, commands: list[str], confirm: bool = False) -> dict:
    """Apply a list of CLI configuration commands to the device. Requires confirm=True.

    The commands run in one batch, synchronously. Current SLC firmware accepts only
    set commands and the admin banner, admin events, admin ftp, admin site, admin
    system, admin web and connect global commands in a batch, and rejects the whole
    batch (code INVALID_COMMAND) if any line falls outside that list; nothing runs.
    Earlier firmware also ran other commands, show included. Commands that prompt
    for input can't run in a batch.

    On success, data.message holds one entry per command with the text it printed
    (empty for most set commands). A batch can report success while one command
    printed an error, so read the entries. On a rejected batch the result lists the lines outside the allowlist
    in unsupported_commands.

    The server's CLI policy applies first: write commands need
    SLC_CLI_WRITE_ENABLED=true, and the deny list always applies.

    Example: apply_config_commands(device_id, ["set network host slc-1"])
    """
    if not confirm:
        return {"ok": False, "error": "Set confirm=True to apply configuration commands."}
    for cmd in commands:
        try:
            cli_policy.check_command(cmd)
        except CLIPolicyViolation as exc:
            return client._err(str(exc))
    _audit(
        "apply_config_commands",
        device_id,
        commands=[_redact_command(c) for c in commands],
    )
    result = _batch(device_id, commands)
    if _batch_rejected(result):
        result["unsupported_commands"] = batch_unsupported_lines(commands)
        result["error"] = (
            "The device rejected the batch, so no command ran: " + result["error"].rstrip(".")
            + ". This firmware accepts only set commands and the admin banner, events, ftp,"
            " site, system and web and connect global commands in a batch."
        )
    return result


@write_tool
def restore_config_baseline(device_id: str, confirm: bool = False) -> dict:
    """Restore the bootstrap configuration saved on the device, then reboot. Requires confirm=True.

    The device reboots by itself after the restore, so it's unreachable for a minute or
    two. Returns an error if the device has no bootstrap configuration to restore.
    """
    if not confirm:
        return {"ok": False, "error": "Set confirm=True to restore baseline configuration."}
    return _call_post(device_id, "/config/baseline", {})


def _config_edit(device_id: str, groups: list[str]) -> dict:
    """POST /config/edit for the named groups, parsed into {"config_record": [...]}."""
    body = {"selected_config_groups": [{"name": g} for g in groups]}
    result = _call_post(device_id, "/config/edit", body)
    if not result["ok"]:
        return result
    try:
        data = px.parse_config_edit(result.get("data"))
    except ValueError as exc:
        return client._err(str(exc), code="PARSE_ERROR")
    return client._ok(data)


@read_tool
def export_config_for_edit(device_id: str, groups: list[str] | None = None) -> dict:
    """Export configuration records with their current values and valid ranges.

    Each record groups the editable fields for one settings page (for example
    etheth, servssh, snmp, consoleflow for Percepxion). Each field carries its
    value, type, label and allowed values or range.

    With no groups, returns an index of record names and labels (data.groups), which
    is small; pass the names you need in groups. groups=["ALLGROUPS"] returns every
    record, which runs to hundreds of kilobytes. Field values that look like
    passwords, secrets or keys are redacted. Apply changes with save_config (records)
    or apply_config_commands (CLI commands).
    """
    names = list(groups or [])
    bad = [g for g in names if not px.valid_group_name(g)]
    if bad:
        return client._err(f"Invalid config group name(s): {', '.join(bad)}")
    result = _config_edit(device_id, names or [px.CONFIG_GROUP_ALL])
    if not result["ok"]:
        return result
    records = result["data"]["config_record"]
    if not names:
        return client._ok({"groups": px.group_index(records)})
    return client._ok({"config_record": px.redact_records(records)})


# A factory reset took about 50 seconds to answer in tests, or restarted before it did.
_RESET_TIMEOUT = 120


@write_tool
def factory_reset(
    device_id: str,
    confirm: str = "",
    managed_device_data: bool = False,
    containers: bool = False,
) -> dict:
    """Reset the device configuration to factory defaults and reboot. Irreversible.

    Pass confirm='FACTORY RESET' (exact string) to execute. The sysadmin password goes
    back to the one unique to the device, so make sure you know it, and the SSH host
    keys and web certificate go back to the originals. The device keeps the same
    address only if DHCP gives it the same one.

    managed_device_data=True also erases managed devices and their data, and
    containers=True also erases container data on the running boot bank. Both need
    SLC9000 firmware 9.8.0.0 or later and default to False, which keeps that data. With
    9.8.0.0 on both boot banks, erasing managed device data also erases some of it on
    the other bank: save that bank's configuration first.

    The device refuses while managed devices have critical work in progress or scheduled
    soon.
    """
    if confirm != "FACTORY RESET":
        return {"ok": False, "error": "Pass confirm='FACTORY RESET' (exact string) to execute factory reset."}
    body = {}
    if managed_device_data:
        body["managed_device_data"] = True
    if containers:
        body["containers"] = True
    _audit("factory_reset", device_id, managed_device_data=managed_device_data, containers=containers)
    result = _call_post(device_id, "/config/factory_reset", body, timeout=_RESET_TIMEOUT)
    if not result["ok"] and "timed out" in str(result.get("error")):
        return client._err(
            "The device accepted the connection but didn't answer in time. The reset has "
            "probably started: a device can restart before it answers. Don't send it again. "
            "Wait two minutes, then sign in with the factory sysadmin password to check.",
            code="NO_ANSWER",
        )
    return result


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------

@read_tool
def get_sysadmin_user(device_id: str) -> dict:
    """Get sysadmin account configuration (password policy, dialback settings)."""
    return _call_get(device_id, "/users/sysadmin")


@write_tool
def update_sysadmin_user(device_id: str, new_password: str, confirm: bool = False) -> dict:
    """Change the sysadmin password. Requires confirm=True.

    The password is the only sysadmin attribute the API can change. The device applies
    its own password rules, reuse included, and returns an error when it refuses one.
    Update the credential provider afterwards: the server keeps using the old password
    for new logins until then.
    """
    if not confirm:
        return {"ok": False, "error": "Set confirm=True to change the sysadmin password."}
    if not new_password:
        return client._err("new_password must not be empty.")
    _audit("update_sysadmin_user", device_id, password_changed=True)
    return _call_patch(device_id, "/users/sysadmin", {"new_password": new_password})


# ---------------------------------------------------------------------------
# Percepxion Client
# ---------------------------------------------------------------------------

@read_tool
def get_px_status(device_id: str) -> dict:
    """Get Percepxion client status on the device.

    Returns client enable state, connection status, server URL, and last heartbeat
    as 'show px status' output in data.message. This is always allowed regardless of
    SLC_CLI_WRITE_ENABLED.

    Current SLC firmware doesn't run show commands through the API. There the tool
    reads the same output over SSH (data.source is "ssh") and adds data.parsed:
    client_status, running, registered_to, server_version, registered_at,
    messaging_connected_at and status_sent_at. SSH uses the device's API
    credentials and checks the host key (see SLC_SSH_HOST_KEY_POLICY).
    """
    result = _batch(device_id, ["show px status"])
    if _batch_rejected(result):
        return _px_status_ssh(device_id)
    if result["ok"]:
        messages = (result.get("data") or {}).get("message", [])
        text = "\n".join(messages) if isinstance(messages, list) else str(messages)
        result["data"]["parsed"] = ssh_cli.parse_px_status(text)
        result["data"]["source"] = "api"
    return result


def _px_show(device_id: str, command: str) -> dict:
    """A 'show px ...' command through the API batch, or over SSH where the batch
    refuses show commands. Returns data.output and data.source."""
    result = _batch(device_id, [command])
    if _batch_rejected(result):
        return _cli_show(device_id, command)
    if not result["ok"]:
        return result
    messages = (result.get("data") or {}).get("message", [])
    text = "\n".join(messages) if isinstance(messages, list) else str(messages)
    return client._ok({"command": command, "output": text, "source": "api"})


def _px_settings(device_id: str) -> dict:
    result = _config_edit(device_id, [px.PX_CONFIG_GROUP])
    if not result["ok"]:
        return result
    for record in result["data"]["config_record"]:
        if record.get("name") == px.PX_CONFIG_GROUP:
            return client._ok(px.px_settings(record))
    return client._err("The device returned no Percepxion settings record.", code="PARSE_ERROR")


@read_tool
def get_px_settings(device_id: str) -> dict:
    """Read the Percepxion client settings on the device, as structured fields.

    Returns connect_to ("cloud" or "onpremise"), the active server block and both the
    cloud and onpremise blocks (host, port, https, validate_certificates, messaging),
    device_id, serial_number, device_name, device_description,
    configuration_version, the status and firmware/config check intervals, the
    update, reboot, remote-connection and audit-log flags, the Web Terminal
    timeouts, and proxy settings without the password. Reads the REST API only.

    Whether the client is running isn't included: read it with get_px_status.
    """
    return _px_settings(device_id)


@read_tool
def test_px_connection(device_id: str) -> dict:
    """Test the device's connection to its active Percepxion registration host.

    Runs 'show px connecttest' on the device (through the API, or over SSH where the
    API refuses show commands) and returns data.parsed: target, dns_resolved,
    addresses, tcp_connected, tls_version, certificate_subject,
    certificate_expires, http_status, proxy_used, reachable and error, plus the raw
    output in data.output. Any HTTP answer, 404 included, means the host is
    reachable.

    The device runs this test without checking the server certificate, so it can't
    show a certificate validation failure (certificate_validation_tested is false).
    """
    result = _px_show(device_id, "show px connecttest")
    if not result["ok"]:
        return result
    result["data"]["parsed"] = px.parse_connecttest(result["data"]["output"])
    return result


_PX_MODES = ("cloud", "onpremise")
_HOSTNAME = re.compile(r"^(https?://)?[A-Za-z0-9.-]{1,253}(:\d{1,5})?/?$")


@read_tool
def check_px_enrollment(
    device_id: str,
    expected_mode: str | None = None,
    expected_host: str | None = None,
    run_connection_test: bool | None = None,
) -> dict:
    """Diagnose why a device isn't managed in Percepxion, and say where the fix lives.

    Use it when the Percepxion MCP server can't find a device, shows it Down, or
    shows it in no organization. Reads the client settings, the client status and,
    when the client isn't registered (or run_connection_test is true), the
    connection test. Optionally checks the unit against the instance it should use:
    expected_mode ("cloud" or "onpremise") and expected_host (the registration
    host, e.g. api.percepxion.ai).

    Returns data.verdict, one of HEALTHY, NO_DEVICE_ID, WRONG_INSTANCE,
    CLIENT_NOT_RUNNING, UNREACHABLE, NOT_REGISTERED, NO_TENANT or NOT_CONNECTED;
    data.fix_on ("slc", "percepxion", "lpm" or null); data.next_step; the
    settings, status and test results it used; and data.import_payload (device_id,
    serial_num, device_name, device_description), ready for the Percepxion MCP
    server's import_and_assign_devices. On-premises, assign the device to its
    organization before it registers, or it comes up without one.

    Read-only: it changes nothing on the device.
    """
    if expected_mode is not None and expected_mode not in _PX_MODES:
        return client._err("expected_mode must be 'cloud' or 'onpremise'.")
    if expected_host is not None and not _HOSTNAME.match(expected_host.strip()):
        return client._err("expected_host must be a host name, e.g. api.percepxion.ai.")

    settings_result = _px_settings(device_id)
    if not settings_result["ok"]:
        return settings_result
    settings = settings_result["data"]

    status_result = get_px_status(device_id)
    if not status_result["ok"]:
        return status_result
    status = status_result["data"].get("parsed") or {}

    run_test = run_connection_test
    if run_test is None:
        run_test = bool(status.get("running")) and not status.get("registered")
    connecttest = None
    connecttest_error = None
    if run_test:
        test_result = test_px_connection(device_id)
        if test_result["ok"]:
            connecttest = test_result["data"]["parsed"]
        else:
            connecttest_error = test_result.get("error")

    verdict = px.enrollment_verdict(
        settings, status, connecttest,
        expected_mode=expected_mode, expected_host=expected_host,
    )
    data = {
        **verdict,
        "connect_to": settings.get("connect_to"),
        "active_server": settings.get("active"),
        "status": {
            k: status.get(k)
            for k in (
                "running", "registered", "registered_mode", "registered_to",
                "tenant_assigned", "web_control_running", "registered_at",
                "messaging_connected_at", "status_sent_at", "server_version",
                "errors",
            )
            if k in status
        },
        "status_source": status_result["data"].get("source"),
        "import_payload": {
            "device_id": settings.get("device_id"),
            "serial_num": settings.get("serial_number"),
            "device_name": settings.get("device_name"),
            "device_description": settings.get("device_description"),
        },
    }
    if connecttest is not None:
        data["connection_test"] = connecttest
    if connecttest_error:
        data["connection_test_error"] = connecttest_error
    return client._ok(data)


@read_tool
def run_show_command(device_id: str, command: str) -> dict:
    """Run one read-only 'show' command on the device CLI over SSH and return its output.

    For status the REST API doesn't expose, such as 'show px status', 'show cli' or
    'show deviceport ...'. Only a single command starting with 'show' is accepted,
    using letters, digits, spaces and . _ - / : , = characters; the server's CLI
    policy (deny and permit lists) applies as well. SSH uses the device's API
    credentials and checks the host key (SLC_SSH_HOST_KEY_POLICY: strict by default,
    or tofu). Output paging must be off for the account.

    Returns data.output, the command's text without the echo and prompt. A command
    the CLI refuses returns an error with code CLI_ERROR.
    """
    try:
        cmd = ssh_cli.validate_show_command(command)
        cli_policy.check_command(cmd)
    except (ssh_cli.SSHCLIError, CLIPolicyViolation) as exc:
        return client._err(str(exc))
    return _cli_show(device_id, cmd)


_REVIEW_ACCEPT_PROMPT = re.compile(r"\[accept\] ?$")
_REVIEW_YES_PROMPT = re.compile(r"\[yes\] ?$")
_REVIEW_ACTIONS = ("accept", "reject", "clear")


@write_tool
def review_port_discovery(
    device_id: str,
    port: int,
    action: str,
    confirm: bool = False,
) -> dict:
    """Review a device port held in Quarantine or Error by serial discovery. Requires
    confirm=True and SLC_CLI_WRITE_ENABLED=true.

    Runs the SLC's port discovery review over SSH (the API has no route for it) and
    answers its prompt with the action you choose:
      accept  the port is in Quarantine because the device on it changed: accept the
              new device, so the port leaves Quarantine with it.
      reject  the same case: reject the new device and keep the previous one. Unplug
              the new device first: discovery restarts right away and signs in to
              the device it finds on the port.
      clear   the port is in Quarantine for another reason, or in Error: confirm the
              issue was resolved, so the state is cleared.
    If the device asks a different question than the action answers (for example
    accept on a port in Error), the tool cancels the review and returns an error with
    the device's reason, so nothing changes. A port that needs no review returns
    review_required=false.

    Check the port first: get_slc_port shows its discovery state and event, and
    run_show_command("show deviceport devices") lists every port.
    """
    if not confirm:
        return {"ok": False, "error": "Set confirm=True to review the port's discovery state."}
    guard = _check_cli_write("review_port_discovery")
    if guard:
        return guard
    action = (action or "").strip().lower()
    if action not in _REVIEW_ACTIONS:
        return client._err("action must be accept, reject or clear.")
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 96:
        return client._err("port must be a device port number from 1 to 96.")

    command = f"set deviceport port {port} discovery review"
    try:
        cli_policy.check_command(command)
    except CLIPolicyViolation as exc:
        return client._err(str(exc))
    try:
        cli = _open_cli(device_id)
    except (CredentialError, ssh_cli.SSHCLIError) as exc:
        return client._err(str(exc), code="SSH_FAILED")
    try:
        output, asked = cli.converse(command, _REVIEW_ACCEPT_PROMPT, _REVIEW_YES_PROMPT)
        if asked is None:
            error = ssh_cli.cli_error(output)
            if error:
                return client._err(f"The device CLI refused the review: {error}", code="CLI_ERROR")
            return client._ok({
                "port": port, "review_required": False, "output": output, "source": "ssh",
            })
        question = "accept" if asked is _REVIEW_ACCEPT_PROMPT else "yes"
        _audit("review_port_discovery", device_id, port=port, action=action, question=question)
        if question == "accept":
            if action == "clear":
                cancel = cli.answer("c")
                return client._err(
                    f"Port {port} is quarantined because the device on it changed, so it needs "
                    "accept or reject, not clear. The review was cancelled; nothing changed.",
                    code="ACTION_MISMATCH",
                ) | {"output": output + "\n" + cancel}
            final = cli.answer("a" if action == "accept" else "r")
        else:
            if action != "clear":
                cancel = cli.answer("no")
                return client._err(
                    f"Port {port} isn't waiting on a changed device (the device asks whether the "
                    f"issue was resolved), so it needs clear, not {action}. The review was "
                    "cancelled; nothing changed.",
                    code="ACTION_MISMATCH",
                ) | {"output": output + "\n" + cancel}
            final = cli.answer("yes")
    except ssh_cli.SSHCLIError as exc:
        return client._err(str(exc), code="SSH_FAILED")
    finally:
        cli.close()

    transcript = output + "\n" + final
    error = ssh_cli.cli_error(final)
    if error or not re.search(r"has been (accepted|rejected|cleared)", final):
        return client._err(
            f"The review didn't complete: {error or final.strip() or 'no confirmation from the device'}",
            code="CLI_ERROR",
        ) | {"output": transcript}
    return client._ok({
        "port": port, "review_required": True, "action": action,
        "output": transcript, "source": "ssh",
    })


@write_tool
def start_px_client(device_id: str, confirm: bool = False) -> dict:
    """Enable the Percepxion client. Requires confirm=True and SLC_CLI_WRITE_ENABLED=true.

    The client registers with the Percepxion cloud within ~30 seconds of starting.
    Use get_px_status to verify the connection.
    """
    if not confirm:
        return {"ok": False, "error": "Set confirm=True to start the Percepxion client."}
    guard = _check_cli_write("start_px_client")
    if guard:
        return guard
    return _batch(device_id, ["set px client enable"])


@write_tool
def stop_px_client(device_id: str, confirm: bool = False) -> dict:
    """Disable the Percepxion client. Requires confirm=True and SLC_CLI_WRITE_ENABLED=true.

    The client disconnects from Percepxion cloud. Shutdown takes 60-120 seconds.
    Use get_px_status to verify the client has stopped, on firmware that allows it.
    """
    if not confirm:
        return {"ok": False, "error": "Set confirm=True to stop the Percepxion client."}
    guard = _check_cli_write("stop_px_client")
    if guard:
        return guard
    return _batch(device_id, ["set px client disable"])


_PX_NOT_RUNNING = "Status of Client: not running"

# Wait used between restart steps; tests replace it.
_sleep = time.sleep


def _px_status_text(result: dict) -> str:
    messages = (result.get("data") or {}).get("message", [])
    return "\n".join(messages) if isinstance(messages, list) else str(messages)


@write_tool
def restart_px_client(
    device_id: str,
    confirm: bool = False,
    timeout_seconds: int = 120,
) -> dict:
    """Restart the Percepxion client. Requires confirm=True and SLC_CLI_WRITE_ENABLED=true.

    Sends disable, waits for the client to stop, then sends enable. Shutdown takes
    60-120 seconds in practice; timeout_seconds (default 120) bounds the wait.

    The tool polls 'show px status' every 5 seconds until the client reports it
    isn't running: through the API where the firmware runs show commands, otherwise
    over SSH (data.status_source says which). If neither works it waits the full
    timeout_seconds instead and reports stop_confirmed=false with the reason.

    The tool always sends enable once it has sent disable, also when a status poll
    fails or the client hasn't stopped by the timeout, so a failed restart doesn't
    leave the client off. Errors in that case say what happened.
    """
    if not confirm:
        return {"ok": False, "error": "Set confirm=True to restart the Percepxion client."}
    guard = _check_cli_write("restart_px_client")
    if guard:
        return guard
    timeout_seconds = max(5, int(timeout_seconds))

    # Probe first: the status read changes nothing, so an error here stops the
    # restart before the client is touched.
    probe = _batch(device_id, ["show px status"])
    cli = None
    ssh_problem = ""
    if probe["ok"]:
        can_poll = True
    elif _batch_rejected(probe):
        try:
            cli = _open_cli(device_id)
            cli.run("show px status")
            can_poll = True
        except (CredentialError, ssh_cli.SSHCLIError) as exc:
            if cli is not None:
                cli.close()
                cli = None
            can_poll = False
            ssh_problem = str(exc)
    else:
        return probe

    def poll() -> dict:
        if cli is None:
            return _batch(device_id, ["show px status"])
        try:
            return client._ok({"message": [cli.run("show px status")]})
        except ssh_cli.SSHCLIError as exc:
            return client._err(str(exc))

    try:
        return _restart_px(device_id, timeout_seconds, can_poll, poll, cli, ssh_problem)
    finally:
        if cli is not None:
            cli.close()


def _restart_px(device_id, timeout_seconds, can_poll, poll, cli, ssh_problem) -> dict:

    gate = _write_gate("restart_px_client")
    if gate:
        return gate
    disable_result = _batch(device_id, ["set px client disable"])
    if not disable_result["ok"]:
        return disable_result

    stopped = False
    problem = ""
    if can_poll:
        elapsed = 0
        while elapsed < timeout_seconds:
            _sleep(5)
            elapsed += 5
            status = poll()
            if not status["ok"]:
                problem = f"a status poll failed ({status['error']})"
                break
            if _PX_NOT_RUNNING in _px_status_text(status):
                stopped = True
                break
        else:
            problem = f"the client did not report stopped within {timeout_seconds}s"
    else:
        _sleep(timeout_seconds)

    gate = _write_gate("restart_px_client")
    if gate:
        gate["error"] = (
            "The Percepxion client was stopped but not started again: " + gate["error"]
            + " Start it with start_px_client once writes are on."
        )
        return gate
    enable_result = _batch(device_id, ["set px client enable"])
    if not enable_result["ok"]:
        enable_result["error"] = (
            "The Percepxion client was stopped, and starting it again failed: "
            + enable_result["error"] + " Start it with start_px_client."
        )
        return enable_result
    if problem:
        return client._err(
            f"Restart not confirmed: {problem}. The client was sent enable anyway; "
            "check its status before relying on it."
        )
    result = dict(enable_result)
    result["stop_confirmed"] = stopped
    result["status_source"] = ("ssh" if cli is not None else "api") if can_poll else "none"
    if not can_poll:
        result["note"] = (
            f"The client status couldn't be read through the API or over SSH "
            f"({ssh_problem}), so the tool waited {timeout_seconds}s between disable and "
            "enable. Confirm the client reconnected with get_px_status, in Percepxion, or "
            "with 'show px status' on the device CLI."
        )
    return result


# ---------------------------------------------------------------------------
# Transports
# ---------------------------------------------------------------------------

# Set by main() when an HTTP transport is used: configure_provider is then refused.
REMOTE_TRANSPORT = False


def build_http_app(
    transport: str,
    stateless_http: bool = False,
    allowed_hosts: list[str] | None = None,
    allowed_origins: list[str] | None = None,
    auth_token: str | None = None,
    validate_every_request: bool = False,
):
    """ASGI app for the remote transports.

    http: Streamable HTTP at /mcp. sse: legacy HTTP+SSE at /sse (messages under
    /messages/). both: one app serving both, so existing SSE clients keep working
    while new clients use Streamable HTTP. The Streamable HTTP app's lifespan
    starts the server lifespan and its session manager, which covers SSE too.

    auth_token adds bearer-token authentication to every route.
    validate_every_request makes the Host/Origin guard check every request
    (used for non-loopback binds) instead of FastMCP's loopback-only default.
    """
    from starlette.middleware import Middleware

    from slc_mcp.remote_security import HTTP_TRANSPORTS, BearerAuthMiddleware

    if transport not in HTTP_TRANSPORTS:
        raise ValueError(f"MCP_TRANSPORT must be stdio, http, sse or both, not {transport!r}")
    opts = {
        "allowed_hosts": allowed_hosts or None,
        "allowed_origins": allowed_origins or None,
        "host_origin_protection": True if validate_every_request else "auto",
        "middleware": [Middleware(BearerAuthMiddleware, token=auth_token)] if auth_token else None,
    }
    if transport == "sse":
        return mcp.http_app(path="/sse", transport="sse", **opts)
    app = mcp.http_app(path="/mcp", transport="http", stateless_http=stateless_http, **opts)
    if transport == "both":
        sse = mcp.http_app(path="/sse", transport="sse", **opts)
        app.router.routes.extend(sse.routes)
    return app


def main() -> None:
    """Run the server on the transport MCP_TRANSPORT names (stdio by default), then sign
    out of the devices it used."""
    try:
        _run()
    finally:
        _sessions.close_all()


def _run() -> None:
    global REMOTE_TRANSPORT
    from slc_mcp.remote_security import (
        RemoteConfigError,
        check_remote_settings,
        settings_from_env,
        transport_from_env,
    )

    try:
        cfg = transport_from_env()
        if cfg.transport in ("", "stdio"):
            mcp.run()
            return
        settings = settings_from_env(cfg.transport, cfg.host)
        check_remote_settings(settings)
        app = build_http_app(
            cfg.transport,
            stateless_http=cfg.stateless_http,
            allowed_hosts=settings.allowed_hosts,
            allowed_origins=settings.allowed_origins,
            auth_token=settings.token,
            validate_every_request=settings.remote_bind,
        )
    except (RemoteConfigError, ValueError) as e:
        log.error("refusing to start: %s", e)
        raise SystemExit(2) from e
    REMOTE_TRANSPORT = True

    import uvicorn

    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="info", lifespan="on")


if __name__ == "__main__":
    main()
