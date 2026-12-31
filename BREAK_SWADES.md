# Break & Build Swades (`v0.1.0`)

Test `v0.1.0`, report reproducible breaks, or build features and bounties on top of Swades and open a Pull Request or Issue on `Xerv-Org/Swades`.

Swades is pure Python 3.10+ standard library in core — no build step and zero core pip dependencies across Linux, macOS, Windows, and Android Termux.

---

## Official Schedule (Locked)

| Milestone | Date & Time |
| :--- | :--- |
| **Start** | `December 31, 2026 · 23:59 IST` (`2026-12-31T18:29:59Z`) — Open immediately |
| **Hard Submission Deadline** | `April 5, 2027 · 23:59 IST` (`2027-04-05T18:29:59Z`) — Automated cutoff, zero late entries |
| **Evaluation, CI Audit & Judging** | `April 6, 2027 – April 12, 2027` |
| **Results, Certificates & Invites** | `April 13, 2027` |

---

## Eligibility, Team Size & License

- **Eligibility:** Open globally to individuals or teams of **1–4 members**. Multiple submissions are allowed, each tracked via its own Pull Request or Issue.
- **License & IP:** All submissions are contributed under the repository **MIT License** (`LICENSE`).

---

## 3 Open Tracks

1. **Break Swades (QA, Stress Testing & Red-Teaming)**
   Hunt reproducible edge cases across Windows/macOS/Linux/Termux:
   - Ephemeral Handoff sandbox isolation, Tar-Slip/path-jail defense, and `.swades_backup/` conflict resolution
   - Live Task-Plan concurrency (`plan.json` persistence, SSE replay, TUI `/plan` sync)
   - `git worktree` background routines & webhook HMAC-SHA256 verification
   - Concurrent workspaces & parallel subagent merge conflicts
   - SSE streaming stability, Universal Artifacts, and HITL approvals
2. **Build Swades (Features, Connectors & UX)**
   Add MCP connectors, TUI commands, Web UI ergonomics, provider presets, or engine resilience upgrades.
3. **Wildcard**
   Ship an autonomous workflow or plugin powered by Swades.

## Flagship `v0.2.0` Engineering Bounties

Claim tasks from [GitHub Issues](https://github.com/Xerv-Org/Swades/issues):
- **`#1` `[v0.2.0 Epic] swades-cua`:** 4-Tier Adaptive Hybrid Computer Use Engine (Browser + Native OS)
- **`#2` Raw CDP Browser Engine:** Batched micro-DSL, flattened iframes/Shadow DOM, full DevTools telemetry
- **`#3` Native Cross-Platform OS Driver:** `AT-SPI2` / `UI Automation` / `AXUIElement`, zero-occlusion compositor vision & delta-frame pipelining
- **`#4` Interactive CUA Safety Layer:** Transparent `"Just Show Me"` overlay, `<10ms` kill switch & HITL auth handoff
- **`#5`–`#9` Core, Cross-Platform & UX Issues:** Windows/worktree hardening, on-demand MCP tool discovery, subagent TPM routing, TUI subagent steering, and `/login` & `/handoff` pairing polish

---

## Mandatory Submission Criteria (All Required)

1. **GitHub Entry Before Cutoff:** Pull Request or reproducible Bug Report opened on `https://github.com/Xerv-Org/Swades` on or before `2027-04-05T18:29:59Z` (`April 5, 2027 · 23:59 IST`).
2. **Passing CI:** GitHub Actions CI green (`0` external Python core dependencies; `py_compile`, `unittest`, and `node --check` passing).
3. **Strict Compliance with All 8 Swades Code Rules:** Read [CONTRIBUTING.md](CONTRIBUTING.md) (`0` untested code, `0` `//TODO`s/placeholders/hardcoding, `0` unreviewed AI slop, minimum lines and moving parts).
4. **Public Proof-of-Work Demo:** Short demo video + build/break log posted on [NeTuArk](https://netuark.pages.dev/frontend/auth?invite=SWADES2026) tagged `#SwadesHackathon` and linked inside the GitHub PR or Issue before the cutoff. *(Kaggle participants: link both the GitHub PR/Issue and NeTuArk post in the Kaggle Writeup.)*

## Automatic Disqualification Conditions

A submission is automatically disqualified if it:
- Is opened or updated for judging after `2027-04-05T18:29:59Z`
- Fails GitHub Actions CI or adds third-party pip packages to Swades core
- Violates the 8 Swades Code Rules or contains `//TODO` / placeholder stubs
- Contains plagiarized code or fabricated benchmarks
- Lacks a working demo or reproducible verification steps

---

## 100-Point Judging Rubric

| Criterion | Weight |
| :--- | :--- |
| Technical Correctness, Reproducibility & CI Pass | `35 pts` |
| Architectural Quality & Zero-Dep Discipline (8 Swades Code Rules) | `25 pts` |
| Engineering Impact / Difficulty (Track or `v0.2.0` CUA Bounty Scope) | `25 pts` |
| Clear Verification Proof & `#SwadesHackathon` NeTuArk Demo | `15 pts` |

## Awards

- **Verified Winner / Contributor Certificates**
- **Permanent Founding Contributor Credit** in `README.md` and Release Notes
- **Core Maintainer Invites** for top merged PRs
