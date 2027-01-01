# Changelog

## [Unreleased]

## [1.7.0] - 2027-01-01

Checked against SLC9000 firmware 9.8.0.0R19. Firmware 9.7.0.2R1 or later is still supported; what needs 9.8.0.0 says so.

### Added
- **`review_port_discovery`**: reviews a device port that serial discovery holds in Quarantine or Error, over SSH, since the API has no route for it. `accept` or `reject` a changed device, or `clear` a resolved quarantine or error. The tool answers only the question it was asked for: any other question is cancelled with `ACTION_MISMATCH`, so nothing changes. Requires `confirm=True` and `SLC_CLI_WRITE_ENABLED=true`, and follows the CLI deny and permit lists.
- **`get_tpm_status` and `run_tpm_check`** (SLC9000 firmware 9.8.0.0 or later): the security chip's health, degraded mode and encrypted configuration storage, and its read-only diagnostics. Secure erase and decommission are deliberately not tools.
- `get_slc_ports`: `status_filter` keeps ports whose status or discovery state contains a text, and `held_only` keeps ports in Quarantine or Error, which wait for `review_port_discovery`. The tool documents the serial discovery fields that firmware 9.8.0.0 adds to each port.
- `factory_reset`: `managed_device_data` and `containers` also erase that data on firmware 9.8.0.0 or later. Both default to off, which keeps it.

