## What Changed
-

## Linked Issue
Closes #

## Hackathon Track
- [ ] Break Swades (Bugfix / Hardening)
- [ ] Build Swades (Feature / Connector / UX)
- [ ] Wildcard
- [ ] v0.2.0 Apex CUA
- [ ] N/A

## Optional NeTuArk Demo Link
-

## Pre-PR Checklist
- [ ] I followed all 8 **Swades Code Rules** in [CONTRIBUTION.md](../CONTRIBUTION.md) / [CONTRIBUTING.md](../CONTRIBUTING.md) (no `//TODO`, no untested code, minimum moving parts, non-obvious comments only).
- [ ] Zero external Python dependencies added to Swades core (stdlib only).
- [ ] `python3 -m py_compile main.py swades_daemon.py tui.py handoff_cli.py` passes.
- [ ] Clean-env `python3 -m unittest discover -s tests` passes with 100% pass rate.
- [ ] If `client/index.html` was touched: inline JS passes `node --check` and remains responsive across Desktop, Mobile, and TV.
- [ ] No secrets, tokens, or `.env` values committed.
