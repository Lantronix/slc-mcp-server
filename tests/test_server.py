import json

import pytest
from unittest.mock import patch, MagicMock
import slc_mcp.server as server


def test_configure_provider_valid():
    with patch.object(server._sessions, "set_provider"):
        with patch("slc_mcp.server.get_provider", return_value=MagicMock()):
            result = server.configure_provider("env")
    assert result["ok"] is True
    assert result["data"]["provider"] == "env"
    assert result["data"]["sessions_cleared"] is True


def test_configure_provider_invalid():
    result = server.configure_provider("bogus")
    assert result["ok"] is False
    assert "Invalid provider" in result["error"]


def test_configure_provider_all_valid_values():
    for p in ("env", "percepxion", "vault", "aws", "azure", "cyberark", "command"):
        with patch.object(server._sessions, "set_provider"):
            with patch("slc_mcp.server.get_provider", return_value=MagicMock()):
                result = server.configure_provider(p)
        assert result["ok"] is True


def test_configure_provider_init_failure_rolls_back():
    import os
    from slc_mcp.providers import CredentialError
    with patch.dict(os.environ, {"SLC_CREDENTIAL_PROVIDER": "env"}):
        with patch.object(server._sessions, "set_provider") as set_provider:
            with patch("slc_mcp.server.get_provider", side_effect=CredentialError("SLC_CREDENTIAL_COMMAND must be set")):
                result = server.configure_provider("command")
        assert os.environ["SLC_CREDENTIAL_PROVIDER"] == "env"
    assert result["ok"] is False
    assert "failed to initialize" in result["error"]
    set_provider.assert_not_called()


def test_save_config_requires_confirm():
    result = server.save_config("any-device", confirm=False)
    assert result["ok"] is False
    assert "confirm=True" in result["error"]


def test_save_config_without_records_explains_and_sends_nothing():
    with patch.object(server, "_call_post") as mock_post:
        result = server.save_config("device-1", confirm=True)
    assert result["ok"] is True
    assert result["data"]["saved"] == 0
    assert "as they are applied" in result["data"]["note"]
    mock_post.assert_not_called()


SITE_RECORD = {"name": "maintgen", "field": [{"name": "maintgen_sitetag", "value": "lab"}]}


@pytest.fixture
def cli_writes(monkeypatch):
    monkeypatch.setenv("SLC_CLI_WRITE_ENABLED", "true")
    for var in ("SLC_CLI_DENY_COMMANDS", "SLC_CLI_PERMIT_COMMANDS", "SLC_CLI_YOLO"):
        monkeypatch.delenv(var, raising=False)


def test_save_config_needs_the_cli_write_flag(monkeypatch):
    monkeypatch.delenv("SLC_CLI_WRITE_ENABLED", raising=False)
    with patch.object(server, "_call_post") as mock_post:
        result = server.save_config("device-1", [SITE_RECORD], confirm=True)
    assert result["ok"] is False
    assert "SLC_CLI_WRITE_ENABLED=true" in result["error"]
    mock_post.assert_not_called()


@pytest.mark.parametrize("var", ["SLC_CLI_DENY_COMMANDS", "SLC_CLI_PERMIT_COMMANDS"])
def test_save_config_refuses_when_commands_are_limited(cli_writes, monkeypatch, var):
    monkeypatch.setenv(var, "set localusers")
    with patch.object(server, "_call_post") as mock_post:
        result = server.save_config("device-1", [SITE_RECORD], confirm=True)
    assert result["ok"] is False
    assert var in result["error"]
    mock_post.assert_not_called()


def test_save_config_sends_names_and_values_only(cli_writes):
    record = {
        "name": "maintgen", "record_name": "Site",
        "field": [{"name": "maintgen_sitetag", "value": "lab", "label": "Site Tag", "type": "string"},
                  {"name": "maintgen_dcrow", "value": 3}],
    }
    with patch.object(server, "_call_post", return_value={"ok": True, "data": {"code": "SUCCESS"}}) as mock_post:
        result = server.save_config("device-1", [record], confirm=True)
    assert result["ok"] is True
    mock_post.assert_called_once_with("device-1", "/config/save", {"config_record": [
        {"name": "maintgen", "field": [{"name": "maintgen_sitetag", "value": "lab"},
                                       {"name": "maintgen_dcrow", "value": "3"}]},
    ]})


@pytest.mark.parametrize("record, text", [
    ({"name": "servldap", "field": [{"name": "ldap_password", "value": "<redacted>"}]}, "redacted"),
    ({"name": "ALLGROUPS", "field": [{"name": "a", "value": "b"}]}, "valid config group name"),
    ({"name": "maintgen", "field": [{"name": "a"}]}, "needs a name and a value"),
    ({"name": "maintgen", "field": []}, "no fields"),
])
def test_save_config_refuses_unsafe_records(cli_writes, record, text):
    with patch.object(server, "_call_post") as mock_post:
        result = server.save_config("device-1", [record], confirm=True)
    assert result["ok"] is False
    assert text in result["error"]
    mock_post.assert_not_called()


def test_save_config_audit_names_fields_without_values(cli_writes, caplog):
    record = {"name": "snmp", "field": [{"name": "snmp_rocommunity", "value": "s3cretvalue"}]}
    with patch.object(server, "_call_post", return_value={"ok": True, "data": {}}):
        with caplog.at_level("INFO", logger="slc_mcp.server"):
            server.save_config("device-1", [record], confirm=True)
    assert "snmp.snmp_rocommunity" in caplog.text
    assert "s3cretvalue" not in caplog.text


