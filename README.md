<p align="left">
  <img src="https://xerv.netlify.app/assets/logos/swades-logo.png" alt="Swades Logo" width="76" />
</p>

# Swades

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![Dependencies: Zero](https://img.shields.io/badge/dependencies-0%20stdlib%20only-22c55e.svg)](#quick-start)
[![Version: v0.1.0](https://img.shields.io/badge/release-v0.1.0-f97316.svg)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-white.svg)](LICENSE)

A zero-dependency, self-hostable AI Agent OS in pure Python 3.10+ standard library.
One runtime powers a native TUI (100% login-free locally), a single-file obsidian Web UI (Desktop, Mobile & Android TV), vice-versa **PC ↔ Phone ephemeral workspace handoff**, live task-plan checklists, parallel subagents, `git worktree`-isolated routines, and **42 MCP/OAuth 2.1 connector presets**.

> **Break & Build Swades `v0.1.0` Hackathon** (`Dec 31, 2026 · 23:59 IST` → **Hard Cutoff: `April 5, 2027 · 23:59 IST` (`2027-04-05T18:29:59Z`)** · Judging `April 6–12, 2027` · Results `April 13, 2027`).
> Read [BREAK_SWADES.md](BREAK_SWADES.md) for the 100-point rubric, eligibility (`1–4` members, MIT License), disqualification rules, and [GitHub Issues](https://github.com/Xerv-Org/Swades/issues), then link your `#SwadesHackathon` demo on [NeTuArk](https://netuark.pages.dev/frontend/auth?invite=SWADES2026).
> Awards: **Verified Winner/Contributor Certificates, Permanent Founding Contributor Credit in `README.md` & Release Notes, and Core Maintainer Invites for top merged PRs.**

---

## Quick Start

### Linux / macOS

```bash
git clone https://github.com/Xerv-Org/Swades.git && cd Swades
python3 main.py            # Zero-friction TUI (auto-detects env keys & local Ollama; 100% login-free)
python3 main.py web        # Always-on Web UI daemon at http://127.0.0.1:6081
```

### Windows (PowerShell)

```powershell
git clone https://github.com/Xerv-Org/Swades.git; cd Swades
py main.py                 # Native TUI
py main.py web             # Web UI daemon at http://127.0.0.1:6081
```

### Optional Cross-Device Handoff (PC ↔ Phone)

```bash
python3 main.py login                  # Interactive RFC 8628 Device Login
python3 main.py handoff push           # Pack & push current workspace
python3 main.py handoff list           # List remote / phone-born workspaces
python3 main.py handoff pull <ws_id>   # Pull delta back & wipe ephemeral remote copy
```

---

## Feature Matrix (`v0.1.0`)

| Capability | Details |
| :--- | :--- |
| **Zero-Friction TUI** | Pure stdlib terminal UI (`tui.py`), auto-detects env API keys and local Ollama, interactive `/setup` wizard, 1-command `/login`, `/plan`, `/handoff`, and optional on-exit handoff (`SWADES_AUTO_HANDOFF=1`). |
| **Single-File Obsidian Web UI** | Responsive `client/index.html` with zero build step (Desktop, Mobile, Android TV), SSE live event streaming, and `#planDock` live checklist with animated 2×2 pulse. |
| **Unified Live Task-Plan** | `engine/plan_state.py` (`plan.json` per workspace), `plan_task` tool, `plan_updated` SSE event, `/v1/workspaces/{id}/plan`, synced across TUI, Web UI, and handoffs. |
| **PC ↔ Phone Ephemeral Handoff** | `engine/handoff_{pack,sandbox,auth,api}.py` + `handoff_cli.py`: git & plain-folder packing, vice-versa phone-born workspace pull, two-phase SHA-256 pull-and-wipe, `.swades_backup/` conflict safety, path jail, `rlimit` caps, env scrubbing, process-group `SIGKILL`, and 72h TTL reaper. |
| **Parallel Subagents** | Dynamic master-defined `spawn()`, `ThreadPoolExecutor` execution, workspace isolation with merge-back, conflict reporting, and live steering/messaging. |
| **Always-On Routines** | `engine/routines.py`: scheduled (`once`, `cron`), `webhook` (HMAC-SHA256), and chained `after_routine` jobs with `git worktree` isolation and `[SILENT]` suppression. |
| **Universal Artifacts** | Structured artifact creation, preview, and raw download across workspaces. |
| **42 MCP Connector Presets** | `plugins/connectors/presets.py`: **17** `oauth2`, **1** `oauth2_pkce` (NeTuArk), **14** `none`/zero-auth, **10** `api_key` (**17** HTTP, **25** stdio), with HITL approval gates. |

---

## Architecture Overview

| Path | Responsibility |
| :--- | :--- |
| `main.py` | Core ReAct agent loop, built-in tools, parallel `spawn()`, checkpoints, shadow git, and unified CLI routing (`web`, `login`, `handoff`). |
| `swades_daemon.py` | Always-on HTTP + SSE daemon (default `127.0.0.1:6081`). |
| `tui.py` | Zero-friction local terminal interface with `/setup`, `/plan`, `/login`, `/handoff`. |
| `handoff_cli.py` | Standalone & routed RFC 8628 device login and ephemeral handoff CLI. |
| `engine/` | `api.py`, `auth.py`, `git_ops.py`, `handoff_{api,auth,pack,sandbox}.py`, `plan_state.py`, `profiles.py`, `routines.py`, `runner.py`, `workspaces.py`. |
| `plugins/` | `browser.py`, `browser_mcp/`, `codeact.py`, `connectors/`, `cua.py`, `explainer_video.py`, `handoff.py`, `hardware.py`, `mail.py`, `mcp.py`, `notes.py`, `nta_search.py`, `rest.py`, `routines.py`. |
| `client/index.html` | Single-file obsidian Web UI (zero build step, Desktop/Mobile/TV). |
| `tests/` | Offline `unittest` test suite (`env -i` clean-room compatible). |

See [ARCHITECTURE.md](ARCHITECTURE.md) for the full topology diagram, state layout, and extension guides.

---

## Providers & Environment Variables

| Variable | Purpose |
| :--- | :--- |
| `AGENT_PROVIDER` | Provider selector (e.g. `groq`, `openrouter`, `gemini`, `openai`, `ollama`). |
| `AGENT_MODEL` / `AGENT_API_KEY` / `AGENT_BASE_URL` | Model name, API key, and custom OpenAI-compatible or local Ollama / `llama.cpp` endpoint. |
| `GROQ_API_KEY`, `OPENROUTER_API_KEY`, `GEMINI_API_KEY`, `OPENAI_API_KEY` | Provider-specific API keys auto-detected on boot. |
| `SWADES_BIND_HOST` / `SWADES_PORT` | Daemon bind address (default `127.0.0.1:6081`). |
| `SWADES_DAEMON_ROOT` / `SWADES_DAEMON_DB` / `SWADES_VAULT_HOME` | Daemon storage root, SQLite DB path, and encrypted/local vault directory. |
| `SWADES_JWT_SECRET` / `SWADES_API_TOKEN` | Daemon bearer/HS256 auth configuration. |
| `SWADES_DEFAULT_SERVER` / `SWADES_REMOTE_CONFIG` | Default remote handoff server URL and saved remote config path. |
| `SWADES_AUTO_HANDOFF` | Set to `1` to prompt/trigger automatic handoff on TUI exit. |
| `SWADES_HANDOFF_SANDBOX_ROOT` / `SWADES_CONTROL_DIR` | Ephemeral handoff sandbox root and control directory. |
| `SWADES_CUA_MODEL` | Optional vision model identifier for decoupled CUA workflows. |
| `AGENT_HOME`, `AGENT_FAST`, `AGENT_STRICT` | Local state home and execution mode toggles. |
| `SERPAPI_URL` / `NTA_SEARCH_KEY` | Optional web search backend settings. |

---

## Verification Commands

```bash
# 1. Syntax check core Python modules
python3 -m py_compile main.py swades_daemon.py tui.py handoff_cli.py engine/*.py

# 2. Validate client/index.html inline JS
python3 -c "import re, pathlib; txt=pathlib.Path('client/index.html').read_text(encoding='utf-8'); s=re.findall(r'<script[^>]*>([\s\S]*?)</script>', txt); open('/tmp/client_check.js','w').write('\n;\n'.join(x for x in s if x.strip()))" && node --check /tmp/client_check.js

# 3. Run clean-environment offline test suite
env -i PATH="$PATH" HOME="$(mktemp -d)" TERM="xterm-256color" python3 -m unittest discover -s tests -v
```

> **Verified test status (2026-12-29):** Clean-env run passed **93 / 94** tests (`test_01_main_selftest` failed locally at `main.py:3091` due to a local `.env` file overriding `openrouter` config inside `selftest()`).

---

## `v0.2.0` Vision: Apex Hybrid Computer Use (`swades-cua`)

Swades's roadmap introduces a decoupled **4-tier adaptive Computer Use sidecar** (`swades-cua`)—keeping Swades core 100% pure Python stdlib while routing across local reflexes (`<5ms`), CLI/CodeAct/MCP bypass (`<50ms`), raw CDP & OS accessibility trees (`100–200ms`), and zero-occlusion GPU compositor vision (`150–300ms`). Track and claim bounties in [GitHub Issues](https://github.com/Xerv-Org/Swades/issues).

## Contributing & Security

- [CONTRIBUTING.md](CONTRIBUTING.md) · [BREAK_SWADES.md](BREAK_SWADES.md) · [SECURITY.md](SECURITY.md) · [CHANGELOG.md](CHANGELOG.md)
