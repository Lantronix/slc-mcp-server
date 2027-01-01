# slc-mcp-server

An MCP (Model Context Protocol) server that exposes the Lantronix SLC9000 console server REST API as tools for AI agents. Agents can query port status, manage firmware, apply configuration, and control device sessions without touching the web UI or writing curl commands.

This server handles device-level operations against individual SLC9000 units. It's designed to work alongside [percepxion-mcp-server](https://github.com/Lantronix/percepxion-mcp-server), which handles fleet-level operations through the Percepxion cloud platform. There's no capability overlap by design: when both servers are configured, the agent routes device-specific calls here and fleet-wide calls to Percepxion.

## Capability Split

| Capability | slc-mcp-server | percepxion-mcp-server |
|---|---|---|
| Serial port status/config | `get_slc_port`, `get_slc_ports` | `list_device_ports` |
| CLI commands, sync output (single call) | `apply_config_commands` |, |
| CLI commands, async output (job + fetch) |, | `send_direct_cli_command` + `get_cli_command_output` |
| Firmware update | `firmware_update`, `get_firmware_update_status` | `update_firmware_by_smart_group` |
| Device config backup | `export_config_commands` | `get_device_config` |
| User/session management | `get_sessions`, `terminate_session` |, |
| Reboot | `reboot_device` | `reboot_device` (fleet) |
| Cellular status | `get_cellular_status` |, |
| Fleet-wide ops |, | smart groups, templates |
| Audit logs |, | `investigate_audit_logs` |

## Prerequisites

- Python 3.11+
- Network access to the SLC9000 device (direct IP or via jump host)
- SLC9000 firmware 9.7.0.2R1 or later. Tools and options that need 9.8.0.0 say so
- Device credentials with permissions appropriate for the operations requested. The SLC's built-in authentication and role system applies: read-only accounts can use read-only tools, and the server returns informative errors when credentials are invalid or lack the permissions needed for a given operation. Use a local SLC account: on firmware 9.8.0.0, the API refuses every request from an account that signs in through RADIUS with a 403 error

```bash
pip install -e .
```

This installs all dependencies including `pyotp`, which is required for 2FA-enabled devices.

## Configuration

Set environment variables before starting the server, or put them in a `.env` file in the project root.

### Environment Variables

| Variable | Default | Description |
|---|---|---|
| `SLC_DEFAULT_IP` |, | Default device IP, used when device_id isn't in the registry |
| `SLC_USERNAME` | `sysadmin` | Default username |
| `SLC_PASSWORD` |, | Default password |
| `SLC_TOTP_SECRET` |, | Default TOTP secret for 2FA-enabled devices |
| `SLC_{KEY}_IP` |, | Per-device IP where KEY is the device identifier (uppercased, non-alphanumeric replaced with `_`) |
| `SLC_{KEY}_USERNAME` |, | Per-device username |
| `SLC_{KEY}_PASSWORD` |, | Per-device password |
| `SLC_{KEY}_TOTP_SECRET` |, | Per-device TOTP secret |
| `SLC_VERIFY_SSL` | `true` | Set to `false` only for lab devices with self-signed certificates. Never disable in production. |
| `SLC_REQUEST_TIMEOUT` | `30` | Seconds to wait for a device API answer |
| `SLC_BATCH_TIMEOUT` | `90` | Seconds to wait for `/config/batch`, which runs every command before it answers |
| `SLC_SSH_HOST_KEY_POLICY` | `strict` | Host-key check for the SSH fallback: `strict` (the key must already be in the known_hosts file) or `tofu` (save an unknown key on first use, refuse a changed one) |
| `SLC_SSH_KNOWN_HOSTS` | `~/.ssh/known_hosts` | known_hosts file the SSH fallback reads, and writes in `tofu` mode. In Docker, mount it into the container |
| `SLC_SSH_PORT` | `22` | Device SSH port |
| `SLC_SSH_TIMEOUT` | `20` | Seconds to wait for the SSH connection and each CLI prompt |
| `SLC_CREDENTIAL_PROVIDER` | `env` | Credential backend: `env`, `vault`, `aws`, `azure`, `percepxion`, `cyberark`, `command` |
| `*_FILE` forms | unset | Every username, password and TOTP secret variable above also accepts a `_FILE` form (`SLC_PASSWORD_FILE`, `SLC_{KEY}_PASSWORD_FILE`, `SLC_TOTP_SECRET_FILE`, ...) that reads the value from the first line of a file, for Docker and Kubernetes secrets. Set one form, not both. Used by the `env` and `percepxion` providers. |
| `SLC_KNOWN_DEVICE_IDS` | unset | `env` and `command` providers. Comma-separated allow-list of device_ids. When set, rejects any device_id not in this list before attempting the default-credential fallback. Opt-in; leave unset for the default single-device lab workflow below. |

