"""ssh_cli: command validation, output parsing, host-key policy and the CLI session loop."""
from unittest.mock import MagicMock, patch

import pytest

from slc_mcp import ssh_cli


@pytest.mark.parametrize("good,expected", [
    ("show px status", "show px status"),
    ("  show   deviceport   devices ", "show deviceport devices"),
    ("show managed diag deviceport", "show managed diag deviceport"),
    ("show syslog numlines=50", "show syslog numlines=50"),
])
def test_validate_show_command_accepts(good, expected):
    assert ssh_cli.validate_show_command(good) == expected


@pytest.mark.parametrize("bad", [
    "", "show", "admin reboot", "set px client disable", "show px; admin reboot",
    "show px | grep x", "show `id`", "show $(id)", "show px\nadmin reboot", "show " + "a" * 201,
    "Show px status",
])
def test_validate_show_command_rejects(bad):
    with pytest.raises(ssh_cli.SSHCLIError):
        ssh_cli.validate_show_command(bad)


@pytest.mark.parametrize("address,host", [
    ("10.0.0.1", "10.0.0.1"), ("10.0.0.1:8443", "10.0.0.1"),
    ("[fe80::1]:8443", "fe80::1"), ("slc.example.com", "slc.example.com"),
])
def test_ssh_host(address, host):
    assert ssh_cli.ssh_host(address) == host


def test_host_key_policy(monkeypatch):
    monkeypatch.delenv("SLC_SSH_HOST_KEY_POLICY", raising=False)
    assert ssh_cli.host_key_policy() == "strict"
    monkeypatch.setenv("SLC_SSH_HOST_KEY_POLICY", "TOFU")
    assert ssh_cli.host_key_policy() == "tofu"
    monkeypatch.setenv("SLC_SSH_HOST_KEY_POLICY", "off")
    with pytest.raises(ssh_cli.SSHCLIError):
        ssh_cli.host_key_policy()


def test_cli_error():
    assert ssh_cli.cli_error("x\nUnknown parameter: 'foo'\n") == "Unknown parameter: 'foo'"
    assert ssh_cli.cli_error("Error: cannot set x\n") == "Error: cannot set x"
    assert ssh_cli.cli_error("Status of Client: running") is None


def test_parse_px_status_not_running():
    parsed = ssh_cli.parse_px_status("Status of Client: not running\n")
    assert parsed == {"client_status": "not running", "running": False, "registered": False}


class _FakeChannel:
    """Feeds scripted output: one chunk per send()."""

    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.pending = []
        self.sent = []
        self.closed = False

    def settimeout(self, t):
        pass

    def send(self, data):
        self.sent.append(data)
        if self.chunks:
            self.pending.append(self.chunks.pop(0).encode())

    def recv_ready(self):
        return bool(self.pending)

    def recv(self, n):
        return self.pending.pop(0)

    def exit_status_ready(self):
        return False

    def close(self):
        self.closed = True


def _cli_with(chunks, banner="Welcome\r\n[admin@SLC]> "):
    cli = ssh_cli.SlcCli("10.0.0.1", "admin", "pw")
    chan = _FakeChannel(chunks)
    chan.pending.append(banner.encode())
    client = MagicMock()
    client.invoke_shell.return_value = chan
    return cli, chan, client


def _open(cli, client, monkeypatch, tmp_path):
    monkeypatch.setenv("SLC_SSH_KNOWN_HOSTS", str(tmp_path / "kh"))
    with patch.object(ssh_cli.paramiko, "SSHClient", return_value=client):
        cli.open()


def test_open_runs_command_and_strips_echo_and_prompt(monkeypatch, tmp_path):
    cli, chan, client = _cli_with([
        "show cli\r\nNumber of terminal lines: disabled\r\n[admin@SLC]> ",
        "show px status\r\nStatus of Client: running\r\n[admin@SLC]> ",
    ])
    _open(cli, client, monkeypatch, tmp_path)
    assert cli.run("show px status") == "Status of Client: running"
    assert chan.sent == ["show cli\n", "show px status\n"]
    cli.close()
    assert chan.closed


def test_open_refuses_paging(monkeypatch, tmp_path):
    cli, _, client = _cli_with(["show cli\r\nNumber of terminal lines: 24\r\n[admin@SLC]> "])
    with pytest.raises(ssh_cli.SSHCLIError, match="terminallines disable"):
        _open(cli, client, monkeypatch, tmp_path)


