# Contributing to Swades

> **Mandatory:** Read and follow all 8 **Swades Code Rules** below (also in [CONTRIBUTION.md](CONTRIBUTION.md)). Violations are rejected without negotiation.

## Swades Code Rules (Strict & Absolute)

1. **Untested code is rejected.** No discussion. No exceptions. If it wasn't run and verified, it does not enter the codebase.
2. **You are fully responsible for every line you submit.** AI-generated code is treated as your own work. "The model wrote it" is not an argument. If you cannot explain every line, do not submit it.
3. **Zero tolerance for placeholders and hardcoding.** Any presence of `//TODO`, placeholders, unfinished logic, or hard-coded values that belong in config results in immediate rejection. No warnings.
4. **High scrutiny on AI-generated code.** Low-signal boilerplate or slop is rejected regardless of source.
5. **Solve the problem with the absolute minimum number of lines and moving parts.** Extra complexity is a defect.
6. **Comments are restricted.** Only non-obvious intent is allowed. Explanatory comments that restate the code will be deleted. Prefer self-documenting code.
7. **Clarity is non-negotiable.** Clever, dense, or prematurely "optimized" code that reduces readability is rejected.
8. **These rules are absolute.** Fix the code or do not submit.

---

## Local Setup (Zero Virtualenv Required)

```bash
git clone https://github.com/Xerv-Org/Swades.git
cd Swades
python3 main.py --plugins
```

## Architecture & Dependency Rules

1. **Zero external Python dependencies** in Swades core (`main.py`, `swades_daemon.py`, `tui.py`, `handoff_cli.py`, `engine/*`). Optional sidecars or external MCP servers must stay strictly decoupled.
2. **Respect the single-file Web UI.** If you edit `client/index.html`, keep Desktop, Mobile, and Android TV layouts intact and validate inline JS with `node --check`.
3. **Never commit secrets** (`.env`, API keys, tokens, or local sandbox state).

## Pre-PR Verification Commands

```bash
# Python syntax check
python3 -m py_compile main.py swades_daemon.py tui.py handoff_cli.py engine/*.py

# Inline JS check (required if client/index.html changed)
python3 -c "import re, pathlib; txt=pathlib.Path('client/index.html').read_text(encoding='utf-8'); s=re.findall(r'<script[^>]*>([\s\S]*?)</script>', txt); open('/tmp/client_check.js','w').write('\n;\n'.join(x for x in s if x.strip()))" && node --check /tmp/client_check.js

# Clean-environment offline test suite
env -i PATH="$PATH" HOME="$(mktemp -d)" TERM="xterm-256color" python3 -m unittest discover -s tests -v
```

## Commit Style & Issue Etiquette

- Use short conventional commits: `feat(...)`, `fix(...)`, `docs(...)`, `ux(...)`, `test(...)`.
- Comment on an issue before opening a large PR so two contributors don't duplicate work.
- For hackathon submissions, link your PR/issue and optional NeTuArk `#SwadesHackathon` demo post in the PR template.
