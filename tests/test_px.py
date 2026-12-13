"""Percepxion client settings, connection test and enrollment check.

Fixtures in tests/fixtures/px are device output with identifiers replaced.
"""

import os
from unittest.mock import patch

import pytest

import slc_mcp.server as server
from slc_mcp import px, ssh_cli

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "px")


def _read(name: str) -> str:
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return f.read()


HEALTHY_EDIT = _read("registered_healthy_config_edit.txt")
HEALTHY_STATUS = _read("registered_healthy_status.txt")
HEALTHY_TEST = _read("registered_healthy_connecttest.txt")
NO_TENANT_EDIT = _read("registered_no_tenant_config_edit.txt")
NO_TENANT_STATUS = _read("registered_no_tenant_status.txt")
NO_TENANT_TEST = _read("registered_no_tenant_connecttest.txt")

REJECTED = {
    "ok": False,
    "error": "Unsupported command",
    "status_code": 400,
    "code": "INVALID_COMMAND",
}


def _record(fragment: str) -> dict:
    records = px.parse_config_edit(fragment)["config_record"]
    return next(r for r in records if r["name"] == "consoleflow")


def _settings(fragment: str = HEALTHY_EDIT) -> dict:
    return px.px_settings(_record(fragment))


# --- parse_config_edit -------------------------------------------------------

def test_parse_config_edit_accepts_the_braceless_fragment():
    assert HEALTHY_EDIT.lstrip().startswith('"config_record"')
    data = px.parse_config_edit(HEALTHY_EDIT)
    assert [r["name"] for r in data["config_record"]] == ["consoleflow"]


def test_parse_config_edit_accepts_raw_envelope_and_full_json():
    assert px.parse_config_edit({"raw": HEALTHY_EDIT})["config_record"]
    full = '{"config_record": [{"name": "x", "field": []}]}'
    assert px.parse_config_edit(full)["config_record"][0]["name"] == "x"
    assert px.parse_config_edit({"config_record": []}) == {"config_record": []}


@pytest.mark.parametrize("body", ["", "not json", {"status": 200}, '"other": []'])
def test_parse_config_edit_rejects_other_bodies(body):
    with pytest.raises(ValueError):
        px.parse_config_edit(body)


def test_redact_records_hides_secret_values_only():
    out = px.redact_records([_record(HEALTHY_EDIT)])[0]
    values = {f["name"]: f.get("value") for f in out["field"]}
    assert values["consoleflow_proxypassword"] == "<redacted>"
    assert values["consoleflow_clreghost"] == "api.percepxion.ai"


# --- px_settings -------------------------------------------------------------

def test_px_settings_structure():
    s = _settings()
    assert s["connect_to"] == "cloud"
    assert s["active"] == s["cloud"] == {
        "host": "api.percepxion.ai", "port": 443, "https": True,
        "validate_certificates": True, "messaging": True,
    }
    assert s["onpremise"]["host"] == "px.example.com"
    assert s["onpremise"]["validate_certificates"] is False
    assert s["device_id"] == "00204A0000000000000000000000TEST"
    assert s["serial_number"] == "0080A3000002"
    assert s["device_name"] == "SLC9000_0002"
    assert s["configuration_version"] is None
    assert s["status_interval_minutes"] == 2 and s["fw_config_check_hours"] == 24
    assert s["firmware_updates"] is True and s["reboot_after_firmware_update"] is False
    assert s["remote_access_cli_timeout_seconds"] == 600
    assert s["proxy"] == {"enabled": False, "type": "SOCKS5", "host": None, "port": 8080, "login": None}


def test_px_settings_never_carries_the_proxy_password_or_client_flag():
    s = _settings()
    flat = repr(s).lower()
    assert "password" not in flat
    assert "client_enabled" not in s


def test_px_settings_onpremise_mode_selects_onpremise_block():
    record = _record(HEALTHY_EDIT)
    for f in record["field"]:
        if f["name"] == "consoleflow_connect":
            f["value"] = "On-Premise"
    s = px.px_settings(record)
    assert s["connect_to"] == "onpremise"
    assert s["active"]["host"] == "px.example.com"


