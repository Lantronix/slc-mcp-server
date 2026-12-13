"""Percepxion client settings, connection-test parsing and the enrollment check.

Pure functions over device output, so they can be tested without a device:

- parse_config_edit: the /config/edit response body
- px_settings: the 'consoleflow' config record as structured settings
- parse_connecttest: 'show px connecttest' output
- enrollment_verdict: one verdict from settings, status and an optional connection test
"""

from __future__ import annotations

import json
import re

PX_CONFIG_GROUP = "consoleflow"
CONFIG_GROUP_ALL = "ALLGROUPS"
_GROUP_NAME = re.compile(r"^[A-Za-z0-9_]{1,64}$")


def valid_group_name(name: str) -> bool:
    return bool(_GROUP_NAME.match(name or ""))


def parse_config_edit(body) -> dict:
    """The /config/edit response as {"config_record": [...]}.

    SLC firmware returns this body as text/plain without its outer braces
    ('"config_record": [...]'), so a JSON parser rejects it. Accepts the parsed
    dict, the raw text, or the fragment. Raises ValueError when none of these parse.
    """
    if isinstance(body, dict):
        if "config_record" in body:
            return body
        if isinstance(body.get("raw"), str):
            body = body["raw"]
        else:
            raise ValueError("The response has no config_record list.")
    text = (body or "").strip()
    for candidate in (text, "{" + text + "}", "{" + text.rstrip(",") + "}"):
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("config_record"), list):
            return data
    raise ValueError("The /config/edit response isn't readable as a config_record list.")


def group_index(records: list[dict]) -> list[dict]:
    """Name, label and location of each config record, without its fields."""
    return [
        {
            "name": r.get("name"),
            "label": r.get("record_name"),
            "category": r.get("record_category"),
            "subcategory": r.get("record_subcategory"),
            "fields": len(r.get("field") or []),
        }
        for r in records
    ]


_SECRET_FIELD = re.compile(r"(?i)(password|passwd|secret|key)$")


def redact_records(records: list[dict]) -> list[dict]:
    """Copies of the records with secret-looking field values removed."""
    out = []
    for record in records:
        copy = dict(record)
        fields = []
        for field in record.get("field") or []:
            f = dict(field)
            if _SECRET_FIELD.search(str(f.get("name", ""))) and "value" in f:
                f["value"] = REDACTED
            fields.append(f)
        copy["field"] = fields
        out.append(copy)
    return out


REDACTED = "<redacted>"


def save_records(records) -> list[dict]:
    """Records for /config/save: each record's name and its fields' names and values.

    Drops the labels, types and ranges that an export carries. Raises ValueError for a
    malformed record, or for a value the export redacted, which would otherwise
    replace the stored secret with the placeholder.
    """
    if not isinstance(records, list):
        raise ValueError("config_record must be a list of records.")
    out = []
    for record in records:
        name = record.get("name") if isinstance(record, dict) else None
        if not isinstance(name, str) or not valid_group_name(name) or name == CONFIG_GROUP_ALL:
            raise ValueError("Each record needs a valid config group name.")
        fields = []
        for field in record.get("field") or []:
            if not isinstance(field, dict) or not field.get("name") or "value" not in field:
                raise ValueError(f"Each field in {name} needs a name and a value.")
            if field["value"] == REDACTED:
                raise ValueError(
                    f"{field['name']} holds a redacted value. Leave the field out to keep "
                    "the stored one, or set a new value."
                )
            value = field["value"]
            fields.append({"name": str(field["name"]), "value": "" if value is None else str(value)})
        if not fields:
            raise ValueError(f"The {name} record has no fields to save.")
        out.append({"name": name, "field": fields})
    return out


def _flag(value) -> bool | None:
    text = str(value or "").strip().lower()
    if text in ("enable", "enabled", "yes", "on", "true"):
        return True
    if text in ("disable", "disabled", "no", "off", "false"):
        return False
    return None


def _int(value) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _text(value) -> str | None:
    text = str(value if value is not None else "").strip()
    if not text or text.lower() in ("<not set>", "<none>", "none"):
        return None
    return text


def _server_block(values: dict, prefix: str) -> dict:
    return {
        "host": _text(values.get(f"consoleflow_{prefix}reghost")),
        "port": _int(values.get(f"consoleflow_{prefix}regport")),
        "https": _flag(values.get(f"consoleflow_{prefix}https")),
        "validate_certificates": _flag(values.get(f"consoleflow_{prefix}cert")),
        "messaging": _flag(values.get(f"consoleflow_{prefix}mqtt")),
    }