**Key derivation example:** device_id `slc9000-dc-a` becomes key `SLC9000_DC_A`, so the IP var is `SLC_SLC9000_DC_A_IP`.

### Minimal .env

```bash
SLC_DEFAULT_IP=192.168.100.76
SLC_USERNAME=sysadmin
SLC_PASSWORD=yourpassword
SLC_VERIFY_SSL=false
```

## Docker

Build and run the server in a container. All configuration passes via environment variables or a `.env` file.

**Build:**

```bash
docker build -t slc-mcp-server .
```

**Run with a `.env` file:**

```bash
docker run --rm --env-file .env slc-mcp-server
```

**Run with individual env vars (single device, lab):**

```bash
docker run --rm \
  -e SLC_DEFAULT_IP=192.168.100.76 \
  -e SLC_USERNAME=sysadmin \
  -e SLC_PASSWORD=yourpassword \
  -e SLC_VERIFY_SSL=false \
  slc-mcp-server
```

For production deployments with HashiCorp Vault, Azure Key Vault or CyberArk, pass the relevant env vars instead of embedding credentials in the image. The Dockerfile uses a non-root user by default.

## Remote Transports

The server speaks stdio by default, which is what a client that launches it as a subprocess expects. Set `MCP_TRANSPORT` to serve clients over the network from one long-running process instead.

| Variable | Default | Description |
|---|---|---|
| `MCP_TRANSPORT` | `stdio` | `stdio`, `http` (Streamable HTTP at `/mcp`), `sse` (legacy HTTP+SSE at `/sse`) or `both` |
| `MCP_HOST` | `127.0.0.1` | Bind address. Loopback needs no further settings. |
| `MCP_PORT` | `8770` | Listen port |
| `MCP_STATELESS_HTTP` | `false` | Streamable HTTP without server-side sessions, for load-balanced deployments |
| `MCP_AUTH_TOKEN` | unset | Bearer token clients must send, at least 16 characters (`openssl rand -hex 32`). `MCP_AUTH_TOKEN_FILE` reads it from a file. Required when `MCP_HOST` isn't loopback. |
| `MCP_ALLOWED_HOSTS` | unset | Comma-separated host names and addresses clients use to reach the server (`mcp-host:8770`). Required when `MCP_HOST` isn't loopback; requests with any other `Host` header are refused. |
| `MCP_ALLOWED_ORIGINS` | unset | Comma-separated browser origins allowed to call the server |
| `MCP_ALLOW_UNAUTHENTICATED` | unset | `1` starts a non-loopback server without a token. The server logs a warning. Anyone who can reach the port can then drive every configured device. |

The server holds device credentials, so it refuses to start on a non-loopback address without a token and an allowed-hosts list. `configure_provider` is disabled on the HTTP transports: one client must not change where the credentials for every client come from. Set `SLC_CREDENTIAL_PROVIDER` in the server's environment instead.

```bash
docker run -d --name slc-mcp --env-file .env \
  -e MCP_TRANSPORT=http -e MCP_HOST=0.0.0.0 \
  -e MCP_AUTH_TOKEN="$MCP_AUTH_TOKEN" -e MCP_ALLOWED_HOSTS=mcp-host:8770 \
  -p 8770:8770 slc-mcp-server

claude mcp add --transport http slc http://mcp-host:8770/mcp --header "Authorization: Bearer $MCP_AUTH_TOKEN"
```

Other clients take the same URL and `Authorization` header. The token travels in clear over plain HTTP, so put the server behind TLS (a reverse proxy) when clients connect across a network you don't control.

## Read-Only Mode

