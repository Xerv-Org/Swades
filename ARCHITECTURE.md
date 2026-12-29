# Swades Architecture (`v0.1.0`)

Swades is a zero-dependency, pure Python 3.10+ standard library Agent OS designed so one runtime serves local terminal coding, an always-on Web UI daemon, and ephemeral cross-device handoffs.

## High-Level Topology

```text
+-----------------------+       HTTPS / RFC 8628        +-------------------------+
|  Local PC / Laptop    | <---------------------------> |  Remote / Phone Daemon  |
|  python3 main.py      |   POST /v1/auth/device/start  |  swades_daemon.py       |
|  - tui.py (login-free)|   /v1/handoff/{push,pull,...} |  - 127.0.0.1:6081       |
|  - Shadow Git + Plan  |   Two-phase SHA-256 wipe      |  - Sandbox + TTL reaper |
+-----------------------+                               +------------+------------+
                                                                     |
                                                                HTTP + SSE
                                                                     |
                                                        +------------v------------+
                                                        |  client/index.html      |
                                                        |  Desktop / Mobile / TV  |
                                                        |  Obsidian #planDock     |
                                                        +-------------------------+
```

## Module Responsibilities

| Module | Role |
| :--- | :--- |
| `main.py` | Core ReAct loop, built-in file/shell/web tools, parallel `spawn()` via `ThreadPoolExecutor`, shadow git checkpoints, unified CLI routing (`web`, `login`, `handoff`). |
| `swades_daemon.py` | Always-on HTTP + SSE server entrypoint (default `127.0.0.1:6081`). |
| `tui.py` | Native terminal UI with provider/Ollama auto-detect, `/setup`, `/plan`, `/login`, `/handoff`, and clean command bar. |
| `handoff_cli.py` | RFC 8628 Device Login & ephemeral handoff client (`push`, `list`, `status`, `pull`, `attach`, `abort`). |
| `engine/api.py` | `/v1` REST & SSE endpoints (`Last-Event-ID` replay, approvals, cancel). |
| `engine/auth.py` | Token & HS256 JWT owner isolation. |
| `engine/workspaces.py` | Workspace creation, listing, state persistence, and `plan.json` storage. |
| `engine/runner.py` | Async/threaded agent run lifecycle, HITL approvals, `killpg` cancellation, SSE event emission. |
| `engine/plan_state.py` | Single-source-of-truth thread-safe `PlanStore` (`plan.json`), atomic `os.replace` writes, `plan_updated` callbacks. |
| `engine/routines.py` | `once`, `cron`, `webhook` (HMAC-SHA256), and `after_routine` scheduler with `git worktree` isolation and `[SILENT]` suppression. |
| `engine/profiles.py` | Explicit plugin allowlists & tool caps for `code`, `bot`, and `hybrid` profiles. |
| `engine/git_ops.py` | Safe git diff, branch isolation, and worktree helpers. |
| `engine/handoff_pack.py` | Git & plain-folder packing/unpacking, SHA-256 verification, zero-clobber conflict strategies (`safe`/`branch`/`force` + `.swades_backup/`). |
| `engine/handoff_sandbox.py` | Path jail, Tar-Slip prevention, host-secret env scrubbing, POSIX `resource.setrlimit`, process-group `SIGKILL`, disk quotas, 72h TTL reaper. |
| `engine/handoff_auth.py` | RFC 8628 Device Authorization flow & hashed token store (`handoff_auth.db`). |
| `engine/handoff_api.py` | Remote handoff HTTP endpoints bridging CLI and Web UI. |

## State Layout (`SWADES_DAEMON_ROOT` / `AGENT_HOME`)

```text
<daemon_root>/
  workspaces/<workspace_id>/
    plan.json                 # Unified live task-plan checklist
    ...                       # Project files & workspace metadata
  handoffs/<handoff_id>/      # Ephemeral sandboxed handoff bundles (72h TTL)
  handoff_auth.db             # SQLite device-auth & hashed session tokens
```

## Key Invariants

1. **Two-Phase Pull-and-Wipe:** On `/handoff pull`, the server bundle is verified by SHA-256 and applied locally before the remote ephemeral copy is wiped. Conflicts retain the remote copy safely under `*.swades-remote` with backups in `.swades_backup/`.
2. **Thread-Safe Plan Persistence:** Every step transition in `engine/plan_state.py` writes atomically and fires `plan_updated` SSE events so TUI, Web UI `#planDock`, and handoff bundles stay consistent.
3. **Zero Core Dependencies:** Only Python 3.10+ stdlib modules are required by `main.py`, `swades_daemon.py`, `tui.py`, `handoff_cli.py`, and `engine/`.
4. **Reverse-Proxy SSE Deployment:** When fronting `swades_daemon.py` with a reverse proxy or edge gateway, disable response buffering so SSE tokens and heartbeats flush immediately:
   - `X-Accel-Buffering: no`
   - `Cache-Control: no-cache, no-transform`

## Extending Swades

- **Add a Plugin:** Create `plugins/<name>.py` exporting `setup(api)`, then register it in `engine/profiles.py` if it should run in Web UI profiles (`code`, `bot`, `hybrid`).
- **Add an MCP Connector Preset:** Add an entry inside `default_presets()` in `plugins/connectors/presets.py` with transport (`http` or `stdio`) and auth mode (`none`, `api_key`, `oauth2`, or `oauth2_pkce`).
- **Update Web UI:** Edit `client/index.html` keeping single-file zero-build structure, then verify with `node --check`.