def px_settings(record: dict) -> dict:
    """Structured Percepxion client settings from the 'consoleflow' config record.

    The proxy password is never included. 'client_enabled' is left out on purpose:
    the firmware reports this field as "Enabled" whether or not the client runs,
    so the client state comes from get_px_status instead.
    """
    values = {f.get("name"): f.get("value") for f in record.get("field") or []}
    connect = str(values.get("consoleflow_connect") or "").strip().lower()
    mode = "onpremise" if connect.startswith("on") else "cloud" if connect else None
    cloud = _server_block(values, "cl")
    onprem = _server_block(values, "op")
    return {
        "connect_to": mode,
        "active": onprem if mode == "onpremise" else cloud if mode == "cloud" else None,
        "cloud": cloud,
        "onpremise": onprem,
        "device_id": _text(values.get("consoleflow_devid")),
        "serial_number": _text(values.get("consoleflow_sn")),
        "device_name": _text(values.get("device_name")),
        "device_description": _text(values.get("device_description")),
        "configuration_version": _text(values.get("consoleflow_configversion")),
        "status_interval_minutes": _int(values.get("consoleflow_statusint")),
        "fw_config_check_hours": _int(values.get("consoleflow_fwcfgint")),
        "firmware_updates": _flag(values.get("consoleflow_fwupdate")),
        "configuration_updates": _flag(values.get("consoleflow_cfgupdate")),
        "reboot_after_firmware_update": _flag(values.get("consoleflow_reboot")),
        "allow_remote_connections": _flag(values.get("consoleflow_remoteconn")),
        "audit_log_messages": _flag(values.get("consoleflow_auditmsg")),
        "remote_access_cli_timeout_seconds": _int(values.get("consoleflow_clitimeout")),
        "remote_access_port_timeout_seconds": _int(values.get("consoleflow_dptimeout")),
        "proxy": {
            "enabled": _flag(values.get("consoleflow_useproxy")),
            "type": _text(values.get("consoleflow_proxytype")),
            "host": _text(values.get("consoleflow_proxyhost")),
            "port": _int(values.get("consoleflow_proxyport")),
            "login": _text(values.get("consoleflow_proxylogin")),
        },
    }


def parse_connecttest(output: str) -> dict:
    """Fields from 'show px connecttest' output (the device's curl run)."""
    result: dict = {
        "target": None,
        "dns_resolved": None,
        "addresses": [],
        "tcp_connected": False,
        "tls_version": None,
        "certificate_subject": None,
        "certificate_expires": None,
        "http_status": None,
        "proxy_used": False,
        "error": None,
        # The device runs curl with -k, so the test never checks the server
        # certificate the way the client does when validation is on.
        "certificate_validation_tested": False,
    }
    for raw in output.splitlines():
        line = raw.strip()
        m = re.search(r"Running '[^']*?(https?://\S+?)'", line)
        if m:
            result["target"] = m.group(1)
        if re.search(r"Host \S+ was resolved", line):
            result["dns_resolved"] = True
        m = re.match(r"\*\s+Trying (\S+?)(?::\d+)?\.\.\.", line)
        if m:
            # curl skips the "was resolved" line when it reuses a cached answer.
            if result["dns_resolved"] is None:
                result["dns_resolved"] = True
            if m.group(1) not in result["addresses"]:
                result["addresses"].append(m.group(1))
        m = re.match(r"\* IPv[46]: (.+)$", line)
        if m and m.group(1).strip().lower() != "(none)":
            for addr in (a.strip() for a in m.group(1).split(",")):
                if addr and addr not in result["addresses"]:
                    result["addresses"].append(addr)
        if re.search(r"Could not resolve (host|proxy)", line):
            result["dns_resolved"] = False
            result["error"] = line.lstrip("* ").strip()
        if re.search(r"(Established connection to|Connected to) ", line):
            result["tcp_connected"] = True
        if re.search(r"(?i)\b(socks|proxy)\b", line) and "Connection #" not in line:
            if re.search(r"(?i)(via proxy|proxy CONNECT|SOCKS\d? connect|Uses proxy)", line):
                result["proxy_used"] = True
        m = re.search(r"SSL connection using (TLSv[\d.]+)", line)
        if m:
            result["tls_version"] = m.group(1)
        m = re.match(r"\*\s+subject: (.+)$", line)
        if m:
            result["certificate_subject"] = m.group(1).strip()
        m = re.match(r"\*\s+expire date: (.+)$", line)
        if m:
            result["certificate_expires"] = m.group(1).strip()
        m = re.match(r"<?\s*HTTP/[\d.]+ (\d{3})", line)
        if m:
            result["http_status"] = int(m.group(1))
        if result["error"] is None and re.search(
            r"(?i)(Failed to connect|Connection (timed out|refused)|Operation timed out|"
            r"SSL routines|handshake failure|curl: \(\d+\))",
            line,
        ):
            result["error"] = line.lstrip("* ").strip()
    result["reachable"] = bool(result["tcp_connected"] and result["http_status"] is not None)
    return result


