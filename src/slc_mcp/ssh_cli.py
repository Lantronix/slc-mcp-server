"""Read-only access to the SLC command line over SSH, for information the REST API doesn't expose.

Current SLC firmware runs only configuration commands through /config/batch, so a
status that exists only as CLI output (for example 'show px status') has to come
from an SSH session. The server never sends caller-supplied text that isn't checked
first: tools pass fixed commands, or show commands validated by validate_show_command.

Host keys are checked. SLC_SSH_HOST_KEY_POLICY:
  strict (default)  the device's key must already be in the known_hosts file.
  tofu              trust on first use: an unknown key is saved to the file; a key
                    that differs from the saved one is refused.
The file is SLC_SSH_KNOWN_HOSTS, default ~/.ssh/known_hosts. A factory reset makes
the device generate new host keys, so a reset device fails the check until its old
entry is removed (ssh-keygen -R <address> -f <file>).
"""
import os
import re
import socket
import time
from pathlib import Path

try:
    import paramiko
except ImportError:  # pragma: no cover - declared as a dependency
    paramiko = None  # type: ignore[assignment]

PROMPT_RE = re.compile(r"\[[^\]\r\n]+\]> ?$")
PAGING_RE = re.compile(r"Number of terminal lines:\s*(\d+)")
CLI_ERROR_RE = re.compile(
    r"(?m)^(Unknown parameter: |Missing value for parameter |Invalid [A-Za-z -]+: "
    r"|Invalid permissions |Error: )"
)
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

# A show command may hold only these characters: letters, digits, space and . _ - / : , =
_SHOW_RE = re.compile(r"^show [A-Za-z0-9 ._\-/:,=]{1,200}$")


class SSHCLIError(Exception):
    """Any failure reaching or using the device CLI. The message is safe to return."""


def ssh_port() -> int:
    return int(os.getenv("SLC_SSH_PORT", "22"))


def host_key_policy() -> str:
    value = os.getenv("SLC_SSH_HOST_KEY_POLICY", "strict").strip().lower()
    if value not in ("strict", "tofu"):
        raise SSHCLIError(
            f"SLC_SSH_HOST_KEY_POLICY must be strict or tofu, not {value!r}."
        )
    return value


def known_hosts_path() -> Path:
    return Path(os.path.expanduser(os.getenv("SLC_SSH_KNOWN_HOSTS", "~/.ssh/known_hosts")))


def _timeout() -> float:
    return float(os.getenv("SLC_SSH_TIMEOUT", "20"))


def validate_show_command(command: str) -> str:
    """Return the normalized command, or raise SSHCLIError if it isn't a plain show command."""
    raw = command or ""
    if re.search(r"[\x00-\x1f\x7f]", raw):
        raise SSHCLIError("The command must be one line, with no control characters.")
    cmd = re.sub(r" +", " ", raw.strip())
    if not _SHOW_RE.match(cmd):
        raise SSHCLIError(
            "Only a single 'show ...' command is allowed, using letters, digits, spaces "
            "and . _ - / : , = characters."
        )
    return cmd


def ssh_host(address: str) -> str:
    """The host part of the address the REST client uses ("host", "host:port", "[v6]:port")."""
    if address.startswith("["):
        return address[1:].partition("]")[0]
    if address.count(":") == 1:
        return address.partition(":")[0]
    return address


def _fingerprint(key) -> str:
    import base64
    import hashlib

    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def _has_saved_key(client, hostname) -> bool:
    """True if the known_hosts file holds any key for hostname, of any type.

    paramiko calls missing_host_key when it has no saved key of the type the server
    offers. A host with a saved key of another type must still count as known, or a
    server offering a new key type would get past the check.
    """
    return bool(client.get_host_keys().lookup(hostname))


class _StrictPolicy:
    """Reject an unknown host key, keeping it so the error can show its fingerprint."""

    def __init__(self):
        self.seen = None
        self.other_type_saved = False

    def missing_host_key(self, client, hostname, key):
        self.seen = key
        if _has_saved_key(client, hostname):
            self.other_type_saved = True
            raise SSHCLIError("__changed_host_key__")
        raise SSHCLIError("__unknown_host_key__")


class _TofuPolicy:
    """Save an unknown host key to the known_hosts file and accept it.

    Only for a host with no saved key at all: a host already known by a key of
    another type is refused like a changed key.
    """

    def __init__(self, path: Path):
        self.path = path
        self.seen = None

    def missing_host_key(self, client, hostname, key):
        self.seen = key
        if _has_saved_key(client, hostname):
            raise SSHCLIError("__changed_host_key__")
        client.get_host_keys().add(hostname, key.get_name(), key)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(f"{hostname} {key.get_name()} {key.get_base64()}\n")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass


class SlcCli:
    """One interactive CLI session. Use as a context manager."""

    def __init__(self, address: str, username: str, password: str):
        if paramiko is None:
            raise SSHCLIError("paramiko is required for SSH access to the device CLI.")
        self.host = ssh_host(address)
        self.port = ssh_port()
        self.username = username
        self.password = password
        self.client = None
        self.chan = None

    # -- connection -------------------------------------------------------

    def _host_key_name(self) -> str:
        return self.host if self.port == 22 else f"[{self.host}]:{self.port}"

    def open(self) -> "SlcCli":
        policy_name = host_key_policy()
        path = known_hosts_path()
        client = paramiko.SSHClient()
        if path.exists():
            client.load_host_keys(str(path))
        policy = _StrictPolicy() if policy_name == "strict" else _TofuPolicy(path)
        client.set_missing_host_key_policy(policy)
        try:
            client.connect(
                self.host,
                port=self.port,
                username=self.username,
                password=self.password,
                timeout=_timeout(),
                banner_timeout=_timeout(),
                auth_timeout=_timeout(),
                look_for_keys=False,
                allow_agent=False,
            )
        except SSHCLIError as exc:
            client.close()
            if str(exc) == "__changed_host_key__":
                fp = _fingerprint(policy.seen) if getattr(policy, "seen", None) else "unknown"
                raise SSHCLIError(
                    f"{self.host} offered an SSH host key ({fp}) of a type not saved for it in "
                    f"{path}, while a key of another type is saved, so the connection was refused. "
                    "A factory reset makes the device generate new keys. If that's what happened, "
                    f"remove the old entry (ssh-keygen -R {self._host_key_name()} -f {path}) and "
                    "connect again; otherwise treat it as a possible interception."
                ) from None
            if str(exc) == "__unknown_host_key__":
                fp = _fingerprint(policy.seen) if getattr(policy, "seen", None) else "unknown"
                raise SSHCLIError(
                    f"The SSH host key of {self.host} isn't in {path} "
                    f"(SLC_SSH_HOST_KEY_POLICY=strict). The device offered {fp}. Check that "
                    f"fingerprint against the device before trusting it, then add the key: "
                    f"ssh-keyscan -p {self.port} {self.host} >> {path}. Or set "
                    f"SLC_SSH_HOST_KEY_POLICY=tofu to save keys on first use."
                ) from None
            raise
        except paramiko.BadHostKeyException:
            client.close()
            raise SSHCLIError(
                f"The SSH host key of {self.host} differs from the one saved in {path}, so the "
                "connection was refused. A factory reset makes the device generate new keys. "
                f"If that's what happened, remove the old entry (ssh-keygen -R {self._host_key_name()} "
                f"-f {path}) and connect again; otherwise treat it as a possible interception."
            ) from None
        except paramiko.AuthenticationException:
            client.close()
            raise SSHCLIError(
                f"SSH authentication to {self.host} failed. The SSH fallback uses the device's "
                "API credentials and doesn't support accounts that need a second factor over SSH."
            ) from None
        except (socket.timeout, TimeoutError):
            client.close()
            raise SSHCLIError(f"SSH connection to {self.host}:{self.port} timed out.") from None
        except (paramiko.SSHException, OSError) as exc:
            client.close()
            raise SSHCLIError(f"SSH connection to {self.host}:{self.port} failed: {exc}") from None
        self.client = client
        self.chan = client.invoke_shell(width=250, height=2000)
        self.chan.settimeout(_timeout())
        self._read_until(PROMPT_RE)
        self._check_paging()
        return self

    def close(self) -> None:
        if self.chan is not None:
            try:
                self.chan.close()
            except Exception:
                pass
        if self.client is not None:
            self.client.close()
        self.chan = None
        self.client = None

    def __enter__(self) -> "SlcCli":
        return self.open()

    def __exit__(self, *exc) -> None:
        self.close()

    # -- reading and running ---------------------------------------------

    def _read_until(self, *patterns: re.Pattern, timeout: float | None = None) -> tuple[str, re.Pattern]:
        deadline = time.monotonic() + (timeout or _timeout())
        buf = ""
        while time.monotonic() < deadline:
            if self.chan.recv_ready():
                buf += self.chan.recv(65536).decode("utf-8", "replace")
                clean = ANSI_RE.sub("", buf).replace("\r", "")
                tail = clean.rstrip("\n")
                for pattern in patterns:
                    if pattern.search(tail):
                        return clean, pattern
                continue
            if self.chan.exit_status_ready() or self.chan.closed:
                break
            time.sleep(0.05)
        raise SSHCLIError(f"No CLI prompt from {self.host} within the timeout.")

    def _check_paging(self) -> None:
        out = self.run("show cli")
        match = PAGING_RE.search(out)
        if match:
            raise SSHCLIError(
                f"Output paging is set to {match.group(1)} lines for this account, so CLI "
                "output can't be read reliably. Run 'set cli terminallines disable' for the "
                "account on the device, then retry."
            )

    @staticmethod
    def _strip(output: str, command: str) -> str:
        lines = output.split("\n")
        if lines and lines[0].strip().endswith(command.strip()):
            lines = lines[1:]
        if lines and PROMPT_RE.search(lines[-1]):
            lines = lines[:-1]
        return "\n".join(lines).strip("\n")

    def run(self, command: str, timeout: float | None = None) -> str:
        """Run one command to the next prompt and return its output without echo or prompt."""
        self.chan.send(command + "\n")
        out, _ = self._read_until(PROMPT_RE, timeout=timeout)
        return self._strip(out, command)

    def converse(self, command: str, *questions: re.Pattern, timeout: float | None = None) -> tuple[str, re.Pattern | None]:
        """Send a command and read until one of `questions` or the CLI prompt.

        Returns the output and the question pattern that matched, or None when the
        command finished at the CLI prompt without asking anything.
        """
        self.chan.send(command + "\n")
        out, which = self._read_until(*questions, PROMPT_RE, timeout=timeout)
        if which is PROMPT_RE:
            return self._strip(out, command), None
        lines = out.split("\n")
        if lines and lines[0].strip().endswith(command.strip()):
            lines = lines[1:]
        return "\n".join(lines).strip("\n"), which

    def answer(self, text: str, timeout: float | None = None) -> str:
        self.chan.send(text + "\n")
        out, _ = self._read_until(PROMPT_RE, timeout=timeout)
        return self._strip(out, text)