Every tool is a read tool or a write tool, and says which through the MCP standard tool annotations: `readOnlyHint: true` for reads, `readOnlyHint: false` with `destructiveHint: true` for writes. A write tool changes the device (configuration, firmware, accounts, sessions, the Percepxion client) or this server's own state (`configure_provider`). Clients can use the hints to decide what to auto-approve, and the server can drop write tools entirely:

| Variable | Default | Description |
|---|---|---|
| `MCP_READ_ONLY` | `false` | `true` registers read tools only. A write tool isn't in the tool list, a call to one by name is refused with a "read-only" error, and `SLC_CLI_WRITE_ENABLED` and `SLC_CLI_YOLO` are treated as `false` whatever they're set to. |
| `MCP_WRITES_UNTIL` | unset | Whole epoch seconds, used only when `MCP_READ_ONLY` is `false`, at most 7 days after start-up. Write tools work until that time, measured on both the wall clock and the monotonic clock from start-up, whichever ends first. At that time the server disables them and sends `notifications/tools/list_changed` to connected clients, and any later write call is refused, even from a client still holding the old tool list. A time already past at start-up means read-only. |

Both fail closed: a value the server can't use means read-only, and the server logs why. That includes a fraction, a value above 1e10 (milliseconds rather than seconds) and a window longer than 7 days. Multi-step write tools such as `restart_px_client` check again before each device write, and the next `tools/list` after the deadline disables write tools even if the server's timer hasn't run yet. The server logs which state it started in. Write tools come back only with a restart, for example with a later `MCP_WRITES_UNTIL`:

```bash
MCP_WRITES_UNTIL=$(( $(date +%s) + 8*3600 )) python run_server.py   # write tools for the next 8 hours
```

In read-only mode `apply_config_commands` isn't available, so CLI `show` commands sent through it aren't either; the REST read tools cover status, ports, sessions, firmware and configuration export.

| Area | Read tools | Write tools |
|---|---|---|
| Auth & Sessions | `get_sessions`, `get_session` | `logout_device`, `terminate_session` |
| System | `get_system_status`, `get_system_version`, `get_system_identity`, `get_ztp_status`, `get_tpm_status`, `run_tpm_check` | `update_system_identity`, `reboot_device` |
| Network | `get_network_interfaces` | |
| Ports & Connections | `get_slc_ports`, `get_slc_port`, `get_connections`, `get_managed_devices`, `get_managed_device`, `get_cellular_status` | `review_port_discovery` |
| Firmware | `get_firmware_version`, `get_firmware_update_status`, `check_firmware_updates`, `get_firmware_bootbank`, `get_firmware_log` | `set_firmware_bootbank`, `firmware_update` |
| Config Management | `export_config_commands`, `export_config_for_edit`, `run_show_command` | `save_config`, `apply_config_commands`, `restore_config_baseline`, `factory_reset` |
| Users | `get_sysadmin_user` | `update_sysadmin_user` |
| Percepxion Client | `get_px_status`, `get_px_settings`, `test_px_connection`, `check_px_enrollment` | `start_px_client`, `stop_px_client`, `restart_px_client` |
| Admin | | `configure_provider` |

28 read tools, 16 write tools. `export_config_for_edit`, `get_px_settings` and `get_px_status` use `POST` on the device API but only return data, so they're read tools.

### SSH fallback for CLI-only status

Current SLC firmware runs only configuration commands through the API, so some status exists only as CLI output. `get_px_status`, `restart_px_client` (to confirm the client stopped) and `run_show_command` read it over SSH, using the device's API credentials. Only `show` commands run this way: the tools send fixed commands, and `run_show_command` accepts one validated `show` command that also passes the CLI policy. Host keys are checked: by default the device's key must already be in `SLC_SSH_KNOWN_HOSTS` (add it with `ssh-keyscan` after checking the fingerprint the error shows); `SLC_SSH_HOST_KEY_POLICY=tofu` saves it on first use instead. A factory reset gives the device new host keys, so remove its old entry (`ssh-keygen -R <address> -f <file>`) afterward. Output paging must be off for the account (the factory default); the tools refuse a session that pages. Accounts that need a second factor over SSH aren't supported.

## CLI Policy

The server enforces a CLI policy layer on top of the SLC device's own permission system. By default, `apply_config_commands` and the Percepxion client write tools (`start_px_client`, `stop_px_client`, `restart_px_client`) reject write commands unless explicitly enabled.

