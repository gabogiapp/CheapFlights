# CheapFlights — Project Rules & Architecture Map

## Architecture Map (Read Only What You Need)
- `src/tracker.py`: Main CI/CLI orchestrator (`run_tracker`, priority queue, rate-limit circuit breaker).
- `src/explore.py`: `ExploreScanner` (`GetExploreDestinations` RPC -> `explore:` history + candidates).
- `src/verifier.py`: `FlightVerifier` (Playwright Cheapest-tab primary via shared session, `ds1_parser` + `fli` fallbacks, verified baseline recording).
- `src/state.py`: `StateManager` (`data/seen_deals.json` deduplication + `data/price_history.json` rolling 90d median/MAD/z-score + `classify_deal_anomaly`).
- `src/pinned.py`: `PinnedWatcher` for booked eCredit monitoring (`config.yaml` `pinned_watches`).
- `src/secret_flying.py`: Secret Flying NYC mistake-fare scraper.
- `src/targeted.py` & `src/watches.py`: Custom route/deadline watches (`data/watches.json`).
- `src/ds1_parser.py` & `src/playwright_flights.py`: Google Flights `ds:1` HTML parser (`RateLimitedError`) + Chromium "Cheapest" tab fetcher.
- `src/notifier.py` & `src/telegram_bot.py`: Telegram alert dispatcher & interactive bot listener.
- `serve.py`, `src/web/server.py`, `src/web/index.html`: Local dashboard (`http://localhost:5000`).
- `config.yaml` & `.github/workflows/flight_tracker.yml`: Thresholds, ceilings, and 30-min GitHub Actions cron.

## Non-Negotiable Invariants
1. **Alerts**: Telegram (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`) is the active alert channel. Do not enable email alerts unless explicitly asked.
2. **Baseline Isolation**: Never mix unverified `Explore` quotes into unprefixed verified round-trip keys in `data/price_history.json`; Explore uses `explore:<ORIGIN>-<DEST>` and live verified round-trips use `<ORIGIN>-<DEST>`.
3. **Never Bury 429s**: Never call `mark_deal_seen()` on `rate_limited` or `error` verifications.
4. **Secrets**: Never print `.env` or secret values in logs or output.
5. **Git Sync**: GitHub Actions pushes `data/seen_deals.json` and `data/price_history.json` to `origin/main`; run `git fetch origin` before committing/pushing changes.

## Verification & Token Efficiency
- Run unit tests after edits: `python3 -m pytest`
- For end-to-end checks without mutating repo `data/`, point `StateManager` to `/tmp` paths and pass `dry_run=True`.
- `src/targeted.py` (~830 lines) and `src/web/index.html` (~930 lines) are large: search with `grep -n` first and read narrow line ranges.