def cli_error(output: str) -> str | None:
    """The first CLI error line in output, if any."""
    match = CLI_ERROR_RE.search(output or "")
    if not match:
        return None
    start = match.start()
    end = output.find("\n", start)
    return output[start:end if end != -1 else None].strip()


def parse_px_status(output: str) -> dict:
    """Fields from 'show px status' (or 'show px') output.

    registered_mode is the instance type the client reports ("cloud", or the
    on-premises wording the firmware prints). tenant_assigned is False when the
    telemetry handshake was skipped because Percepxion has the unit in no
    organization, True after a completed handshake, and absent when the output
    doesn't say. errors lists status lines that report a failure.
    """
    parsed: dict = {}
    errors: list[str] = []
    for raw in output.splitlines():
        line = raw.strip()
        if line.startswith("Status of Client:"):
            value = line.split(":", 1)[1].strip()
            parsed["client_status"] = value.split(" (", 1)[0].strip()
            m = re.search(r"registered to ([^:()]+): ([^)]+)\)", value)
            if m:
                parsed["registered_mode"] = m.group(1).strip()
                parsed["registered_to"] = m.group(2).strip()
            elif "(" in value:
                parsed["client_detail"] = value.split("(", 1)[1].rstrip(")").strip()
        elif line.startswith("Status of Web Control:"):
            value = line.split(":", 1)[1].strip()
            parsed["web_control_status"] = value
            parsed["web_control_running"] = value.lower().startswith("running")
        elif line.startswith("Server: version:"):
            parsed["server_version"] = line.split(":", 2)[2].strip()
        elif line.startswith("product type:"):
            parsed["server_type"] = line.split(":", 1)[1].strip()
        elif line.startswith("release date:"):
            parsed["server_release_date"] = line.split(":", 1)[1].strip()
        elif line.startswith("Telemetry Handshake skipped"):
            parsed["tenant_assigned"] = False
            m = re.search(r" at: (.+)$", line)
            if m:
                parsed["telemetry_handshake_skipped_at"] = m.group(1).strip()
        elif line.startswith("Telemetry Handshake"):
            parsed["tenant_assigned"] = True
            m = re.search(r" at: (.+)$", line)
            if m:
                parsed["telemetry_handshake_at"] = m.group(1).strip()
        else:
            for key, label in (
                ("registered_at", "Registered at:"),
                ("messaging_connected_at", "Messaging connected at:"),
                ("web_control_connected_at", "Web Control connected at:"),
                ("status_sent_at", "Status sent at:"),
                ("checked_for_content_at", "Checked for Content at:"),
                ("initialized_at", "Initialized at:"),
                ("current_time", "Current Time:"),
            ):
                if line.startswith(label):
                    parsed[key] = line[len(label):].strip()
                    break
            else:
                if re.search(r"(?i)\b(fail(ed|ure)?|error|unable|denied|invalid)\b", line):
                    errors.append(line)
    parsed["running"] = parsed.get("client_status", "").lower().startswith("running")
    parsed["registered"] = "registered_to" in parsed
    if errors:
        parsed["errors"] = errors
    return parsed