# --- parse_px_status ---------------------------------------------------------

def test_parse_px_status_healthy():
    p = ssh_cli.parse_px_status(HEALTHY_STATUS)
    assert p["running"] and p["registered"]
    assert p["registered_mode"] == "cloud" and p["registered_to"] == "percepxion.ai"
    assert p["tenant_assigned"] is True
    assert p["web_control_running"] is True
    assert p["messaging_connected_at"] and p["web_control_connected_at"]
    assert "errors" not in p


def test_parse_px_status_no_tenant():
    p = ssh_cli.parse_px_status(NO_TENANT_STATUS)
    assert p["registered"] and p["tenant_assigned"] is False
    assert p["telemetry_handshake_skipped_at"]
    assert p["web_control_running"] is False


def test_parse_px_status_onpremise_and_errors():
    text = (
        "Status of Client: running (registered to on-premise: px.example.com)\n"
        "  Registration failed at: 12/12/26 10:00\n"
    )
    p = ssh_cli.parse_px_status(text)
    assert p["registered_mode"] == "on-premise" and p["registered_to"] == "px.example.com"
    assert p["errors"] == ["Registration failed at: 12/12/26 10:00"]


def test_parse_px_status_running_not_registered():
    p = ssh_cli.parse_px_status("Status of Client: running (registering)\n")
    assert p["running"] and not p["registered"]
    assert p["client_detail"] == "registering"
    assert "tenant_assigned" not in p


# --- parse_connecttest -------------------------------------------------------

def test_parse_connecttest_reachable():
    t = px.parse_connecttest(HEALTHY_TEST)
    assert t["target"] == "https://api.percepxion.ai:443"
    assert t["dns_resolved"] is True  # inferred from "Trying", no "was resolved" line
    assert "203.0.113.10" in t["addresses"]
    assert t["tcp_connected"] and t["reachable"]
    assert t["tls_version"] == "TLSv1.3"
    assert t["certificate_subject"] == "CN=*.percepxion.ai"
    assert t["http_status"] == 404
    assert t["certificate_validation_tested"] is False
    assert t["error"] is None


def test_parse_connecttest_resolved_line_and_address_list():
    t = px.parse_connecttest(NO_TENANT_TEST)
    assert t["dns_resolved"] is True
    assert t["addresses"].count("203.0.113.21") == 1


def test_parse_connecttest_dns_failure():
    t = px.parse_connecttest(
        "Running 'curl -v -k -I https://px.example.com:443'...\n"
        "* Could not resolve host: px.example.com\n"
        "curl: (6) Could not resolve host: px.example.com\n"
    )
    assert t["dns_resolved"] is False
    assert t["reachable"] is False
    assert "Could not resolve host" in t["error"]


def test_parse_connecttest_refused():
    t = px.parse_connecttest(
        "Running 'curl -v -k -I https://px.example.com:443'...\n"
        "*   Trying 203.0.113.5:443...\n"
        "* connect to 203.0.113.5 port 443 failed: Connection refused\n"
        "* Failed to connect to px.example.com port 443 after 3 ms: Couldn't connect to server\n"
    )
    assert t["dns_resolved"] is True and not t["tcp_connected"]
    assert t["reachable"] is False and "refused" in t["error"]


# --- enrollment_verdict ------------------------------------------------------

def _status(text=HEALTHY_STATUS):
    return ssh_cli.parse_px_status(text)


def test_verdict_healthy():
    v = px.enrollment_verdict(_settings(), _status())
    assert v["verdict"] == "HEALTHY" and v["fix_on"] is None


def test_verdict_no_tenant():
    v = px.enrollment_verdict(_settings(NO_TENANT_EDIT), _status(NO_TENANT_STATUS))
    assert v["verdict"] == "NO_TENANT" and v["fix_on"] == "percepxion"
    assert "import_and_assign_devices" in v["next_step"]