# ---------------------------------------------------------------------------
# Ports: discovery state, filters
# ---------------------------------------------------------------------------

_PORTS = {"ok": True, "data": {"total_ports": 3, "ports": [
    {"id": 1, "status": "Idle", "discovery_state": "Quarantine", "discovery_event": "Device changed"},
    {"id": 2, "status": "Managed", "discovery_state": "Managed"},
    {"id": 3, "status": "Idle", "discovery_state": "Error"},
]}}


def test_get_slc_ports_status_filter_reads_status_and_discovery_state():
    ports = [
        {"id": 1, "status": "Idle", "discovery_state": "Unidentified"},
        {"id": 2, "status": "Direct to SSH", "discovery_state": "Identified"},
        {"id": 3, "status": "Managed", "discovery_state": "Managed"},
        {"id": 4, "status": "Idle"},
    ]
    answer = {"ok": True, "data": {"total_ports": 4, "ports": ports}}

    def ids(**kwargs):
        with patch("slc_mcp.server._call_get", return_value=answer) as mock_get:
            result = server.get_slc_ports("device-1", **kwargs)
        mock_get.assert_called_once_with("device-1", "/ports")
        assert result["data"]["total_ports"] == len(result["data"]["ports"])
        return [p["id"] for p in result["data"]["ports"]]

    assert ids(status_filter="unidentified") == [1]
    assert ids(status_filter="ssh") == [2]
    assert ids(status_filter="Idle") == [1, 4]
    assert ids(status_filter="Quarantine") == []


def test_get_slc_ports_held_only():
    with patch.object(server, "_call_get", return_value=_PORTS) as mock_get:
        result = server.get_slc_ports("device-1", held_only=True)
    mock_get.assert_called_once_with("device-1", "/ports")
    assert result["data"]["total_ports"] == 2
    assert [p["id"] for p in result["data"]["ports"]] == [1, 3]


@pytest.mark.parametrize("kwargs", [{"held_only": True}, {"status_filter": "Idle"}])
def test_get_slc_ports_never_reports_no_match_for_an_unreadable_list(kwargs):
    with patch.object(server, "_call_get", return_value={"ok": True, "data": {"raw": "{bad"}}):
        result = server.get_slc_ports("device-1", **kwargs)
    assert result["ok"] is False
    assert "couldn't be read" in result["error"]


def _state_answer(*states):
    ports = [{"id": i, "status": "Idle", "discovery_state": s} for i, s in enumerate(states, 1)]
    return {"ok": True, "data": {"total_ports": len(ports), "ports": ports}}


def test_get_slc_ports_retries_when_every_state_is_unknown():
    answers = [_state_answer("Unknown", "Unknown"), _state_answer("Quarantine", "Unknown")]
    with patch.object(server, "_call_get", side_effect=answers), patch.object(server.time, "sleep"):
        result = server.get_slc_ports("device-1", held_only=True)
    assert [p["id"] for p in result["data"]["ports"]] == [1]
    assert result["data"]["unknown_state_ports"] == [2]


def test_get_slc_ports_held_only_fails_when_states_stay_unknown():
    with patch.object(server, "_call_get", return_value=_state_answer("Unknown", "Unknown")) as mock_get, \
            patch.object(server.time, "sleep"):
        result = server.get_slc_ports("device-1", held_only=True)
    assert mock_get.call_count == 4
    assert result["ok"] is False
    assert "Try again" in result["error"]


def test_get_slc_ports_held_only_on_firmware_without_discovery():
    old = {"ok": True, "data": {"total_ports": 1, "ports": [{"id": 1, "status": "Idle"}]}}
    with patch.object(server, "_call_get", return_value=old):
        result = server.get_slc_ports("device-1", held_only=True)
    assert result["ok"] is False
    assert "9.8.0.0" in result["error"]


# ---------------------------------------------------------------------------
# TPM
# ---------------------------------------------------------------------------

def test_get_tpm_status_path():
    with patch.object(server, "_call_get", return_value={"ok": True, "data": {"tpm": {}}}) as mock_get:
        assert server.get_tpm_status("device-1")["ok"] is True
    mock_get.assert_called_once_with("device-1", "/tpm/status")


def test_run_tpm_check_sends_the_action():
    with patch.object(server, "_call_post", return_value={"ok": True, "data": {}}) as mock_post:
        server.run_tpm_check("device-1", " Health_Full ")
    mock_post.assert_called_once_with("device-1", "/tpm/action", {"action": "health_full"})


@pytest.mark.parametrize("check", ["zeroize", "decommission", "luks_migrate", "", "bogus"])
def test_run_tpm_check_refuses_anything_but_diagnostics(check):
    with patch.object(server, "_call_post") as mock_post:
        assert server.run_tpm_check("device-1", check)["ok"] is False
    mock_post.assert_not_called()


def test_tpm_tools_name_the_firmware_they_need():
    missing = {"ok": False, "error": "Not Found", "status_code": 404}
    with patch.object(server, "_call_get", return_value=missing), \
            patch.object(server, "_call_post", return_value=missing):
        for result in (server.get_tpm_status("d"), server.run_tpm_check("d")):
            assert result["ok"] is False
            assert "9.8.0.0 or later" in result["error"]