### Fixed
- `factory_reset` waits up to 2 minutes for the answer. The reset takes longer than the usual 30 seconds, so the tool reported a connection error while the device was resetting. If no answer comes, the error says the reset has probably started.
- The server signs out of each device when it stops or changes credential provider. Before, every start left a REST API session open on the device, and logins fail once an SLC has 20 of them.
- `get_firmware_update_status` returns the status and the log lines during and after an update. The device's answer isn't valid JSON then, and the tool returned it as raw text.
- Firmware 9.8.0.0 puts a line break inside a text value of `GET /ports` when a port is in Quarantine, which makes the answer invalid JSON. The server now reads it, so `get_slc_ports` returns the ports on such a device instead of the raw text. When the device answers with every state Unknown, a filtered call asks again, then returns an error instead of an empty list.
- **`save_config` failed on every call** with "Cannot find 'config_record' in json payload" (#19). It now writes the configuration records you pass, in the form `export_config_for_edit` returns, and refuses redacted values. Like `apply_config_commands`, it needs `SLC_CLI_WRITE_ENABLED=true`; it is refused when `SLC_CLI_DENY_COMMANDS` or `SLC_CLI_PERMIT_COMMANDS` is set, since records can't be checked against those lists. The SLC stores changes as they're applied, so there was never a separate save step: without records the tool says so instead of failing.
- **`update_sysadmin_user` failed on every call.** It sent the password under a name the device doesn't accept. It now changes the password. The `allow_dialback` and `dialback_number` parameters are gone: the API can't change them.
- `restore_config_baseline`: the documentation now says that the device reboots after the restore.
- `get_cellular_status`: the documentation no longer presents `ipv4_address` as the carrier address. On an NTC modem it's the internal USB link; firmware 9.8.0.0 adds `carrier_ipv4_address` and `carrier_ipv6_address`.
- `get_managed_devices`: the documentation says that the list can include devices no longer attached.

## [1.6.0] - 2026-12-12

### Added
- **SSH fallback for CLI-only status.** Current SLC firmware runs only configuration commands through the API. `get_px_status` now reads `show px status` over SSH there and returns parsed fields (`client_status`, `running`, `registered_to`, `server_version`, `registered_at`, `messaging_connected_at`, `status_sent_at`) alongside the text, with `data.source` saying which path answered. `restart_px_client` confirms the stop over SSH instead of waiting blind (`status_source`).
- **`run_show_command`**: runs one read-only `show` command on the device CLI over SSH. The command must be a single `show ...` line of plain characters and pass the CLI policy; it's refused before connecting otherwise.
- **Percepxion enrollment checks.** `check_px_enrollment` says why a device isn't managed in Percepxion (`verdict`), whether the fix is on the device, in Percepxion or in provisioning (`fix_on`), the next step, and the `import_payload` (Device ID, serial number, name, description) that percepxion-mcp-server's `import_and_assign_devices` takes. It can check the device against the instance it should use (`expected_mode`, `expected_host`). Read-only.
- **`get_px_settings`**: the Percepxion client settings as structured fields, cloud and on-premises blocks included, from the REST API. The proxy password is never returned.
- **`test_px_connection`**: the device's own connection test against its registration host, parsed (DNS, TCP, TLS, HTTP status, reachable).
- `get_px_status` parses more: `registered`, `registered_mode` (cloud or on-premises), `tenant_assigned` (false when Percepxion has the device in no organization), web control and telemetry handshake state, and status lines that report a failure (`errors`).
- SSH uses the device's API credentials and checks host keys: `SLC_SSH_HOST_KEY_POLICY=strict` (default, the key must already be in `SLC_SSH_KNOWN_HOSTS`, `~/.ssh/known_hosts` by default) or `tofu` (save on first use, refuse a changed key). The errors name the fingerprint and the command to trust or forget a key. `SLC_SSH_PORT` and `SLC_SSH_TIMEOUT` set the port and timeout. Sessions that page output are refused. New dependency: paramiko 5.

### Fixed
- **`export_config_for_edit` failed on every call.** It sent an empty body, which the device rejects, and the device's answer isn't valid JSON (it lacks the outer braces). The tool now sends the group selection and parses the answer. With no `groups` it returns an index of configuration records; pass group names for their fields. Secret-looking values are redacted.
- **Requests that hung until the timeout.** On some SLC firmware the API routes that read a request body (`/config/batch`, `/system/identity`, `/network/interfaces`) receive only the first part of a request whose headers and body arrive in separate writes, and never answer. `apply_config_commands`, `get_px_status`, the Percepxion client tools and `update_system_identity` timed out there. POST, PUT and PATCH requests, and the login, now go out in a single write.
- **Errors reported as success.** The SLC API can answer HTTP 200 with an error in the body (`{"status": 400, "code": ..., "message": [...]}`). Those responses are now errors, with the device's message and its `code`.
- `restart_px_client` no longer leaves the Percepxion client disabled. It checks first that the device answers, always sends enable once it has sent disable (also after a failed status poll or a timeout), and on firmware that can't report the client status waits `timeout_seconds` and returns `stop_confirmed: false`.
- `apply_config_commands`: a batch the device rejects returns the lines outside its allowlist in `unsupported_commands`. The documentation no longer says `show` and `diag` always run: current SLC firmware runs only `set` and a few `admin` and `connect global` commands in a batch.
- `firmware_update` sent only `preserveconfig`, which the device rejects. It now takes `file_url` and `key` (the 32-character checksum published with the firmware file), plus optional `reboot_after_update` and `description`, and sends them as a JSON body, which the device accepts (the documented multipart form needs a browser `Referer` header).
- `update_system_identity` sent a `description` field the API doesn't have, and a partial identity, which current firmware rejects. It now takes `hostname`, `site_tag`, `rack_row`, `rack_cluster` and `rack`, reads the current identity and sends it back with the changes. The `description` parameter is gone.
- A 403 with code `NOT_ALLOWED` (the device deferring a firmware update, reboot or factory reset while its TPM is degraded or managed devices have critical work in progress or scheduled soon) is reported with the device's text instead of as a permissions problem. Login failures include the device's message, such as the session limit.
- `get_firmware_update_status` and other read tools no longer raise when the device returns invalid JSON (as `/firmware/update_status` can after an update); the text comes back in `data.raw`.

### Changed
- `/config/batch` requests time out after `SLC_BATCH_TIMEOUT` seconds (default 90) instead of `SLC_REQUEST_TIMEOUT`.

## [1.5.0] - 2026-11-27

### Added
- **Read-only mode and a write window.** Every tool now carries the MCP standard annotations: `readOnlyHint: true` on the 22 read tools, `readOnlyHint: false` and `destructiveHint: true` on the 15 write tools. `MCP_READ_ONLY=true` registers read tools only, refuses a write tool called by name with a "read-only" error, and treats `SLC_CLI_WRITE_ENABLED` and `SLC_CLI_YOLO` as `false`. `MCP_WRITES_UNTIL` (whole epoch seconds, at most 7 days ahead) keeps write tools on until that time, measured on the wall and monotonic clocks, then disables them, sends `tools/list_changed` and refuses later write calls; a time already past at start-up, or a value the server can't use, means read-only. Both default to off, so the tool list and behavior are unchanged unless they're set. A test fails on any new tool declared without a read or write class.

## [1.4.0] - 2026-11-15

### Added
- **Streamable HTTP and SSE transports.** `MCP_TRANSPORT=http` serves Streamable HTTP at `/mcp`, `sse` serves legacy HTTP+SSE at `/sse`, and `both` serves the two from one process on `MCP_HOST`:`MCP_PORT` (default `127.0.0.1:8770`). stdio stays the default, so existing configurations are unchanged. On a non-loopback address the server refuses to start without a bearer token (`MCP_AUTH_TOKEN` or `MCP_AUTH_TOKEN_FILE`, at least 16 characters) and `MCP_ALLOWED_HOSTS`, and checks the `Host` and `Origin` headers of every request. `configure_provider` is disabled on the HTTP transports.

## [1.3.0] - 2026-11-15

### Added
- **Azure Key Vault credential provider.** `SLC_CREDENTIAL_PROVIDER=azure` reads each device's credentials from the Key Vault at `AZURE_KEYVAULT_URL`, secret `slc-{device_id}` (characters Key Vault doesn't allow become `-`; prefix set by `AZURE_KEYVAULT_SECRET_PREFIX`), holding JSON `ip`, `username`, `password` and an optional `totp_secret`. Authentication uses `DefaultAzureCredential`, so managed identity, workload identity, a service principal or `az login` all work. Access-denied, missing-secret, no-identity and unreachable-vault failures each return a specific error, and secret values never appear in one. Install with the new `azure` extra. `configure_provider` accepts `azure`.