def test_verdict_no_device_id_comes_first():
    s = _settings()
    s["device_id"] = None
    assert px.enrollment_verdict(s, _status())["verdict"] == "NO_DEVICE_ID"


def test_verdict_wrong_mode_and_host():
    s = _settings()
    assert px.enrollment_verdict(s, _status(), expected_mode="onpremise")["verdict"] == "WRONG_INSTANCE"
    assert px.enrollment_verdict(s, _status(), expected_host="api.example.net")["verdict"] == "WRONG_INSTANCE"
    for host in ("api.percepxion.ai", "percepxion.ai", "https://api.percepxion.ai:443/"):
        assert px.enrollment_verdict(s, _status(), expected_host=host)["verdict"] == "HEALTHY"


def test_verdict_client_not_running():
    v = px.enrollment_verdict(_settings(), _status("Status of Client: not running\n"))
    assert v["verdict"] == "CLIENT_NOT_RUNNING" and v["fix_on"] == "slc"


def test_verdict_unreachable_uses_connection_test():
    test = px.parse_connecttest("* Could not resolve host: x\n")
    v = px.enrollment_verdict(_settings(), _status("Status of Client: running (registering)\n"), test)
    assert v["verdict"] == "UNREACHABLE" and "Could not resolve host" in v["next_step"]


def test_verdict_not_registered_mentions_certificates_when_validating():
    v = px.enrollment_verdict(
        _settings(), _status("Status of Client: running (registering)\n"),
        px.parse_connecttest(HEALTHY_TEST),
    )
    assert v["verdict"] == "NOT_REGISTERED"
    assert "Certificate validation is on" in v["next_step"]


def test_verdict_not_connected():
    status = _status()
    status.pop("messaging_connected_at")
    assert px.enrollment_verdict(_settings(), status)["verdict"] == "NOT_CONNECTED"


# --- tools ---------------------------------------------------------------------

def _edit_ok(fragment=HEALTHY_EDIT):
    return {"ok": True, "data": {"raw": fragment}}


def test_export_config_for_edit_without_groups_returns_index():
    with patch.object(server, "_call_post", return_value=_edit_ok()) as post:
        result = server.export_config_for_edit("d1")
    post.assert_called_once_with("d1", "/config/edit", {"selected_config_groups": [{"name": "ALLGROUPS"}]})
    assert result["ok"]
    assert result["data"]["groups"] == [{
        "name": "consoleflow", "label": "Percepxion Settings", "category": "Services",
        "subcategory": "Percepxion", "fields": 32,
    }]


def test_export_config_for_edit_named_groups_redacted():
    with patch.object(server, "_call_post", return_value=_edit_ok()) as post:
        result = server.export_config_for_edit("d1", groups=["consoleflow", "servssh"])
    body = post.call_args.args[2]
    assert body == {"selected_config_groups": [{"name": "consoleflow"}, {"name": "servssh"}]}
    fields = result["data"]["config_record"][0]["field"]
    assert {f["name"]: f.get("value") for f in fields}["consoleflow_proxypassword"] == "<redacted>"


def test_export_config_for_edit_rejects_bad_group_names_without_calling():
    with patch.object(server, "_call_post") as post:
        result = server.export_config_for_edit("d1", groups=["ok", "bad name", "x;y"])
    assert not result["ok"] and "bad name" in result["error"]
    post.assert_not_called()


def test_export_config_for_edit_unreadable_body():
    with patch.object(server, "_call_post", return_value={"ok": True, "data": {"raw": "garbage"}}):
        result = server.export_config_for_edit("d1", groups=["consoleflow"])
    assert not result["ok"] and result["code"] == "PARSE_ERROR"


def test_get_px_settings_tool():
    with patch.object(server, "_call_post", return_value=_edit_ok()) as post:
        result = server.get_px_settings("d1")
    post.assert_called_once_with("d1", "/config/edit", {"selected_config_groups": [{"name": "consoleflow"}]})
    assert result["ok"] and result["data"]["active"]["host"] == "api.percepxion.ai"