| Variable | Default | Description |
|---|---|---|
| `SLC_CLI_WRITE_ENABLED` | `false` | Allow write commands via `apply_config_commands`, `save_config`, `review_port_discovery` and px client tools |
| `SLC_CLI_YOLO` | `false` | Disable all CLI policy filtering. Never use in production. |
| `SLC_CLI_MAX_LENGTH` | `512` | Maximum command length in characters |
| `SLC_CLI_DENY_COMMANDS` | built-in list | Comma-separated additional commands to block |
| `SLC_CLI_PERMIT_COMMANDS` | unset | Comma-separated allowlist, if set, only these prefixes are permitted |

**Built-in deny list** (always blocked unless `SLC_CLI_YOLO=true`): `factory-reset`, `write erase`, `erase startup-config`, `erase flash`, `reload`, `reboot`, `format`, `shutdown`, `power off`, `reset system`, `init 0`, `halt`.

Read-only commands (`show`, `diag`, `ping`, `traceroute`, etc.) always pass this policy regardless of `SLC_CLI_WRITE_ENABLED`, and `get_px_status` is always permitted. The device decides what it runs: Current SLC firmware runs only `set` commands and the `admin banner`, `admin events`, `admin ftp`, `admin site`, `admin system`, `admin web` and `connect global` commands in a batch, and rejects the whole batch (code `INVALID_COMMAND`, nothing runs) if any line falls outside that list. Earlier firmware also ran other commands, `show` included. While the server is read-only (`MCP_READ_ONLY=true`, or `MCP_WRITES_UNTIL` has passed), `SLC_CLI_WRITE_ENABLED` and `SLC_CLI_YOLO` count as `false`.

This policy layer sits in addition to the SLC device's own user role restrictions. A command that passes the MCP policy layer can still be rejected by the device if the configured account lacks the required role.

## Credential Providers

**env (default):** Reads credentials from environment variables as described above. Per-device vars take priority over globals. Good for single-device or small lab setups.

**vault:** Reads from HashiCorp Vault KV v2 at path `slc/{device_id}`. Requires `VAULT_ADDR` and `VAULT_TOKEN` env vars. The Vault secret must contain `ip`, `username`, `password`, and optionally `totp_secret`. Good for production deployments where secrets are already in Vault.

**aws:** Reads from AWS Secrets Manager at secret name `slc/{device_id}`. Requires standard AWS credential configuration (IAM role, `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY`, or instance profile). Secret JSON must contain `ip`, `username`, `password`, and optionally `totp_secret`.

**azure:** Reads from Azure Key Vault. Set `AZURE_KEYVAULT_URL`; each device's secret is named `slc-{device_id}`, with any character other than a letter, digit or `-` replaced by `-` (device_id `slc9000.dc_a` reads secret `slc-slc9000-dc-a`). Change the prefix with `AZURE_KEYVAULT_SECRET_PREFIX`. The secret holds JSON with `ip`, `username`, `password` and optionally `totp_secret`. Authentication uses `DefaultAzureCredential`: managed identity or workload identity on Azure, `AZURE_CLIENT_ID` / `AZURE_TENANT_ID` / `AZURE_CLIENT_SECRET` for a service principal, or `az login`. The identity needs the **Key Vault Secrets User** role. Install with `pip install ".[azure]"`; the Docker image doesn't include it. Because of the character mapping, device_ids that differ only in `.` or `_` versus `-` share a secret.

**percepxion:** Looks up the device IP from the Percepxion device registry by device_id, using the Percepxion API. Requires `PERCEPXION_API_URL` (default `https://api.percepxion.ai`), `PERCEPXION_USERNAME`, `PERCEPXION_PASSWORD`. SLC credentials still come from `SLC_{KEY}_*` env vars. Use this when your device inventory is managed in Percepxion and IPs change.

**cyberark:** Retrieves credentials from CyberArk Central Credential Provider (CCP) REST API. Requires `CYBERARK_URL`, `CYBERARK_APP_ID`, `CYBERARK_SAFE`. Each SLC device must have an account stored in CyberArk with Object = device_id and Address = management IP. When `CYBERARK_CERT_PATH` and `CYBERARK_KEY_PATH` are set, mTLS is enabled automatically. See `.env.example` for all options.