def test_strict_unknown_host_key_names_the_fingerprint(monkeypatch, tmp_path):
    cli = ssh_cli.SlcCli("10.0.0.1", "admin", "pw")
    key = MagicMock()
    key.asbytes.return_value = b"key-bytes"
    client = MagicMock()
    client.get_host_keys.return_value = ssh_cli.paramiko.HostKeys()

    def connect(*a, **k):
        policy = client.set_missing_host_key_policy.call_args.args[0]
        policy.missing_host_key(client, "10.0.0.1", key)

    client.connect.side_effect = connect
    monkeypatch.delenv("SLC_SSH_HOST_KEY_POLICY", raising=False)
    monkeypatch.setenv("SLC_SSH_KNOWN_HOSTS", str(tmp_path / "kh"))
    with patch.object(ssh_cli.paramiko, "SSHClient", return_value=client):
        with pytest.raises(ssh_cli.SSHCLIError) as exc:
            cli.open()
    assert "SHA256:" in str(exc.value)
    assert "ssh-keyscan" in str(exc.value)
    assert not (tmp_path / "kh").exists()


def test_tofu_saves_unknown_key(monkeypatch, tmp_path):
    path = tmp_path / "sub" / "kh"
    policy = ssh_cli._TofuPolicy(path)
    key = MagicMock()
    key.get_name.return_value = "ssh-ed25519"
    key.get_base64.return_value = "AAAAKEY"
    client = MagicMock()
    client.get_host_keys.return_value = ssh_cli.paramiko.HostKeys()
    policy.missing_host_key(client, "10.0.0.1", key)
    assert path.read_text() == "10.0.0.1 ssh-ed25519 AAAAKEY\n"
    assert oct(path.stat().st_mode)[-3:] == "600"


def test_changed_host_key_is_refused(monkeypatch, tmp_path):
    cli = ssh_cli.SlcCli("10.0.0.1", "admin", "pw")
    client = MagicMock()
    client.connect.side_effect = ssh_cli.paramiko.BadHostKeyException("10.0.0.1", MagicMock(), MagicMock())
    monkeypatch.setenv("SLC_SSH_KNOWN_HOSTS", str(tmp_path / "kh"))
    with patch.object(ssh_cli.paramiko, "SSHClient", return_value=client):
        with pytest.raises(ssh_cli.SSHCLIError, match="differs from the one saved"):
            cli.open()


def test_auth_failure_message(monkeypatch, tmp_path):
    cli = ssh_cli.SlcCli("10.0.0.1", "admin", "pw")
    client = MagicMock()
    client.connect.side_effect = ssh_cli.paramiko.AuthenticationException()
    monkeypatch.setenv("SLC_SSH_KNOWN_HOSTS", str(tmp_path / "kh"))
    with patch.object(ssh_cli.paramiko, "SSHClient", return_value=client):
        with pytest.raises(ssh_cli.SSHCLIError, match="authentication .* failed"):
            cli.open()


def _client_with_saved(hostname, keytype="ecdsa-sha2-nistp256"):
    import paramiko
    client = MagicMock()
    keys = paramiko.HostKeys()
    keys.add(hostname, keytype, paramiko.ECDSAKey.generate())
    client.get_host_keys.return_value = keys
    return client


def test_tofu_refuses_a_new_key_type_for_a_known_host(tmp_path):
    path = tmp_path / "kh"
    policy = ssh_cli._TofuPolicy(path)
    client = _client_with_saved("10.0.0.1")
    key = MagicMock()
    key.get_name.return_value = "ssh-ed25519"
    key.get_base64.return_value = "AAAANEW"
    with pytest.raises(ssh_cli.SSHCLIError, match="__changed_host_key__"):
        policy.missing_host_key(client, "10.0.0.1", key)
    assert not path.exists()


def test_strict_reports_a_new_key_type_as_changed(monkeypatch, tmp_path):
    cli = ssh_cli.SlcCli("10.0.0.1", "admin", "pw")
    client = _client_with_saved("10.0.0.1")
    key = MagicMock()
    key.asbytes.return_value = b"new-key"

    def connect(*a, **k):
        policy = client.set_missing_host_key_policy.call_args.args[0]
        policy.missing_host_key(client, "10.0.0.1", key)

    client.connect.side_effect = connect
    monkeypatch.delenv("SLC_SSH_HOST_KEY_POLICY", raising=False)
    monkeypatch.setenv("SLC_SSH_KNOWN_HOSTS", str(tmp_path / "kh"))
    with patch.object(ssh_cli.paramiko, "SSHClient", return_value=client):
        with pytest.raises(ssh_cli.SSHCLIError, match="of a type not saved"):
            cli.open()
