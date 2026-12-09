---
trigger: glob
globs: "src/web/*, serve.py, src/targeted.py, src/watches.py"
description: "Contracts for the local Flight Watcher web dashboard, watch API, and targeted scanner."
---

# Web Dashboard & Watch Rules

1. **Booking Links in Dashboard**:
   - Whenever a watch check finishes (`POST /api/watches/<id>/check` or `POST /api/scan`), preserve `lowest_price`, `lowest_link`, and `lowest_summary` in the response and render clickable Google Flights links in both the table (`Best Found`) and `#liveResult`.
2. **Server Reloads**:
   - `src/web/index.html` is read from disk on every `GET /`, while Python changes in `src/web/server.py`, `src/targeted.py`, or `src/watches.py` require restarting `serve.py`.
3. **Tests**:
   - Keep `tests/test_targeted_and_watches.py` passing (`python3 -m pytest`) whenever modifying watch CRUD, targeted scan merging, or deep links.
