# Break & Build Swades (`v0.1.0` Hackathon Playbook)

This is **`v0.1.0`**. Test it, break it, build whatever you want on top of it, and push your PR to `main`.

Swades is **pure Python 3.10+ standard library** in core — no npm build step, no heavy runtime, and it runs on Linux, macOS, Windows, and Android Termux.

---

## 3 Open Tracks

1. **Break Swades (QA, Stress Testing & Red-Teaming)**
   Hunt real edge cases across Windows/macOS/Linux/Termux:
   - Ephemeral Handoff sandbox isolation, Tar-Slip/path-jail defense, and `.swades_backup/` conflict resolution
   - Live Task-Plan concurrency (`plan.json` persistence, SSE replay, TUI `/plan` sync)
   - `git worktree` background routines & webhook HMAC-SHA256 verification
   - Concurrent workspaces & parallel subagent merge conflicts
   - SSE streaming stability, Universal Artifacts, and HITL approvals

2. **Build Swades (Features, Connectors & UX)**
   Add MCP connectors, TUI slash commands, Web UI ergonomics, provider presets, or engine resilience upgrades.

3. **Wildcard**
   Ship any creative autonomous workflow or plugin powered by Swades.

---

## Flagship `v0.2.0` Engineering Bounties

Claim these directly from the [GitHub Issues tab](https://github.com/Xerv-Org/Swades/issues):
- **`[v0.2.0 Epic] swades-cua`:** 4-Tier Adaptive Hybrid Computer Use Engine (Browser + Native OS)
- **Raw CDP Browser Engine:** Batched micro-DSL, flattened iframes/Shadow DOM, full DevTools telemetry
- **Native Cross-Platform OS Driver:** `AT-SPI2` / `UI Automation` / `AXUIElement`, zero-occlusion compositor vision & delta-frame pipelining
- **Interactive CUA Safety Layer:** Transparent `"Just Show Me"` overlay, `<10ms` kill switch & HITL auth handoff

---

## Engineering Rules

- **`0` external Python dependencies** in Swades core (optional sidecars/MCP servers must remain strictly decoupled).
- Clean-env `python3 -m unittest discover -s tests` passing + new tests for new functionality.
- If `client/index.html` is edited: preserve the single-file obsidian UI, Desktop/Mobile/TV responsiveness, and pass `node --check`.
- Bring your own API key (Groq, OpenAI-compatible, or local `llama.cpp` / Ollama).

---

## 2-Step Submission Flow

1. Open a **Pull Request** or reproducible **Bug Report** on [github.com/Xerv-Org/Swades](https://github.com/Xerv-Org/Swades).
2. Post a short demo video + build/break log tagged **`#SwadesHackathon`** on **NeTuArk** via the instant-access invite:
   **[https://netuark.pages.dev/?invite=SWADES2026](https://netuark.pages.dev/?invite=SWADES2026)**
   *(Bonus credit for publishing directly via Swades's built-in `netuark` MCP connector. Kaggle participants: link both your GitHub PR/Issue and NeTuArk post in your Kaggle Notebook.)*

---

## Recognition & Perks

- Verified **Winner / Contributor Certificate**
- Permanent **Founding Contributor** credit in `README.md` and release notes
- **Core Maintainer** invites for top merged contributors