def test_no_tool_can_zeroize():
    source = __import__("pathlib").Path(server.__file__).read_text()
    assert "/system/zeroize" not in source


def test_get_system_status_delegates():
    with patch.object(server, "_call_get", return_value={"ok": True, "data": {}}) as mock_get:
        server.get_system_status("d1")
    mock_get.assert_called_once_with("d1", "/system/status")


def test_get_slc_port_uses_correct_path():
    with patch.object(server, "_call_get", return_value={"ok": True, "data": {}}) as mock_get:
        server.get_slc_port("d1", "5")
    mock_get.assert_called_once_with("d1", "/ports/5/status")


def test_get_managed_device_uses_correct_path():
    with patch.object(server, "_call_get", return_value={"ok": True, "data": {}}) as mock_get:
        server.get_managed_device("d1", "router-1")
    mock_get.assert_called_once_with("d1", "/managed_devices/router-1/status")


def test_credential_error_returns_err():
    from slc_mcp.providers import CredentialError
    with patch.object(server._sessions, "get_or_create", side_effect=CredentialError("no creds")):
        result = server.get_system_status("missing-device")
    assert result["ok"] is False
    assert "no creds" in result["error"]


def test_tool_count():
    from pathlib import Path
    source = Path(server.__file__).read_text()
    assert source.count("@read_tool\ndef ") + source.count("@write_tool\ndef ") == 44


# ---------------------------------------------------------------------------
# factory_reset guard
# ---------------------------------------------------------------------------

def test_factory_reset_wrong_string_blocked():
    result = server.factory_reset("device-1", confirm="yes")
    assert result["ok"] is False
    assert "FACTORY RESET" in result["error"]


def test_factory_reset_no_confirm_blocked():
    result = server.factory_reset("device-1")
    assert result["ok"] is False


def test_factory_reset_correct_string_passes_through():
    with patch.object(server, "_call_post", return_value={"ok": True, "data": {}}) as mock_post:
        result = server.factory_reset("device-1", confirm="FACTORY RESET")
    assert result["ok"] is True
    mock_post.assert_called_once_with(
        "device-1", "/config/factory_reset", {}, timeout=server._RESET_TIMEOUT
    )


def test_factory_reset_sends_the_data_flags_only_when_asked():
    with patch.object(server, "_call_post", return_value={"ok": True, "data": {}}) as mock_post:
        server.factory_reset("device-1", confirm="FACTORY RESET", managed_device_data=True, containers=True)
    mock_post.assert_called_once_with(
        "device-1", "/config/factory_reset", {"managed_device_data": True, "containers": True},
        timeout=server._RESET_TIMEOUT)


def test_factory_reset_says_a_timeout_may_mean_it_started():
    timed_out = {"ok": False, "error": "Connection timed out to 10.0.0.1"}
    with patch.object(server, "_call_post", return_value=timed_out):
        result = server.factory_reset("device-1", confirm="FACTORY RESET")
    assert result["code"] == "NO_ANSWER"
    assert "Don't send it again" in result["error"]


def test_factory_reset_emits_audit_log(caplog):
    with patch.object(server, "_call_post", return_value={"ok": True, "data": {}}):
        with caplog.at_level("INFO", logger="slc_mcp.server"):
            server.factory_reset("device-1", confirm="FACTORY RESET")
    assert any(
        "AUDIT tool=factory_reset device_id=device-1" in rec.message
        for rec in caplog.records
    )


# ---------------------------------------------------------------------------
# reboot_device guard
# ---------------------------------------------------------------------------

def test_reboot_device_requires_confirm():
    result = server.reboot_device("device-1", confirm=False)
    assert result["ok"] is False
    assert "confirm=True" in result["error"]


def test_reboot_device_confirm_passes_body():
    with patch.object(server, "_call_post", return_value={"ok": True, "data": {"status": "rebooting"}}) as mock_post:
        result = server.reboot_device("device-1", confirm=True)
    assert result["ok"] is True
    mock_post.assert_called_once_with("device-1", "/system/reboot", {})


def test_reboot_device_emits_audit_log(caplog):
    with patch.object(server, "_call_post", return_value={"ok": True, "data": {}}):
        with caplog.at_level("INFO", logger="slc_mcp.server"):
            server.reboot_device("device-1", confirm=True)
    assert any(
        "AUDIT tool=reboot_device device_id=device-1" in rec.message
        for rec in caplog.records
    )