**command:** Runs a command you configure for each device and reads the credentials from its output. Use it for 1Password, Bitwarden Secrets Manager, Infisical, Delinea, Keeper or an in-house script. Set `SLC_CREDENTIAL_COMMAND`; every `{device_id}` in it is replaced with the device_id, and the command also gets `SLC_DEVICE_ID` in its environment. It must print a JSON object with `ip`, `username`, `password` and optionally `totp_secret`:

```
SLC_CREDENTIAL_PROVIDER=command
SLC_CREDENTIAL_COMMAND=/usr/local/bin/slc-creds {device_id}
```

The command is split with shell-style quoting and run without a shell, so wrap pipes or `$VARS` in a script. device_ids are limited to letters, digits, `.`, `_`, `:` and `-`, and `SLC_KNOWN_DEVICE_IDS` is enforced before the command runs. `SLC_CREDENTIAL_COMMAND_TIMEOUT` sets the time limit in seconds (default 30). A non-zero exit fails the call with the exit status only. The first 200 characters of stderr go to the server log, never to the MCP client, and stdout is never logged. `configure_provider` can switch to this provider but can't change the command.

Switch providers at runtime without restarting:

```
configure_provider("vault")
```

## 2FA Support

When a device has 2FA enabled with TOTP (time-based one-time passwords), the server handles the challenge-response flow automatically. The login endpoint returns a challenge, the server generates the current TOTP code, and submits it in a second request.

To configure this, generate a TOTP secret on the device web UI and set the corresponding env var:

```bash
SLC_MYDEVICE_TOTP_SECRET=JBSWY3DPEHPK3PXP
```

The value is the base32 secret string, not a numeric code. PIN setup challenges (first-time 2FA activation where the device asks you to set a PIN) must be completed through the device web UI before the MCP server can authenticate. Only TOTP (`passcode`/`tokencode` challenge types) are handled automatically.

## CLI Command Routing

Two tools handle CLI commands and they behave differently. Pick based on reachability and whether synchronous output is worth the trade-off against fleet-wide dispatch.

`apply_config_commands` (this server, `POST /config/batch`) sends CLI configuration commands to the SLC device and returns synchronous output directly, in one call, no polling. Use this when you have direct network access to the device and want output immediately.

`send_direct_cli_command` (percepxion-mcp-server) dispatches CLI commands through Percepxion's async job system, useful for devices reachable only through Percepxion (no direct network path) or for fleet-wide dispatch. Output is retrievable, but not synchronously: poll `search_job_groups`/`get_job_group` until status reaches `"Completed"`, then call `get_cli_command_output` (percepxion-mcp-server v1.1.0+) for the actual device response text.

When both servers are configured: prefer `apply_config_commands` for a directly-reachable device where you want output in one call with no polling. Use `send_direct_cli_command` + `get_cli_command_output` for devices without direct network access, or for fleet-wide/bulk dispatch where the extra async round trip is an acceptable trade-off.

## Tool Reference

### Auth & Sessions

| Tool | Description |
|---|---|
| `logout_device(device_id)` | Invalidate the current API session token |
| `get_sessions(device_id)` | List all active sessions (web UI, API, WebTerm) |
| `get_session(device_id, session_id)` | Get details for a specific session |
| `terminate_session(device_id, session_id, confirm=True)` | Forcibly terminate a session |

### System

| Tool | Description |
|---|---|
| `get_system_status(device_id)` | System status (uptime, state, etc.) |
| `get_system_version(device_id)` | Firmware and software version |
| `get_system_identity(device_id)` | Hostname, device ID, serial number, site tag, rack location |
| `update_system_identity(device_id, hostname, site_tag, rack_row, rack_cluster, rack, confirm=True)` | Update any of these fields; the tool reads the current identity and sends it back with the changes |
| `get_ztp_status(device_id)` | Zero Touch Provisioning status |
| `get_tpm_status(device_id)` | Security chip (TPM) health, degraded mode, and whether the configuration is stored encrypted. SLC9000 firmware 9.8.0.0 or later |
| `run_tpm_check(device_id, check="health")` | One TPM diagnostic: `health`, `health_full`, `selftest`, `selftest_full`, `info`, `partstate` or `config`. SLC9000 firmware 9.8.0.0 or later |
| `reboot_device(device_id, confirm=True)` | Reboot the device |

