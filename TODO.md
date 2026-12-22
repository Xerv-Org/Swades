# Swades Unified Browser-Use (Path A: chrome-devtools-mcp) — 10-Phase Plan

Each phase must be 100% tested and verified (`unittest`, `tools/nocomments.py`, `py_compile`, `main.py --selftest`) before starting the next phase.

- [x] **Phase 1: Governance & Security Policy Engine (`plugins/browser_mcp/policy.py`)**
  - `review`/`auto`/`turbo` presets, `Deny > Ask > Allow`, `execute_url`/`download_url`, per-port loopback isolation, 9 sensitive Google subdomains, hard-blocked auth/payment hosts, SSRF/metadata/private-LAN guard, `view-source:` unwrap, iframe masking, secret scrubbing *before* truncation, upload quarantine (20/50MiB/100MiB + mandatory confirm), 15 blocked download extensions + `data:`/`blob:` confirm.
- [x] **Phase 2: `chrome-devtools-mcp` Stdio Client & `pageId` Tab Pool (`plugins/browser_mcp/client.py`)**
  - Spawn `npx -y chrome-devtools-mcp@latest` (`--no-usage-statistics`, `--no-performance-crux`, `--mute-audio`, `--userDataDir`, auto-detected Chromium), JSON-RPC stdio transport, `pageId` tab pool (`new_page`, `select_page`, `list_pages`, `close_page`), clean `SIGTERM`/`SIGKILL` teardown.
- [x] **Phase 3: Live AI Cursor HUD (`plugins/browser_mcp/cursor.py`)**
  - Closed Shadow DOM `pointer-events: none` overlay, smooth `cubic-bezier` glide, morphing glyphs (`pointer`, `type`, `scroll`), click ripple + bbox ring, edge-clamped `Thinking…` / step pill, auto-hide on `take_screenshot`, clean destroy.
- [x] **Phase 4: Hybrid Vision & Off-Screen SoM Router (`plugins/browser_mcp/vision.py`)**
  - Snapshot-first (`uid=gen_idx`), 7 vision escalation triggers, off-screen PIL `[uid]` Set-of-Mark rendering, WebP q80 / 2 MB offload handling, normalized `0–999` `click_at` math, rolling screenshot eviction (keep 1–2).
- [x] **Phase 5: Full Actuation, Telemetry, Profiling, Emulation & Artifacts (`plugins/browser_mcp/client.py` + `artifacts.py`)**
  - `click`/`dblClick`/`right`, `hover`, `drag`, `fill`, `fill_form`, `type_text`, `press_key`, `scroll`, `upload_file`, `handle_dialog`, `wait_for`, `evaluate_script`, `emulate`, `resize_page`, `list_console_messages`/`get_console_message`, `list_network_requests`/`get_network_request`, `performance_*`, `lighthouse_audit`, `configure_webauthn`, `list_3p_developer_tools`/`execute_3p_developer_tool`, screencast/artifact saving (`AGENT_HOME/artifacts/<session>/`).
- [x] **Phase 6: 9-Stage Isolated Browser Subagent FSM (`plugins/browser_mcp/loop.py`)**
  - Empty child context, zero shell/workspace file tools, `AGENT_BROWSER_MODEL` Flash default with strict no-silent-fallback on quota/auth errors, SHA-256 stuck-loop detector, step/token budget caps, cross-origin redirect hop gate.
- [x] **Phase 7: Terminal Co-Control & Auth Handoff (`plugins/browser_mcp/loop.py`)**
  - Inline `[y/c/a/e/n]` approval prompt (with domain edit), `SIGINT` instant takeover (`Browser: you took over`), 4-step pause-and-resume sign-in handoff (`Signed in, continue`).
- [x] **Phase 8: Compact Plugin Entrypoint (`plugins/browser_mcp/__init__.py`)**
  - Expose `browser_run`, `browser_tab`, `browser_act`, `browser_inspect`, `browser_profile`, `browser_resume` within `AGENT_PLUGIN_TOOLS` limits.
- [x] **Phase 9: `/browser` Routing & Cooperative Takeover (`tui.py`, `swades_daemon.py`)**
  - `/browser <task>` direct routing in `tui.py`, cooperative red `Stop` takeover (`Browser: you took over`) in `swades_daemon.py`.
- [x] **Phase 10: Live Smoke Test & Final Verification Gate**
  - End-to-end live test with `npx chrome-devtools-mcp` + local HTTP server + full regression suite.
