---
trigger: glob
globs: "src/tracker.py, src/explore.py, src/verifier.py, src/state.py, src/pinned.py, src/ds1_parser.py, src/notifier.py, config.yaml, .github/workflows/*"
description: "Pipeline invariants for baseline tracking, anomaly detection, Google 429 handling, and Telegram alerts."
---

# Flight Tracker Pipeline Rules

1. **Dual-Stream Price History (`src/state.py`)**:
   - `ExploreScanner` must call `evaluate_statistical_anomaly(..., source="explore")` *before* `record_price(..., source="explore")` so new drops don't dilute themselves.
   - `FlightVerifier` and `PinnedWatcher` must call `record_price(..., source="verified")` unconditionally whenever a live round-trip fare is retrieved—even if the fare exceeds regional ceilings and gets rejected.
   - Use `classify_deal_anomaly()` as the single source of truth for ceiling, % drop, statistical z-score (`>= 2.0σ` with `>= 25%` drop), and mistake-fare classification (`>= 50%` drop, `>= 40%` + `>= 2.5σ`, or `<= 65%` of regional ceiling).

2. **Google Flights Verification & Rate-Limit Discipline**:
   - Keep `PlaywrightFlightSession` (shared Chromium context with desktop User-Agent, capturing Google Flights' JS-gated "Cheapest" tab + SSR rows) primary in `FlightVerifier` and `PinnedWatcher`, with `query_ds1_flights` -> `fli.search.SearchFlights` as fallbacks (avoids missing Cheapest-tab OTA fares while keeping 1 visit per route).
   - Both `playwright_flights` (`raise_on_rate_limit=True`) and `ds1_parser.query_ds1_flights` must raise `RateLimitedError` on `/sorry/index` or CAPTCHA pages so `run_tracker` trips its circuit breaker immediately instead of firing further Google HTML requests.
   - Keep `max_verifications_per_run` modest (default `8`) and sort `MISTAKE_FARE` / steep `drop_pct` candidates first.

3. **Telegram Alerts**:
   - Escape all dynamic fields with `html.escape()` in `Notifier.send_telegram()`.
   - Preserve `SecretFlyingScanner` pass-through behavior for flexible-date mistake fares even if Google verification hits a rate limit.