### Network

| Tool | Description |
|---|---|
| `get_network_interfaces(device_id)` | All interface configurations and status |

### Ports & Connections

| Tool | Description |
|---|---|
| `get_slc_ports(device_id, status_filter=None, held_only=False)` | All serial ports and their status, with serial discovery results from SLC9000 firmware 9.8.0.0. `held_only` keeps ports in Quarantine or Error |
| `get_slc_port(device_id, port_id)` | Single port status (`port_id` is a string like `"1"`) |
| `get_connections(device_id)` | All active connections |
| `get_managed_devices(device_id)` | Managed device records, which can include devices no longer attached |
| `get_managed_device(device_id, managed_device_id)` | Single managed device status |
| `get_cellular_status(device_id)` | Cellular modem status (firmware_revision, signal_strength, imei, iccid, model, band, apn, state, and the carrier addresses from SLC9000 firmware 9.8.0.0) |

### Port discovery review

| Tool | Description |
|---|---|
| `review_port_discovery(device_id, port, action, confirm=True)` | Review a port that serial discovery holds in Quarantine or Error, over SSH (the API has no route for it). `action`: `accept` or `reject` a changed device, or `clear` a resolved issue. If the device asks a different question than the action answers, the review is cancelled and nothing changes (`ACTION_MISMATCH`). Requires `SLC_CLI_WRITE_ENABLED=true` |

### Firmware

| Tool | Description |
|---|---|
| `get_firmware_version(device_id)` | Installed firmware version |
| `get_firmware_update_status(device_id)` | Status of in-progress or completed update |
| `check_firmware_updates(device_id)` | Check for available updates |
| `get_firmware_bootbank(device_id)` | Active boot bank (1 or 2) |
| `set_firmware_bootbank(device_id, bank, confirm=True)` | Set boot bank for next reboot |
| `firmware_update(device_id, file_url, key, preserveconfig=True, reboot_after_update=False, description="", confirm=True)` | Update firmware from a URL the device downloads; `key` is the 32-character checksum published with the file |
| `get_firmware_log(device_id)` | Log from the most recent update |

### Config Management

| Tool | Description |
|---|---|
| `save_config(device_id, config_record, confirm=True)` | Write configuration records, in the form `export_config_for_edit` returns. The SLC stores changes as they're applied, so there's no separate save step. Needs `SLC_CLI_WRITE_ENABLED=true`, and is refused when `SLC_CLI_DENY_COMMANDS` or `SLC_CLI_PERMIT_COMMANDS` is set, because those lists can't be checked against records |
| `export_config_commands(device_id)` | Export config as replayable CLI commands |
| `run_show_command(device_id, command)` | Run one read-only `show` command on the device CLI over SSH and return its output (`data.output`). For status the API doesn't expose |
| `apply_config_commands(device_id, commands, confirm=True)` | Apply CLI configuration commands in one batch and return their output. Write commands need `SLC_CLI_WRITE_ENABLED=true`. A batch the device rejects returns the lines outside its allowlist in `unsupported_commands` |
| `restore_config_baseline(device_id, confirm=True)` | Restore the bootstrap configuration saved on the device, then reboot it |
| `export_config_for_edit(device_id, groups=None)` | Configuration records with current values, types and valid ranges. No `groups`: an index of record names. `groups=["consoleflow", ...]`: those records. `["ALLGROUPS"]`: everything (hundreds of KB). Secret-looking values are redacted |
| `factory_reset(device_id, confirm="FACTORY RESET", managed_device_data=False, containers=False)` | Reset the configuration to factory defaults and reboot (irreversible). The two flags also erase managed device and container data; they need SLC9000 firmware 9.8.0.0 or later |

### Users

| Tool | Description |
|---|---|
| `get_sysadmin_user(device_id)` | Sysadmin account configuration |
| `update_sysadmin_user(device_id, new_password, confirm=True)` | Change the sysadmin password, the only sysadmin attribute the API can change |

### Percepxion Client

Tools for managing the Percepxion cloud client running on the SLC device. Status is always readable; start/stop/restart require `SLC_CLI_WRITE_ENABLED=true`.