## [1.2.0] - 2026-11-13

### Added
- **`command` credential provider.** `SLC_CREDENTIAL_PROVIDER=command` runs `SLC_CREDENTIAL_COMMAND` for each device, with `{device_id}` substituted and `SLC_DEVICE_ID` in the command's environment, and reads `ip`, `username`, `password` and an optional `totp_secret` from the JSON it prints. Any secrets manager with a CLI works this way (1Password, Bitwarden Secrets Manager, Infisical, Delinea, Keeper, an in-house script). The command runs without a shell, device_ids are restricted to a safe character set, `SLC_KNOWN_DEVICE_IDS` is enforced first, the timeout is configurable (`SLC_CREDENTIAL_COMMAND_TIMEOUT`, default 30 seconds) and the command's output never reaches the MCP client: a failure returns the exit status, and the first 200 characters of stderr go to the server log only. `configure_provider` accepts `command`.
- **`_FILE` variables.** Every username, password and TOTP secret variable read by the `env` and `percepxion` providers, including `PERCEPXION_USERNAME` and `PERCEPXION_PASSWORD`, accepts a `_FILE` form that reads the value from the first line of a file, for Docker and Kubernetes secrets. Setting both a variable and its `_FILE` form is an error.

### Fixed
- `configure_provider` no longer leaves `SLC_CREDENTIAL_PROVIDER` switched when the new provider fails to initialize. It restores the previous provider and returns an error instead of raising.

### Security
- Lockfile refresh for 18 advisories reported by `pip-audit`: Authlib 1.7.2 to 1.9.5, FastMCP 3.4.7 to 3.4.11 (latest 3.x, GHSA-7xgj-8392-5q4r among others), joserfc 1.7.4 to 1.8.0, dnspython 2.8.0 to 2.9.2, certifi 2026.7.22 to 2026.10.23 and opentelemetry-api 1.44.0 to 1.45.2. `pip-audit` reports no known vulnerabilities in the new lockfile.

## [1.1.1] - 2026-10-19

### Added
- **Continuous integration** (`.github/workflows/ci.yml`): every pull request and push to `main` runs the test suite on Python 3.11 and 3.12 against the hash-verified lockfile, a `pip-audit` scan of locked dependencies, a `gitleaks` scan of full git history, and a container build. The dependency audit also re-runs weekly. Workflow actions are pinned to commit SHAs and kept current by Dependabot.
- **Pull request template** with the verification checklist expected before review.