# Verdict codes and where the fix lives.
_FIX_ON = {
    "HEALTHY": None,
    "NO_DEVICE_ID": "lpm",
    "CLIENT_NOT_RUNNING": "slc",
    "WRONG_INSTANCE": "slc",
    "UNREACHABLE": "slc",
    "NOT_REGISTERED": "slc",
    "NO_TENANT": "percepxion",
    "NOT_CONNECTED": "slc",
}


def _norm_host(host: str | None) -> str:
    host = (host or "").strip().lower()
    host = re.sub(r"^https?://", "", host).split("/", 1)[0].split(":", 1)[0]
    return host[4:] if host.startswith("api.") else host


def enrollment_verdict(
    settings: dict,
    status: dict,
    connecttest: dict | None = None,
    expected_mode: str | None = None,
    expected_host: str | None = None,
) -> dict:
    """One verdict, where to fix it, and the next step.

    settings: px_settings(); status: ssh_cli.parse_px_status(); connecttest:
    parse_connecttest(), or None when it wasn't run.
    """
    active = settings.get("active") or {}
    mode = settings.get("connect_to")

    def verdict(code: str, step: str) -> dict:
        return {"verdict": code, "fix_on": _FIX_ON[code], "next_step": step}

    if not settings.get("device_id"):
        return verdict(
            "NO_DEVICE_ID",
            "The unit has no Percepxion Device ID. Provision one with Lantronix "
            "Provisioning Manager; the client can't register without it.",
        )
    if expected_mode and mode and expected_mode != mode:
        return verdict(
            "WRONG_INSTANCE",
            f"'Connect to' is {mode}, expected {expected_mode}. Change the connection "
            "mode and restart the client.",
        )
    if expected_host and _norm_host(active.get("host")) != _norm_host(expected_host):
        return verdict(
            "WRONG_INSTANCE",
            f"The active registration host is {active.get('host')}, expected "
            f"{expected_host}. Change it and restart the client.",
        )
    if not status.get("running"):
        return verdict(
            "CLIENT_NOT_RUNNING",
            "The Percepxion client isn't running. Start it (start_px_client), then "
            "check again.",
        )
    if not status.get("registered"):
        if connecttest is not None and not connecttest.get("reachable"):
            reason = connecttest.get("error") or (
                "name resolution failed" if connecttest.get("dns_resolved") is False
                else "no HTTP response"
            )
            return verdict(
                "UNREACHABLE",
                f"The registration host isn't reachable from the unit ({reason}). "
                "Check DNS, routing, firewall rules and proxy settings.",
            )
        step = (
            "The client runs but hasn't registered. Check the Device ID is imported "
            "in the target Percepxion project, and the unit's clock."
        )
        if active.get("validate_certificates"):
            step += (
                " Certificate validation is on: if the server uses a private CA, "
                "upload that CA on the unit (the connection test doesn't check "
                "certificates)."
            )
        return verdict("NOT_REGISTERED", step)
    if status.get("tenant_assigned") is False:
        return verdict(
            "NO_TENANT",
            "Registered, but Percepxion has the unit in no organization. Assign it to "
            "an organization in Percepxion (import_and_assign_devices), then restart "
            "the client.",
        )
    if not status.get("messaging_connected_at"):
        return verdict(
            "NOT_CONNECTED",
            "Registered, but messaging hasn't connected. Check outbound access to the "
            "messaging service, then restart the client.",
        )
    return verdict(
        "HEALTHY",
        "Registered and connected. If Percepxion still doesn't show the unit, it's in "
        "a project or organization outside your account's scope: search by Device ID "
        "with an account that can see all projects.",
    )
