---
name: flight-tracker-ops
description: Diagnostic, testing, and GitHub Actions sync runbook for CheapFlights. Use when debugging tracker runs, checking CI logs, testing dry runs safely, or syncing state with origin/main.
---

# CheapFlights Operations Runbook

1. **Test Suite**: Run `python3 -m pytest` (never `pytest` alone, which can miss the repo `src` import path).
2. **Safe Dry-Run Without Polluting Repo State**:
   - Copy `data/seen_deals.json` and `data/price_history.json` to `/tmp/` and patch `StateManager` paths in a one-liner, or pass `DRY_RUN=1` when intentionally updating local state.
3. **Inspect GitHub Actions Runs (Secrets Safe)**:
   - List runs: `gh run list -L 10`
   - Check secret names (never print values): `gh secret list`
   - View latest job log: `gh run view <run_id> --job=<job_id> --log` (or `gh api /repos/gabogiapp/CheapFlights/actions/jobs/<job_id>/logs`).
4. **Sync With Bot Commits**:
   - GitHub Actions pushes `data/seen_deals.json` and `data/price_history.json` to `origin/main` on schedule. Always run `git fetch origin` and check `git log HEAD..origin/main --oneline` before pushing.
5. **Local Dashboard Restart**:
   - Check running process with `ps aux | grep serve.py`. Only restart `serve.py` if Python backend files changed and the user approves restarting their background server.