### Fixed
- **Tool count in the docs**: `README.md` said the test suite covers 33 tools and `docs/tools.md` said all 37 tools cover the REST API. The server registers 37 tools: 33 for the SLC 9000 REST API v2 and 4 Percepxion client tools. Both docs now say so.
- **Lockfile now resolves for every supported Python** (`requirements.txt`): it was compiled on Python 3.12 only, so `pip install -r requirements.txt` failed hash verification on Python 3.11 (`backports.tarfile` unpinned), which broke the Docker image build on its `python:3.11-slim` base. Regenerated as a universal lockfile with platform and version markers.

### Security
- PyJWT 2.13.0 to 2.15.1 and urllib3 2.7.0 to 2.8.0 in the lockfile, resolving published advisories reported by `pip-audit`. No other pinned versions changed.
- mcp SDK 1.29.0 to 1.30.0 in the lockfile, resolving CVE-2026-59951 reported by `pip-audit`. No other pinned versions changed.

## [1.1.0] - 2026-08-27

### Added
- **Claude skill** (`skills/slc-device-ops/SKILL.md`): packages the operational knowledge for this server for any Claude user: setup with all five credential providers, sync-vs-async CLI routing, confirm-before-write discipline, workflows (health check, port/managed-device inspection, config backup/apply/restore, firmware with boot banks, sessions, Percepxion client control), and the capability split vs. percepxion-mcp-server. Install by copying into `~/.claude/skills/`; see the README's Claude Skill section.
- **Skill drift guard** (`tests/test_skill_doc.py`): fails the suite when tool names in the skill drift from `server.py`, in either direction (skill mentions a tool that doesn't exist, or a registered tool goes undocumented). `docs/adding-new-tools.md` Step 4 now includes the skill-update step.

### Changed
- **Dependency lockfile refreshed** (`requirements.txt`): fastmcp 3.4.4 to 3.4.7, mcp SDK 1.28.1 to 1.29.0, cryptography 49 to 50, boto3 1.43.47 to 1.43.69, plus transitive bumps. All within existing `pyproject.toml` ranges.

### Fixed
- **README CLI Command Routing guidance was stale**: documented `send_direct_cli_command` (percepxion-mcp-server) as unable to return CLI output at all ("only job status comes back... via MQTT"), directing all output-needing CLI calls to `apply_config_commands` here instead. As of percepxion-mcp-server v1.1.0, output is retrievable via a new `get_cli_command_output` tool. Updated the Capability Split table and CLI Command Routing section to route by reachability (direct device access vs. Percepxion-only) and sync-vs-async preference, not by output availability.

## [1.0.0] - 2026-07-11

### Added
- **Audit logging** for device-modifying tools (`reboot_device`, `factory_reset`, `apply_config_commands`, `update_sysadmin_user`): logs tool name, device_id, and action detail once the confirm/policy gate passes. CLI commands referencing sensitive keywords (password, secret, token, community, snmp) are redacted; passwords and dialback numbers are never logged.
- **`SLC_KNOWN_DEVICE_IDS`** env var: opt-in comma-separated allow-list for the `env` credential provider. When set, rejects any `device_id` not in the list before attempting the default-credential fallback.
- **Hash-pinned `requirements.txt`** (generated via `pip-compile --generate-hashes`) and version-bounded dependencies in `pyproject.toml`, for reproducible, supply-chain-safer builds.
- **`.dockerignore`** and an explicit `[build-system]` table in `pyproject.toml`.
- **Percepxion client tools**: four new tools for managing the Percepxion cloud client on an SLC device: `get_px_status`, `start_px_client`, `stop_px_client`, `restart_px_client`. Restart uses polling (`show px status` every 5s, default 120s timeout) because client shutdown takes 60-120 seconds. Write tools require `SLC_CLI_WRITE_ENABLED=true`; status is always readable.
- **CLI security policy** (`cli_policy.py`): server-side policy layer enforced before any CLI command reaches the device. Read-only by default (`SLC_CLI_WRITE_ENABLED=false`). Built-in deny list blocks destructive commands (`factory-reset`, `reload`, `reboot`, etc.). Configurable via `SLC_CLI_YOLO`, `SLC_CLI_MAX_LENGTH`, `SLC_CLI_DENY_COMMANDS`, `SLC_CLI_PERMIT_COMMANDS`. Policy applies to `apply_config_commands` and all px client write tools.
- **Docker instructions** in README: build and run commands, `.env` file usage, single-device env var example.
- **CLI Policy section** in README: documents all five env vars, built-in deny list, read-only default behavior, and the relationship to the SLC device's own role system.
- **CyberArk credential provider** (`providers/cyberark.py`): new fifth credential backend for enterprise deployments. Retrieves SLC device credentials from CyberArk Central Credential Provider (CCP) REST API. AppID-only by default; mTLS activates automatically when `CYBERARK_CERT_PATH` and `CYBERARK_KEY_PATH` are set. Device IP pulled from the CyberArk account's Address field, with fallback to `SLC_{KEY}_IP` env vars.
- **Dockerfile**: containerized deployment support.
- **LICENSE**: MIT license.

### Fixed
- **Docker packaging bug**: the container failed at startup with `ModuleNotFoundError: No module named 'slc_mcp'` because the Dockerfile never installed the local package, only `requirements.txt`. Fixed by adding a `pip install --no-cache-dir --no-deps .` step after `src/` is copied.
- **`SLC_VERIFY_SSL` insecure by default**: `client.py` defaulted TLS certificate verification to *off* when the env var was unset, contradicting the documented default of `true`. Now defaults to verified; explicitly disabling it now logs a warning instead of failing silently.
- **CLI policy bypass via embedded newlines**: `check_command` normalized whitespace (collapsing `\n`/`\r` into spaces) before checking the deny-list, letting a single command string like `"show version\nreload\nwrite erase"` read as one harmless read-only command and smuggle destructive commands past the policy. Commands with embedded newlines or carriage returns are now rejected outright.
- **`env` credential provider silent fallback**: any unrecognized `device_id` silently fell back to `SLC_DEFAULT_IP`/`SLC_USERNAME`/`SLC_PASSWORD` with no signal. Now logs a warning on fallback (see `SLC_KNOWN_DEVICE_IDS` above for opt-in strict mode).
- **Non-root Docker user**: README documented "The Dockerfile uses a non-root user by default," but the Dockerfile never actually did this. Now runs as an unprivileged `appuser`.
- **`apply_config_commands` critical bug**: the `/config/batch` endpoint requires `commands` as a newline-delimited string, not a JSON array. Every prior call sent `{"commands": [...]}` and received `INVALID_JSON` from the device. Fixed to `{"commands": "\n".join(commands)}`.
- **`client.py` auth error messages**: `login()` now distinguishes 401 (invalid credentials), 403 (account locked or insufficient permissions), and 503 (auth service unavailable) instead of a generic HTTP status message. All five HTTP methods similarly distinguish 401 (session expired / invalid credentials) from 403 (insufficient permissions for the operation) with actionable error text.
- **README prerequisites**: removed the requirement for "sysadmin account", any account with permissions appropriate for the requested operations works.
- `registry.py`: corrected Percepxion device lookup from `GET /v3/device/get?id=` to `POST /v3/device/get` with JSON body `{"device_id": [device_id]}`. The old GET form was unsupported by the current Percepxion API and silently returned 404.
- `registry.py`: login now stores and uses both `x-mystq-token` and `x-csrf-token`. The old implementation discarded `csrf_token`, causing 403s on subsequent device lookups.
- `.env.example`: updated `PERCEPXION_API_URL` default from `https://api.consoleflow.com` (legacy alias) to `https://api.percepxion.ai`.
- `configure_provider` tool: `cyberark` added to the valid provider list.
- `README.md`: updated percepxion-mcp-server link to `Lantronix/percepxion-mcp-server`.
- `config/setup-instructions.md`: stale `git clone` URL pointed at the archived `keelhaulin/slc-mcp-server` fork; corrected to `Lantronix/slc-mcp-server`.

### Changed
- R21 API (9.7.0.0R21) review complete. No new endpoints vs R17. Two minor spec clarifications in `/user/login` (example type corrections) and `/ports/{ID}/action` (duplicate path parameter removed). No tool changes required.

## [0.1.0], initial release

- 33 MCP tools covering the SLC 9000 REST API v2: sessions, system, network, ports, managed devices, cellular, firmware, config management, users
- Credential providers: env, percepxion, vault, aws
- 2FA support: automatic TOTP challenge-response via `pyotp`
- Integration test suite with mocked HTTP (no live device required)

[Unreleased]: https://github.com/Lantronix/slc-mcp-server/compare/v1.7.0...HEAD
[1.7.0]: https://github.com/Lantronix/slc-mcp-server/compare/v1.6.0...v1.7.0
