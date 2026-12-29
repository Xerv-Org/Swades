# Changelog

All notable changes to Swades are documented in this file.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.1.0] - 2026-12-29

### Added
- **Core Agent Engine (`main.py`):** Pure Python 3.10+ stdlib ReAct loop, shadow git checkpoints (`--undo`), built-in file/shell/web tools, budget caps, kill switch, and optional `bwrap` sandboxing.
- **Parallel Subagents:** Dynamic master-defined `spawn()` backed by `ThreadPoolExecutor`, workspace isolation with merge-back, conflict reporting, and live steering.
- **Always-On Daemon & Single-File Web UI (`swades_daemon.py`, `client/index.html`):** HTTP + SSE server (default `127.0.0.1:6081`) with `Last-Event-ID` replay, obsidian responsive UI for Desktop/Mobile/Android TV, and zero build step.
- **Always-On Routines (`engine/routines.py`):** `once`, `cron`, `webhook` (HMAC-SHA256), and chained `after_routine` jobs with `git worktree` isolation and `[SILENT]` suppression.
- **Universal Artifacts:** Structured workspace artifact tracking, preview, and raw download.
- **42 MCP Connector Presets (`plugins/connectors/presets.py`):** `17` `oauth2`, `1` `oauth2_pkce` (NeTuArk), `14` `none`/zero-auth, and `10` `api_key` presets (`17` HTTP, `25` stdio) with Human-in-the-Loop approval gates.
- **Unified Live Task-Plan & Progress System (`engine/plan_state.py`):** Atomic `plan.json` persistence, `plan_task` tool, `plan_updated` SSE event, `/v1/workspaces/{id}/plan`, Web UI `#planDock` animated 2×2 pulse checklist, and TUI `/plan`.
- **PC ↔ Phone Ephemeral Workspace Handoff (`engine/handoff_{pack,sandbox,auth,api}.py`, `handoff_cli.py`):** Git & plain-folder packing, vice-versa phone-born workspace pull, two-phase SHA-256 pull-and-wipe, conflict safety (`*.swades-remote` + `.swades_backup/`), path jail, `rlimit` resource caps, host-secret env scrubbing, process-group `SIGKILL`, disk quotas, 72h TTL reaper, and optional RFC 8628 Device Login.
- **Zero-Friction TUI Onboarding & Unified CLI (`tui.py`, `main.py`):** Provider/Ollama auto-detection, interactive `/setup` wizard, 1-command `/login`, clean wrapped command bar, and unified CLI routing (`python3 main.py`, `web`, `login`, `handoff`).
- **Release Docs, Templates & Zero-Dep CI:** `README.md`, `BREAK_SWADES.md`, `ARCHITECTURE.md`, `CONTRIBUTING.md`, `SECURITY.md`, `.github/ISSUE_TEMPLATE/`, `.github/PULL_REQUEST_TEMPLATE.md`, and `.github/workflows/ci.yml`.