def test_reboot_device_no_audit_when_not_confirmed(caplog):
    with caplog.at_level("INFO", logger="slc_mcp.server"):
        server.reboot_device("device-1", confirm=False)
    assert not any("AUDIT" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# apply_config_commands guard
# ---------------------------------------------------------------------------

def test_apply_config_commands_requires_confirm():
    result = server.apply_config_commands("device-1", ["set hostname foo"], confirm=False)
    assert result["ok"] is False
    assert "confirm=True" in result["error"]


def test_apply_config_commands_passes_commands_list():
    cmds = ["show hostname", "show system status"]
    with patch.object(server, "_batch", return_value={"ok": True, "data": {"status": "ok"}}) as mock_batch:
        result = server.apply_config_commands("device-1", cmds, confirm=True)
    assert result["ok"] is True
    mock_batch.assert_called_once_with("device-1", cmds)


def test_apply_config_commands_write_blocked_by_default():
    result = server.apply_config_commands("device-1", ["set hostname foo"], confirm=True)
    assert result["ok"] is False
    assert "SLC_CLI_WRITE_ENABLED" in result["error"]


def test_apply_config_commands_write_allowed_when_enabled():
    cmds = ["set hostname foo"]
    with patch.dict("os.environ", {"SLC_CLI_WRITE_ENABLED": "true"}):
        with patch.object(server, "_batch", return_value={"ok": True, "data": {}}) as mock_batch:
            result = server.apply_config_commands("device-1", cmds, confirm=True)
    assert result["ok"] is True
    mock_batch.assert_called_once_with("device-1", cmds)


def test_apply_config_commands_audit_redacts_sensitive_command(caplog):
    cmds = ["set password letmein123"]
    with patch.dict("os.environ", {"SLC_CLI_WRITE_ENABLED": "true"}):
        with patch.object(server, "_batch", return_value={"ok": True, "data": {}}):
            with caplog.at_level("INFO", logger="slc_mcp.server"):
                server.apply_config_commands("device-1", cmds, confirm=True)
    assert "[REDACTED]" in caplog.text
    assert "letmein123" not in caplog.text


def test_apply_config_commands_no_audit_when_policy_blocks(caplog):
    with caplog.at_level("INFO", logger="slc_mcp.server"):
        server.apply_config_commands("device-1", ["reload"], confirm=True)
    assert not any("AUDIT" in rec.message for rec in caplog.records)


def test_update_sysadmin_user_audit_never_logs_plaintext_password(caplog):
    with patch.object(server, "_call_patch", return_value={"ok": True, "data": {}}):
        with caplog.at_level("INFO", logger="slc_mcp.server"):
            server.update_sysadmin_user("device-1", new_password="supersecretpw", confirm=True)
    assert "supersecretpw" not in caplog.text
    assert "password_changed=True" in caplog.text


def test_apply_config_commands_rejects_embedded_newline_smuggling():
    # A single list element containing embedded newlines must not be able to smuggle
    # denied commands past check_command by normalizing to a read-only-looking string.
    smuggled = "show version\nreload\nwrite erase"
    with patch.object(server, "_call_post") as mock_post:
        result = server.apply_config_commands("device-1", [smuggled], confirm=True)
    assert result["ok"] is False
    assert "embedded newlines" in result["error"]
    mock_post.assert_not_called()


# ---------------------------------------------------------------------------
# restore_config_baseline guard
# ---------------------------------------------------------------------------

def test_restore_config_baseline_requires_confirm():
    result = server.restore_config_baseline("device-1", confirm=False)
    assert result["ok"] is False
    assert "confirm=True" in result["error"]


def test_restore_config_baseline_confirm_calls_correct_path():
    with patch.object(server, "_call_post", return_value={"ok": True, "data": {}}) as mock_post:
        result = server.restore_config_baseline("device-1", confirm=True)
    assert result["ok"] is True
    mock_post.assert_called_once_with("device-1", "/config/baseline", {})


# ---------------------------------------------------------------------------
# firmware check is now GET
# ---------------------------------------------------------------------------

def test_check_firmware_updates_uses_get():
    with patch.object(server, "_call_get", return_value={"ok": True, "data": {"update_available": False}}) as mock_get:
        server.check_firmware_updates("d1")
    mock_get.assert_called_once_with("d1", "/firmware/check")


# ---------------------------------------------------------------------------
# terminate_session guard
# ---------------------------------------------------------------------------

def test_terminate_session_requires_confirm():
    result = server.terminate_session("device-1", "sess-1", confirm=False)
    assert result["ok"] is False
    assert "confirm=True" in result["error"]


def test_terminate_session_confirm_calls_delete():
    with patch.object(server, "_call_delete", return_value={"ok": True, "data": {}}) as mock_delete:
        result = server.terminate_session("device-1", "sess-1", confirm=True)
    assert result["ok"] is True
    mock_delete.assert_called_once_with("device-1", "/sessions/sess-1")


# ---------------------------------------------------------------------------
# set_firmware_bootbank guard
# ---------------------------------------------------------------------------

def test_set_firmware_bootbank_requires_confirm():
    result = server.set_firmware_bootbank("device-1", 2, confirm=False)
    assert result["ok"] is False
    assert "confirm=True" in result["error"]


def test_set_firmware_bootbank_calls_put():
    with patch.object(server, "_call_put", return_value={"ok": True, "data": {"bank": 2}}) as mock_put:
        result = server.set_firmware_bootbank("device-1", 2, confirm=True)
    assert result["ok"] is True
    mock_put.assert_called_once_with("device-1", "/firmware/bootbank", {"bank": 2})


# ---------------------------------------------------------------------------
# update_sysadmin_user guard
# ---------------------------------------------------------------------------

def test_update_sysadmin_user_requires_confirm():
    result = server.update_sysadmin_user("device-1", new_password="newpass", confirm=False)
    assert result["ok"] is False
    assert "confirm=True" in result["error"]


def test_update_sysadmin_user_sends_new_password():
    with patch.object(server, "_call_patch", return_value={"ok": True, "data": {}}) as mock_patch:
        server.update_sysadmin_user("device-1", new_password="pw", confirm=True)
    mock_patch.assert_called_once_with("device-1", "/users/sysadmin", {"new_password": "pw"})


def test_update_sysadmin_user_refuses_an_empty_password():
    with patch.object(server, "_call_patch") as mock_patch:
        assert server.update_sysadmin_user("device-1", new_password="", confirm=True)["ok"] is False
    mock_patch.assert_not_called()


# ---------------------------------------------------------------------------
# Batch allowlist, Percepxion client status and restart
# ---------------------------------------------------------------------------

_REJECTED = {
    "ok": False,
    "error": "Unsupported command (only configuration commands are allowed): show px status",
    "status_code": 400,
    "code": "INVALID_COMMAND",
}


def test_batch_unsupported_lines():
    cmds = ["set ntp server 10.0.0.1", "show px status", "admin banner login x", "diag ping 1.1.1.1", "  ", "connect global x"]
    assert server.batch_unsupported_lines(cmds) == ["show px status", "diag ping 1.1.1.1"]


def test_get_px_status_returns_output_where_show_runs():
    ok = {"ok": True, "data": {"message": ["Status of Client: running"]}}
    with patch.object(server, "_batch", return_value=ok) as mock_batch:
        assert server.get_px_status("d1") == ok
    mock_batch.assert_called_once_with("d1", ["show px status"])


def test_get_px_status_clear_error_where_show_is_rejected_and_ssh_fails():
    with patch.object(server, "_batch", return_value=dict(_REJECTED)), \
            patch.object(server, "_open_cli", side_effect=server.ssh_cli.SSHCLIError("host key unknown.")):
        result = server.get_px_status("d1")
    assert result["ok"] is False
    assert result["code"] == "SSH_FAILED"
    assert "host key unknown." in result["error"]
    assert "show px status" in result["error"]
    assert "Percepxion" in result["error"]


class _FakeCli:
    """Stands in for ssh_cli.SlcCli: replies from a list, records commands."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = []
        self.closed = False

    def run(self, command, timeout=None):
        self.sent.append(command)
        reply = self.replies.pop(0) if self.replies else ""
        if isinstance(reply, Exception):
            raise reply
        return reply

    def close(self):
        self.closed = True


_PX_OUT = (
    "Status of Client: running (registered to cloud: percepxion.ai)\n"
    "Server: version: 6.14.0\nproduct type: cloud\n"
    "Registered at: 12/12/26 22:46\nMessaging connected at: 12/12/26 22:51\n"
    "Status sent at: 12/12/26 23:10"
)


def test_get_px_status_falls_back_to_ssh():
    cli = _FakeCli([_PX_OUT])
    with patch.object(server, "_batch", return_value=dict(_REJECTED)), \
            patch.object(server, "_open_cli", return_value=cli):
        result = server.get_px_status("d1")
    assert result["ok"] is True
    assert result["data"]["source"] == "ssh"
    assert result["data"]["message"] == [_PX_OUT]
    parsed = result["data"]["parsed"]
    assert parsed["client_status"] == "running"
    assert parsed["running"] is True
    assert parsed["registered_to"] == "percepxion.ai"
    assert parsed["server_version"] == "6.14.0"
    assert parsed["status_sent_at"] == "12/12/26 23:10"
    assert cli.sent == ["show px status"] and cli.closed


def test_get_px_status_api_result_gets_parsed_fields():
    ok = {"ok": True, "data": {"message": [_PX_OUT]}}
    with patch.object(server, "_batch", return_value=ok):
        result = server.get_px_status("d1")
    assert result["data"]["source"] == "api"
    assert result["data"]["parsed"]["running"] is True


def test_run_show_command_validates_before_connecting():
    with patch.object(server, "_open_cli") as open_cli:
        for bad in ("admin reboot", "show px status; admin reboot", "show px\nadmin reboot",
                    "show $(id)", "show", ""):
            result = server.run_show_command("d1", bad)
            assert result["ok"] is False, bad
    open_cli.assert_not_called()


def test_run_show_command_respects_cli_policy(monkeypatch):
    monkeypatch.setenv("SLC_CLI_PERMIT_COMMANDS", "show cli")
    with patch.object(server, "_open_cli") as open_cli:
        result = server.run_show_command("d1", "show px status")
    assert result["ok"] is False
    open_cli.assert_not_called()


def test_run_show_command_returns_output_and_cli_errors():
    cli = _FakeCli(["SCS Commands: disabled"])
    with patch.object(server, "_open_cli", return_value=cli):
        ok = server.run_show_command("d1", "  show   cli ")
    assert ok["data"] == {"command": "show cli", "output": "SCS Commands: disabled", "source": "ssh"}
    cli = _FakeCli(["Unknown parameter: 'nosuch'"])
    with patch.object(server, "_open_cli", return_value=cli):
        bad = server.run_show_command("d1", "show nosuch")
    assert bad["ok"] is False and bad["code"] == "CLI_ERROR"
    assert cli.closed


def test_apply_config_commands_rejected_batch_lists_unsupported_lines():
    cmds = ["show px status", "set ntp server 10.0.0.1"]
    with patch.dict("os.environ", {"SLC_CLI_WRITE_ENABLED": "true"}):
        with patch.object(server, "_batch", return_value=dict(_REJECTED)):
            result = server.apply_config_commands("d1", cmds, confirm=True)
    assert result["ok"] is False
    assert result["unsupported_commands"] == ["show px status"]
    assert "no command ran" in result["error"]


def _restart(monkeypatch, batch):
    monkeypatch.setenv("SLC_CLI_WRITE_ENABLED", "true")
    slept: list[int] = []
    with patch.object(server, "_batch", side_effect=batch), patch.object(server, "_sleep", side_effect=slept.append):
        result = server.restart_px_client("d1", confirm=True, timeout_seconds=90)
    return result, slept


def test_restart_px_client_without_status_waits_then_enables(monkeypatch):
    sent: list[str] = []

    def batch(device_id, commands):
        sent.append(commands[0])
        if commands == ["show px status"]:
            return dict(_REJECTED)
        return {"ok": True, "data": {"status": 200, "code": "SUCCESS", "message": [""]}}

    with patch.object(server, "_open_cli", side_effect=server.ssh_cli.SSHCLIError("SSH refused.")):
        result, slept = _restart(monkeypatch, batch)
    assert sent == ["show px status", "set px client disable", "set px client enable"]
    assert slept == [90]
    assert result["ok"] is True
    assert result["stop_confirmed"] is False
    assert result["status_source"] == "none"
    assert "waited 90s" in result["note"]
    assert "SSH refused." in result["note"]


def test_restart_px_client_polls_over_ssh_when_api_cannot(monkeypatch):
    sent: list[str] = []

    def batch(device_id, commands):
        sent.append(commands[0])
        if commands == ["show px status"]:
            return dict(_REJECTED)
        return {"ok": True, "data": {}}

    cli = _FakeCli(["Status of Client: running", "Status of Client: running",
                    "Status of Client: not running"])
    with patch.object(server, "_open_cli", return_value=cli):
        result, slept = _restart(monkeypatch, batch)
    assert sent == ["show px status", "set px client disable", "set px client enable"]
    assert cli.sent == ["show px status"] * 3
    assert slept == [5, 5]
    assert result["stop_confirmed"] is True
    assert result["status_source"] == "ssh"
    assert cli.closed


def test_restart_px_client_ssh_poll_failure_still_enables(monkeypatch):
    sent: list[str] = []

    def batch(device_id, commands):
        sent.append(commands[0])
        if commands == ["show px status"]:
            return dict(_REJECTED)
        return {"ok": True, "data": {}}

    cli = _FakeCli(["Status of Client: running", server.ssh_cli.SSHCLIError("dropped")])
    with patch.object(server, "_open_cli", return_value=cli):
        result, _ = _restart(monkeypatch, batch)
    assert sent[-1] == "set px client enable"
    assert result["ok"] is False
    assert "status poll failed" in result["error"]


def test_restart_px_client_probe_failure_touches_nothing(monkeypatch):
    sent: list[str] = []

    def batch(device_id, commands):
        sent.append(commands[0])
        return {"ok": False, "error": "Connection timed out to x"}

    result, _ = _restart(monkeypatch, batch)
    assert sent == ["show px status"]
    assert result["ok"] is False


def test_restart_px_client_enables_after_a_failed_poll(monkeypatch):
    sent: list[str] = []
    polls = iter([{"ok": True, "data": {"message": ["Status of Client: running"]}},
                  {"ok": False, "error": "Connection timed out to x"}])

    def batch(device_id, commands):
        sent.append(commands[0])
        if commands == ["show px status"]:
            return next(polls)
        return {"ok": True, "data": {}}

    result, _ = _restart(monkeypatch, batch)
    assert sent == ["show px status", "set px client disable", "show px status", "set px client enable"]
    assert result["ok"] is False
    assert "status poll failed" in result["error"]
    assert "sent enable anyway" in result["error"]


def test_restart_px_client_enables_after_the_timeout(monkeypatch):
    sent: list[str] = []

    def batch(device_id, commands):
        sent.append(commands[0])
        if commands == ["show px status"]:
            return {"ok": True, "data": {"message": ["Status of Client: running"]}}
        return {"ok": True, "data": {}}

    result, slept = _restart(monkeypatch, batch)
    assert sent[-1] == "set px client enable"
    assert sum(slept) == 90
    assert result["ok"] is False
    assert "within 90s" in result["error"]


def test_restart_px_client_reports_failed_enable(monkeypatch):
    def batch(device_id, commands):
        if commands == ["show px status"]:
            return {"ok": True, "data": {"message": ["Status of Client: not running"]}}
        if commands == ["set px client enable"]:
            return {"ok": False, "error": "boom"}
        return {"ok": True, "data": {}}

    result, _ = _restart(monkeypatch, batch)
    assert result["ok"] is False
    assert "starting it again failed" in result["error"]


# ---------------------------------------------------------------------------
# System identity and firmware update
# ---------------------------------------------------------------------------

_IDENTITY = {"ok": True, "data": {
    "hostname": "slc1", "device_id": "X" * 32, "serial_number": "0080A38CFF98",
    "site_tag": "", "rack_row": "1", "rack_cluster": "2", "rack": "3",
}}


def test_update_system_identity_sends_the_whole_identity():
    with patch.object(server, "_call_get", return_value=_IDENTITY), \
            patch.object(server, "_call_post", return_value={"ok": True, "data": {}}) as mock_post:
        result = server.update_system_identity("d1", site_tag="NY Data Center", rack=7, confirm=True)
    assert result["ok"] is True
    mock_post.assert_called_once_with("d1", "/system/identity", {
        "hostname": "slc1", "site_tag": "NY Data Center", "rack_row": 1, "rack_cluster": 2, "rack": 7,
    })


def test_update_system_identity_needs_a_field():
    with patch.object(server, "_call_get") as mock_get:
        result = server.update_system_identity("d1", confirm=True)
    assert result["ok"] is False
    mock_get.assert_not_called()


def test_update_system_identity_read_failure_stops():
    with patch.object(server, "_call_get", return_value={"ok": False, "error": "x"}), \
            patch.object(server, "_call_post") as mock_post:
        result = server.update_system_identity("d1", hostname="a", confirm=True)
    assert result["ok"] is False
    mock_post.assert_not_called()


_URL = "https://files.example.com/slc9update-9.7.0.2R1.tgz"
_KEY = "ab" * 16


def test_firmware_update_requires_confirm():
    result = server.firmware_update("d1", file_url=_URL, key=_KEY)
    assert result["ok"] is False
    assert "confirm=True" in result["error"]


def test_firmware_update_validates_url_and_key():
    with patch.object(server, "_call_post") as call:
        assert "file_url" in server.firmware_update("d1", file_url="ftp://x/y.tgz", key=_KEY, confirm=True)["error"]
        assert "key" in server.firmware_update("d1", file_url=_URL, key="short", confirm=True)["error"]
    call.assert_not_called()


def test_firmware_update_sends_parameters_and_audits(caplog):
    with patch.object(server, "_call_post", return_value={"ok": True, "data": {}}) as call:
        with caplog.at_level("INFO", logger="slc_mcp.server"):
            server.firmware_update("d1", file_url=_URL, key=_KEY, preserveconfig=False, confirm=True)
    call.assert_called_once_with("d1", "/firmware/update", {
        "description": "", "key": _KEY, "file_url": _URL,
        "reboot_after_update": False, "preserveconfig": False,
    })
    audit = [r.message for r in caplog.records if "AUDIT tool=firmware_update" in r.message]
    assert audit and "slc9update-9.7.0.2R1.tgz" in audit[0]
    assert _KEY not in audit[0]


def test_firmware_update_audit_drops_url_secrets(caplog):
    url = "https://user:pw@files.example.com/fw/slc9update-9.7.0.2R1.tgz?sig=SECRETSIG#frag"
    with patch.object(server, "_call_post", return_value={"ok": True, "data": {}}):
        with caplog.at_level("INFO", logger="slc_mcp.server"):
            server.firmware_update("d1", file_url=url, key=_KEY, confirm=True)
    audit = " ".join(r.message for r in caplog.records if "AUDIT tool=firmware_update" in r.message)
    assert "file=slc9update-9.7.0.2R1.tgz" in audit
    for secret in ("SECRETSIG", "pw", "user", "frag"):
        assert secret not in audit


# ---------------------------------------------------------------------------
# review_port_discovery (prompts copied from the device CLI)
# ---------------------------------------------------------------------------

_SWAP_Q = (
    "Reviewing discovery state for port 3 (any extra parameters will be ignored)...\n"
    "Quarantine Reason: device on port 3 changed to Cisco IOS.\n"
    "Options are 'accept' the new device, 'reject' the new device, or 'cancel'.\n"
    "Do you want to accept the new device detected on port 3? [accept] "
)
_ERROR_Q = (
    "Reviewing discovery state for port 3 (any extra parameters will be ignored)...\n"
    "Error Reason: Login failed.\n"
    "This issue must be manually resolved before the error state can be cleared.\n"
    "Has the issue been resolved so the error can be cleared? [yes] "
)


class _ReviewCli:
    def __init__(self, first, question, answers):
        self.first = first
        self.question = question
        self.answers = dict(answers)
        self.sent = []
        self.closed = False

    def converse(self, command, *questions, timeout=None):
        self.sent.append(command)
        if self.question == "accept":
            return self.first, questions[0]
        if self.question == "yes":
            return self.first, questions[1]
        return self.first, None

    def answer(self, text, timeout=None):
        self.sent.append(text)
        return self.answers[text]

    def close(self):
        self.closed = True


def _review(monkeypatch, cli, **kw):
    monkeypatch.setenv("SLC_CLI_WRITE_ENABLED", "true")
    with patch.object(server, "_open_cli", return_value=cli):
        return server.review_port_discovery("d1", confirm=True, **kw)


def test_review_requires_confirm_and_write_enabled(monkeypatch):
    assert server.review_port_discovery("d1", port=3, action="accept")["ok"] is False
    monkeypatch.delenv("SLC_CLI_WRITE_ENABLED", raising=False)
    result = server.review_port_discovery("d1", port=3, action="accept", confirm=True)
    assert "SLC_CLI_WRITE_ENABLED" in result["error"]


def test_review_validates_action_and_port(monkeypatch):
    monkeypatch.setenv("SLC_CLI_WRITE_ENABLED", "true")
    with patch.object(server, "_open_cli") as open_cli:
        assert server.review_port_discovery("d1", port=3, action="approve", confirm=True)["ok"] is False
        assert server.review_port_discovery("d1", port=0, action="accept", confirm=True)["ok"] is False
        assert server.review_port_discovery("d1", port=True, action="accept", confirm=True)["ok"] is False
    open_cli.assert_not_called()


@pytest.mark.parametrize("var, value", [
    ("SLC_CLI_DENY_COMMANDS", "set deviceport"),
    ("SLC_CLI_PERMIT_COMMANDS", "set network"),
])
def test_review_follows_the_command_lists(cli_writes, monkeypatch, var, value):
    monkeypatch.setenv(var, value)
    with patch.object(server, "_open_cli") as open_cli:
        result = server.review_port_discovery("d1", port=3, action="accept", confirm=True)
    assert result["ok"] is False
    assert var in result["error"]
    open_cli.assert_not_called()


def test_review_accepts_a_swapped_device(monkeypatch, caplog):
    cli = _ReviewCli(_SWAP_Q, "accept", {
        "a": "Accepting new device Cisco IOS on port 3...\nDevice Port 3 new device has been accepted.",
    })
    with caplog.at_level("INFO", logger="slc_mcp.server"):
        result = _review(monkeypatch, cli, port=3, action="accept")
    assert result["ok"] is True
    assert result["data"]["review_required"] is True
    assert cli.sent == ["set deviceport port 3 discovery review", "a"]
    assert cli.closed
    assert "AUDIT tool=review_port_discovery" in caplog.text


def test_review_rejects_a_swapped_device(monkeypatch):
    cli = _ReviewCli(_SWAP_Q, "accept", {
        "r": "Rejecting new device Cisco IOS on port 3...\nDevice Port 3 new device has been rejected.",
    })
    result = _review(monkeypatch, cli, port=3, action="reject")
    assert result["ok"] is True
    assert cli.sent[-1] == "r"


def test_review_clears_an_error(monkeypatch):
    cli = _ReviewCli(_ERROR_Q, "yes", {
        "yes": "Clearing error state on port 3...\nThe error on Device Port 3 has been cleared.",
    })
    result = _review(monkeypatch, cli, port=3, action="clear")
    assert result["ok"] is True
    assert cli.sent[-1] == "yes"


def test_review_cancels_on_a_mismatched_action(monkeypatch):
    cli = _ReviewCli(_SWAP_Q, "accept", {"c": "Cancelling discovery state review for port 3."})
    result = _review(monkeypatch, cli, port=3, action="clear")
    assert result["ok"] is False and result["code"] == "ACTION_MISMATCH"
    assert cli.sent[-1] == "c"
    cli = _ReviewCli(_ERROR_Q, "yes", {"no": "Cancelling discovery state review for port 3."})
    result = _review(monkeypatch, cli, port=3, action="accept")
    assert result["ok"] is False and result["code"] == "ACTION_MISMATCH"
    assert cli.sent[-1] == "no"


def test_review_not_required(monkeypatch):
    out = ("Reviewing discovery state for port 2 (any extra parameters will be ignored)...\n"
           "Discovery state for port 2 is not Quarantine or Error (no review required).")
    result = _review(monkeypatch, _ReviewCli(out, None, {}), port=2, action="accept")
    assert result["ok"] is True
    assert result["data"]["review_required"] is False


def test_review_cli_refusal_and_failed_action(monkeypatch):
    result = _review(monkeypatch, _ReviewCli("Unknown parameter: 'discovery'", None, {}), port=2, action="accept")
    assert result["code"] == "CLI_ERROR"
    cli = _ReviewCli(_SWAP_Q, "accept", {"a": "Error: cannot set device replacement in NAF back end (NAF down)."})
    result = _review(monkeypatch, cli, port=3, action="accept")
    assert result["ok"] is False and result["code"] == "CLI_ERROR"
    assert "NAF down" in result["error"]


def test_get_firmware_update_status_reads_unquoted_log_lines():
    raw = (
        '{\n"status": "error",\n"message": [\nUpdate Start: 12/31/26 18:39,\n'
        "Cannot download file 'fw.tgz',\nFirmware update failed.,\n]\n}\n"
    )
    with patch.object(server, "_call_get", return_value={"ok": True, "data": {"raw": raw}}):
        result = server.get_firmware_update_status("device-1")
    assert result["data"] == {
        "status": "error",
        "message": ["Update Start: 12/31/26 18:39", "Cannot download file 'fw.tgz'", "Firmware update failed."],
    }


def test_get_firmware_update_status_keeps_a_valid_answer():
    answer = {"ok": True, "data": {"status": "none", "message": ["No firmware update in process."]}}
    with patch.object(server, "_call_get", return_value=answer):
        assert server.get_firmware_update_status("device-1") == answer


def test_main_signs_out_when_the_server_stops():
    from slc_mcp.session import DeviceSession, SessionManager

    with patch("slc_mcp.session.get_provider"):
        manager = SessionManager()
    live, expired = DeviceSession("10.0.0.1", "a"), DeviceSession("10.0.0.2", "b", valid=False)
    manager._sessions = {"one": live, "two": expired}
    with patch.object(server, "_sessions", manager), patch.object(server, "_run", side_effect=SystemExit(2)), \
            patch("slc_mcp.client.logout") as logout:
        with pytest.raises(SystemExit):
            server.main()
    logout.assert_called_once_with(live)
    assert manager._sessions == {}