def test_get_px_settings_missing_record():
    empty = {"ok": True, "data": {"raw": '"config_record": []'}}
    with patch.object(server, "_call_post", return_value=empty):
        result = server.get_px_settings("d1")
    assert not result["ok"] and result["code"] == "PARSE_ERROR"


def test_px_connection_tool_api_path():
    ok = {"ok": True, "data": {"message": [HEALTHY_TEST]}}
    with patch.object(server, "_batch", return_value=ok) as batch:
        result = server.test_px_connection("d1")
    batch.assert_called_once_with("d1", ["show px connecttest"])
    assert result["data"]["source"] == "api"
    assert result["data"]["parsed"]["reachable"] is True


def test_px_connection_tool_ssh_fallback():
    cli_result = {"ok": True, "data": {"command": "show px connecttest", "output": HEALTHY_TEST, "source": "ssh"}}
    with patch.object(server, "_batch", return_value=dict(REJECTED)), \
            patch.object(server, "_cli_show", return_value=cli_result) as show:
        result = server.test_px_connection("d1")
    show.assert_called_once_with("d1", "show px connecttest")
    assert result["data"]["source"] == "ssh" and result["data"]["parsed"]["http_status"] == 404


def _status_result(text):
    return {"ok": True, "data": {"message": [text], "parsed": ssh_cli.parse_px_status(text), "source": "ssh"}}


def test_check_px_enrollment_no_tenant_returns_import_payload():
    with patch.object(server, "_call_post", return_value=_edit_ok(NO_TENANT_EDIT)), \
            patch.object(server, "get_px_status", return_value=_status_result(NO_TENANT_STATUS)), \
            patch.object(server, "test_px_connection") as conn:
        result = server.check_px_enrollment("d1")
    conn.assert_not_called()  # registered, so no connection test by default
    d = result["data"]
    assert d["verdict"] == "NO_TENANT" and d["fix_on"] == "percepxion"
    assert d["import_payload"] == {
        "device_id": "00204A0000000000000000000000TEST",
        "serial_num": "0080A3000001",
        "device_name": "SLC9000_0001",
        "device_description": "SLC9000 Advanced Console Manager",
    }
    assert d["status"]["tenant_assigned"] is False
    assert d["status_source"] == "ssh"


def test_check_px_enrollment_runs_test_when_not_registered():
    test_result = {"ok": True, "data": {"parsed": px.parse_connecttest("* Could not resolve host: x\n")}}
    with patch.object(server, "_call_post", return_value=_edit_ok()), \
            patch.object(server, "get_px_status", return_value=_status_result("Status of Client: running (registering)\n")), \
            patch.object(server, "test_px_connection", return_value=test_result) as conn:
        result = server.check_px_enrollment("d1")
    conn.assert_called_once_with("d1")
    assert result["data"]["verdict"] == "UNREACHABLE"
    assert result["data"]["connection_test"]["dns_resolved"] is False


def test_check_px_enrollment_reports_connection_test_failure():
    with patch.object(server, "_call_post", return_value=_edit_ok()), \
            patch.object(server, "get_px_status", return_value=_status_result(HEALTHY_STATUS)), \
            patch.object(server, "test_px_connection", return_value={"ok": False, "error": "SSH down"}):
        result = server.check_px_enrollment("d1", run_connection_test=True)
    assert result["data"]["verdict"] == "HEALTHY"
    assert result["data"]["connection_test_error"] == "SSH down"


@pytest.mark.parametrize("kwargs", [
    {"expected_mode": "hybrid"},
    {"expected_host": "bad host;rm"},
])
def test_check_px_enrollment_validates_inputs(kwargs):
    with patch.object(server, "_call_post") as post:
        result = server.check_px_enrollment("d1", **kwargs)
    assert not result["ok"]
    post.assert_not_called()


def test_check_px_enrollment_passes_through_settings_error():
    err = {"ok": False, "error": "auth", "status_code": 401}
    with patch.object(server, "_call_post", return_value=err):
        assert server.check_px_enrollment("d1") == err
