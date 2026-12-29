# Contributing to Swades

Thanks for contributing! Swades is intentionally minimal, fast, and **pure Python 3.10+ standard library only**.

## Local Setup (Zero Virtualenv Required)

```bash
git clone https://github.com/Xerv-Org/Swades.git
cd Swades
python3 main.py --plugins
```

## Core Rules

1. **Zero external Python dependencies** in Swades core (`main.py`, `swades_daemon.py`, `tui.py`, `handoff_cli.py`, `engine/*`). Optional sidecars or external MCP servers must stay strictly decoupled.
2. **Keep diffs minimal and focused.** Add unit tests for every bug fix or new capability.
3. **Respect the single-file Web UI.** If you edit `client/index.html`, keep Desktop, Mobile, and Android TV layouts intact and validate inline JS with `node --check`.
4. **Never commit secrets** (`.env`, API keys, tokens, or local sandbox state).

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
