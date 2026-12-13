# SLC MCP Server, Tool Reference

41 tools: 33 cover the SLC 9000 REST API v2, 7 read or manage the Percepxion client on the device (`get_px_status`, `get_px_settings`, `test_px_connection`, `check_px_enrollment`, `start_px_client`, `stop_px_client`, `restart_px_client`) and `run_show_command` reads CLI-only status over SSH. API base path: `/api/v2`. Authoritative spec: `SLC-API-v2-9_7_0_0R21-bundled.yaml`.

All tools return `{"ok": true, "data": {...}}` on success or `{"ok": false, "error": "..."}` on failure.

22 are read tools (`readOnlyHint: true`) and 15 are write tools (`readOnlyHint: false`, `destructiveHint: true`). With `MCP_READ_ONLY=true`, or once `MCP_WRITES_UNTIL` has passed, write tools aren't listed and a call to one is refused. The README's Read-Only Mode section lists each tool's class.

## Admin

| Tool | Description | API endpoint |
|------|-------------|--------------|
| `configure_provider` | Switch active credential provider and clear session cache. Providers: `env`, `percepxion`, `vault`, `aws`, `azure`, `cyberark`, `command`. |, |

## Auth & Sessions

| Tool | Description | API endpoint |
|------|-------------|--------------|
| `logout_device` | Invalidate the current API session token. | `DELETE /user/login` |
| `get_sessions` | List all active sessions (web UI, API, WebTerm). | `GET /sessions` |
| `get_session` | Get details for a specific active session. | `GET /sessions/{session_id}` |
| `terminate_session` | Forcibly terminate an active session. Requires `confirm=True`. | `DELETE /sessions/{session_id}` |

## System

| Tool | Description | API endpoint |
|------|-------------|--------------|
| `get_system_status` | Get system health and status. | `GET /system/status` |
| `get_system_version` | Get firmware and software versions. | `GET /system/version` |
| `get_system_identity` | Get hostname, device ID, serial number, site tag and rack location. | `GET /system/identity` |
| `update_system_identity` | Update hostname, site tag or rack location (rack row, cluster, rack: 1-999). Reads the current identity and sends it back with the changes, since the device takes the whole identity in one write. Requires `confirm=True`. | `GET` then `POST /system/identity` |
| `reboot_device` | Reboot the device. Requires `confirm=True`. Returns 400 if a firmware update is in progress. | `POST /system/reboot` |
| `get_ztp_status` | Get Zero Touch Provisioning status. | `GET /system/ztp` |

## Network

| Tool | Description | API endpoint |
|------|-------------|--------------|
| `get_network_interfaces` | Get all interface configurations and status. | `GET /network/interfaces` |

## Ports & Connections

| Tool | Description | API endpoint |
|------|-------------|--------------|
| `get_slc_ports` | Get all serial port configurations and status. | `GET /ports` |
| `get_slc_port` | Get status for a single serial port. `port_id` is the port number as a string (e.g. `"1"`). | `GET /ports/{port_id}/status` |
| `get_connections` | Get all active connections. | `GET /connections` |
| `get_managed_devices` | Get inventory of all managed devices. | `GET /managed_devices` |
| `get_managed_device` | Get status of a single managed device. | `GET /managed_devices/{managed_device_id}/status` |

## Cellular

| Tool | Description | API endpoint |
|------|-------------|--------------|
| `get_cellular_status` | Get modem status: signal, IMEI, ICCID, APN, band, roaming, uptime. | `GET /cellular/status` |

## Firmware

| Tool | Description | API endpoint |
|------|-------------|--------------|
| `get_firmware_version` | Get installed firmware version. | `GET /firmware/version` |
| `get_firmware_update_status` | Get status of in-progress or completed update. | `GET /firmware/update_status` |
| `check_firmware_updates` | Check for available firmware updates. | `GET /firmware/check` |
| `get_firmware_bootbank` | Get active boot bank (1 or 2). | `GET /firmware/bootbank` |
| `set_firmware_bootbank` | Set boot bank for next reboot. Requires `confirm=True`. | `PUT /firmware/bootbank` |
| `firmware_update` | Update firmware from a URL the device downloads (`file_url`), with the 32-character checksum published with the file (`key`). Optional `preserveconfig` (default true), `reboot_after_update` (default false), `description`. The device refuses with code `NOT_ALLOWED` while its TPM is degraded or managed devices have critical work in progress or scheduled soon. Requires `confirm=True`. Monitor with `get_firmware_update_status`. | `POST /firmware/update` (JSON body) |
| `get_firmware_log` | Get log from the most recent firmware update. | `GET /firmware/log` |

