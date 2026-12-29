# Security Policy

## Default Posture

- **Localhost-only by default:** `swades_daemon.py` binds to `127.0.0.1:6081` unless explicitly overridden via `SWADES_BIND_HOST` / `SWADES_PORT`.
- **Login-free local coding:** `python3 main.py` runs completely locally with zero remote calls until you explicitly invoke `/login` or `/handoff`.
- **Environment scrubbing:** Subprocess commands executed via `run` only receive allowlisted environment variables; API keys and host secrets are never leaked into child processes.
- **Path containment:** Built-in file tools cannot escape the active workspace root or touch `AGENT_HOME`.
- **HITL Approval Gates:** Sensitive, destructive, and outbound actions can be gated behind interactive approvals (`--ask` in TUI or Approve/Reject in Web UI).

## Ephemeral Handoff & Multi-Tenant Hardening

The `engine/handoff_*` subsystem enforces defense-in-depth for remote/phone execution:
- **Directory jail & Tar-Slip prevention:** Extraction paths are strictly validated against the sandbox root (`engine/handoff_sandbox.py`).
- **Resource & process containment:** POSIX `resource.setrlimit` caps, disk quotas, and process-group `SIGKILL` on cancel/timeout.
- **Auth & token hygiene:** RFC 8628 Device Authorization flow with hashed tokens stored in `handoff_auth.db`, per-owner IDOR isolation, and HMAC-SHA256 verification on external webhooks.
- **Ephemeral cleanup:** Two-phase SHA-256 pull-and-wipe removes remote handoff bundles after a clean pull; a 72h TTL reaper cleans stale sandboxes.

## Reporting a Vulnerability

Please **do not** open a public issue with live exploit details or exposed credentials.
Instead, use GitHub Security Advisories (`https://github.com/Xerv-Org/Swades/security/advisories/new`) or email the maintainers with:
1. Affected version / commit SHA
2. Component (`main.py`, `swades_daemon.py`, `engine/handoff_*`, `plugins/*`)
3. Minimal reproduction steps and impact