| Tool | Description |
|---|---|
| `get_px_status(device_id)` | Percepxion client status: enable state, connection, server URL, last heartbeat, as `data.message` text plus `data.parsed` fields (`client_status`, `running`, `registered_to`, `server_version`, `registered_at`, `messaging_connected_at`, `status_sent_at`). Read through the API where the firmware runs `show` commands, otherwise over SSH (`data.source`) |
| `get_px_settings(device_id)` | Client settings as fields: `connect_to` (cloud or onpremise), the `active` server block and both `cloud` and `onpremise` blocks (host, port, https, validate_certificates, messaging), Device ID, serial number, device name, intervals, update flags, timeouts, proxy (no password). REST only |
| `test_px_connection(device_id)` | The device's own connection test against its active registration host, parsed: `dns_resolved`, `tcp_connected`, `tls_version`, `http_status`, `reachable`, `error`. The device skips certificate checks in this test (`certificate_validation_tested: false`) |
| `check_px_enrollment(device_id, expected_mode=None, expected_host=None, run_connection_test=None)` | Why a device isn't managed in Percepxion: `verdict` (`HEALTHY`, `NO_DEVICE_ID`, `WRONG_INSTANCE`, `CLIENT_NOT_RUNNING`, `UNREACHABLE`, `NOT_REGISTERED`, `NO_TENANT`, `NOT_CONNECTED`), `fix_on`, `next_step`, and `import_payload` for percepxion-mcp-server `import_and_assign_devices`. Read-only |
| `start_px_client(device_id, confirm=True)` | Enable the Percepxion client (registers with cloud in ~30s) |
| `stop_px_client(device_id, confirm=True)` | Disable the Percepxion client (shutdown takes 60-120s) |
| `restart_px_client(device_id, confirm=True, timeout_seconds=120)` | Disable, wait for the client to stop, then enable. Polls `show px status` through the API or over SSH (`status_source`); if neither works it waits `timeout_seconds` and returns `stop_confirmed: false`. Always sends enable once it has sent disable |

### Admin

| Tool | Description |
|---|---|
| `configure_provider(provider)` | Switch credential provider (env, vault, aws, azure, percepxion, cyberark, command) |

## Multi-Server Claude Desktop Config

Configure both servers together for full device + fleet coverage:

```json
{
  "mcpServers": {
    "slc-mcp-server": {
      "command": "python3",
      "args": ["/path/to/slc-mcp-server/run_server.py"],
      "env": {
        "SLC_DEFAULT_IP": "192.168.100.76",
        "SLC_USERNAME": "sysadmin",
        "SLC_PASSWORD": "yourpassword",
        "SLC_VERIFY_SSL": "false"
      }
    },
    "percepxion-mcp-server": {
      "command": "python3",
      "args": ["/path/to/percepxion-mcp-server/percepxion_mcp.py"],
      "env": {
        "PERCEPXION_API_URL": "https://api.percepxion.ai/api",
        "PERCEPXION_USERNAME": "user@example.com",
        "PERCEPXION_PASSWORD": "yourpassword"
      }
    }
  }
}
```

## Claude Skill

[`skills/slc-device-ops/SKILL.md`](skills/slc-device-ops/SKILL.md) packages the operational knowledge for this server: sync-vs-async CLI routing, credential provider setup, confirm-before-write discipline, and the standard workflows (health check, port inspection, config backup/apply, firmware with boot banks, sessions, Percepxion client control). With the skill installed, Claude uses the tools correctly on the first try instead of rediscovering these patterns.

Install for all your projects:

```bash
mkdir -p ~/.claude/skills && cp -r skills/slc-device-ops ~/.claude/skills/
```

Or copy into a single project's `.claude/skills/` directory. The same file can be uploaded to claude.ai as a skill. Keep the skill in sync when tools change: `tests/test_skill_doc.py` fails the suite if tool names drift.

## Testing

```bash
cd /path/to/slc-mcp-server
python3 -m pytest tests/ -v
```

The test suite covers all 44 tools (35 for the SLC 9000 REST API, 7 for the Percepxion client and 2 CLI tools over SSH), including confirm guards, 2FA challenge flows, error body parsing, and new HTTP methods (PUT, DELETE, PATCH). No live device is required; tests use mocked HTTP responses.