## Config Management

| Tool | Description | API endpoint |
|------|-------------|--------------|
| `save_config` | Save running config to non-volatile storage. Requires `confirm=True`. | `POST /config/save` |
| `export_config_commands` | Export config as a list of replayable CLI commands. Useful for backup and drift detection. | `GET /config/commands` |
| `apply_config_commands` | Apply a list of CLI configuration commands in one batch, synchronously. `data.message` holds one entry per command. Requires `confirm=True`. Commands pass through CLI policy before sending; write commands need `SLC_CLI_WRITE_ENABLED=true`. Current SLC firmware runs only `set` commands and the `admin banner`, `admin events`, `admin ftp`, `admin site`, `admin system`, `admin web` and `connect global` commands in a batch, and rejects the whole batch (code `INVALID_COMMAND`, nothing runs) if any line falls outside that list. Earlier firmware also ran other commands, `show` included. A rejected batch returns the lines outside the list in `unsupported_commands`. | `POST /config/batch` |
| `restore_config_baseline` | Restore the saved baseline config. Requires `confirm=True`. Returns 404 if no baseline exists. | `POST /config/baseline` |
| `export_config_for_edit` | Configuration records with current values, types and valid ranges. No `groups` returns an index; named groups return those records; `ALLGROUPS` returns all. Secret-looking values are redacted. The device sends this body without its outer braces; the tool parses it. | `POST /config/edit` |
| `factory_reset` | Reset to factory defaults. Pass `confirm='FACTORY RESET'` (exact string). Irreversible. | `POST /config/factory_reset` |

## Users

| Tool | Description | API endpoint |
|------|-------------|--------------|
| `get_sysadmin_user` | Get sysadmin account config (password policy, dialback settings). | `GET /users/sysadmin` |
| `update_sysadmin_user` | Update sysadmin password, dialback settings. Requires `confirm=True`. | `PATCH /users/sysadmin` |

## Percepxion Client

These tools manage the Percepxion cloud client running on the SLC device. They route through `POST /config/batch` (CLI commands) since no REST endpoint exists for px client management. Status is always readable; write tools require `SLC_CLI_WRITE_ENABLED=true`.

| Tool | Description | API endpoint |
|------|-------------|--------------|
| `get_px_status` | Get Percepxion client status: enable state, connection, server URL, heartbeat, as text plus `data.parsed` fields. Always permitted. Where the firmware doesn't run `show` through the API, it reads the same output over SSH (`data.source: ssh`). | `POST /config/batch` (`show px status`), else SSH |
| `get_px_settings` | Client settings as structured fields from the `consoleflow` config record: connection mode, both server blocks, Device ID, serial number, name, intervals, flags, timeouts, proxy (no password). | `POST /config/edit` |
| `test_px_connection` | The device's connection test against the active registration host, parsed. The device doesn't check certificates in this test. | `POST /config/batch` (`show px connecttest`), or SSH |
| `check_px_enrollment` | Combines settings, status and (when unregistered) the connection test into one verdict, `fix_on`, `next_step` and an `import_payload` for percepxion-mcp-server. Read-only. | The three above |
| `start_px_client` | Enable the Percepxion client. Client registers with cloud in ~30s. Requires `confirm=True`. | `POST /config/batch` (`set px client enable`) |
| `stop_px_client` | Disable the Percepxion client. Shutdown takes 60-120s. Requires `confirm=True`. | `POST /config/batch` (`set px client disable`) |
| `restart_px_client` | Disable, wait for the client to stop, then enable. Polls `show px status` every 5s through the API or over SSH (`status_source`, default 120s timeout); if neither works it waits `timeout_seconds` and returns `stop_confirmed: false`. Once disable is sent, enable is always sent, also after a failed poll or a timeout. Requires `confirm=True`. | `POST /config/batch` |

## CLI reads over SSH

| Tool | Description | Transport |
|------|-------------|-----------|
| `run_show_command` | Run one read-only `show` command and return its output. The command must start with `show`, be one line, and use only letters, digits, spaces and `. _ - / : , =`; the CLI policy also applies. A command the CLI refuses returns code `CLI_ERROR`; SSH failures return `SSH_FAILED`. | SSH, host key checked per `SLC_SSH_HOST_KEY_POLICY` |

## Destructive Operation Safety

Tools that modify or delete device state require one of:
- `confirm=True`, boolean flag for reversible operations
- `confirm='EXACT STRING'`, literal string for irreversible operations (factory reset)

This is a deliberate design choice. Don't remove the guards.
