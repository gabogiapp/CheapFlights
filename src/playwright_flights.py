"""Playwright browser fetcher for Google Flights' JS-gated 'Cheapest' tab.

Plain HTTP requests (fli / ds:1) only receive Google's SSR Best + Other rows.
Clicking the 'Cheapest' tab in a real browser executes Google's page JS to
populate x-goog-batchexecute-bgr and fetch third-party OTA fares while still
excluding risky self-transfer / separate-ticket itineraries.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

_SELF_TRANSFER_RE = re.compile(
    r"\b(?:self[-\s]?transfer|separate\s+tickets?)\b",
    re.IGNORECASE,
)
_PRICE_ARIA_RE = re.compile(r"(?:From\s+)?([\d,]+)\s+US\s+dollars", re.IGNORECASE)
_PRICE_SYMBOL_RE = re.compile(r"\$([\d,]+)")
_AIRLINE_ARIA_RE = re.compile(r"\bflight\s+with\s+([^.]+)\.", re.IGNORECASE)
_STOPS_ARIA_RE = re.compile(r"\b(nonstop|(\d+)\s+stops?)\b", re.IGNORECASE)
_DURATION_RE = re.compile(r"(?:(\d+)\s*hr)?\s*(?:(\d+)\s*min)?", re.IGNORECASE)
_ROUTE_ARIA_RE = re.compile(
    r"Leaves\s+.+?\s+at\s+(\d{1,2}:\d{2}\s*[AP]M)\s+on\s+[A-Za-z]+,\s+([A-Za-z]+\s+\d{1,2})\s+"
    r"and\s+arrives\s+at\s+.+?\s+at\s+(\d{1,2}:\d{2}\s*[AP]M)\s+on\s+[A-Za-z]+,\s+([A-Za-z]+\s+\d{1,2})",
    re.IGNORECASE,
)


def _resolve_month_day(month_day: str, reference_date: str) -> str:
    """Resolve 'January 4' against reference YYYY-MM-DD, handling year rollover."""
    ref = datetime.strptime(reference_date, "%Y-%m-%d")
    clean = " ".join(month_day.split())
    parsed = datetime.strptime(f"{clean} {ref.year}", "%B %d %Y")
    # Handle Dec departure arriving in Jan of the next year.
    if (ref - parsed).days > 180:
        parsed = parsed.replace(year=ref.year + 1)
    elif (parsed - ref).days > 180:
        parsed = parsed.replace(year=ref.year - 1)
    return parsed.strftime("%Y-%m-%d")


def _to_24h(time_str: str) -> str:
    """Convert '10:20 AM' (with possible narrow spaces) to 'HH:MM'."""
    cleaned = " ".join(time_str.replace("\u202f", " ").split()).upper()
    return datetime.strptime(cleaned, "%I:%M %p").strftime("%H:%M")


def _legs_to_dicts(legs: Any) -> tuple[list[dict], list[str]]:
    """Convert fli FlightLeg sequence into normalized leg dicts and airline names."""
    parsed_legs: list[dict] = []
    airline_names: list[str] = []
    for leg in legs or []:
        airline_label = getattr(leg.airline, "value", None) or getattr(leg.airline, "name", "")
        airline_code = getattr(leg.airline, "name", "") or ""
        if airline_label and airline_label not in airline_names:
            airline_names.append(str(airline_label))
        parsed_legs.append({
            "from": getattr(leg.departure_airport, "name", str(leg.departure_airport)).removeprefix("_"),
            "to": getattr(leg.arrival_airport, "name", str(leg.arrival_airport)).removeprefix("_"),
            "departure_date": leg.departure_datetime.strftime("%Y-%m-%d"),
            "departure_time": leg.departure_datetime.strftime("%H:%M"),
            "arrival_date": leg.arrival_datetime.strftime("%Y-%m-%d"),
            "arrival_time": leg.arrival_datetime.strftime("%H:%M"),
            "duration": int(leg.duration or 0),
            "plane": leg.aircraft or "",
            "airline_code": str(airline_code).removeprefix("_"),
            "flight_number": str(getattr(leg, "flight_number", "") or ""),
        })
    return parsed_legs, airline_names


def flight_result_to_dict(result: Any, source: str = "fli") -> Optional[dict]:
    """Convert a fli FlightResult (or (outbound, return) tuple) into normalized scanner dict."""
    ret_leg = None
    if isinstance(result, tuple):
        outbound = result[0]
        ret_leg = result[1] if len(result) > 1 else None
        if getattr(outbound, "self_transfer", False) or (ret_leg and getattr(ret_leg, "self_transfer", False)):
            return None
        price = ret_leg.price if (ret_leg and ret_leg.price is not None) else outbound.price
    else:
        outbound = result
        if getattr(outbound, "self_transfer", False):
            return None
        price = outbound.price

    if price is None or float(price) <= 0:
        return None

    parsed_legs, airline_names = _legs_to_dicts(getattr(outbound, "legs", []))
    if not parsed_legs:
        return None

    return_legs: list[dict] = []
    if ret_leg is not None:
        return_legs, _ = _legs_to_dicts(getattr(ret_leg, "legs", []))

    primary = getattr(outbound, "primary_airline_name", None)
    airlines = [primary] if primary else airline_names
    return {
        "price": float(price),
        "airlines": airlines,
        "legs": parsed_legs,
        "return_legs": return_legs,
        "stops": int(outbound.stops),
        "total_duration": int(outbound.duration),
        "source": source,
    }


def parse_get_shopping_results_body(body: str) -> list[dict]:
    """Decode an intercepted Google Flights GetShoppingResults XHR body."""
    if not body:
        return []

    try:
        from fli.search._decoders import parse_flight_row
        from fli.search._wire import iter_wrb_chunks
    except Exception:
        return []

    flights: list[dict] = []
    try:
        for inner in iter_wrb_chunks(body):
            if not isinstance(inner, list):
                continue
            for idx in (2, 3):
                if len(inner) <= idx or not isinstance(inner[idx], list) or not inner[idx]:
                    continue
                rows = inner[idx][0]
                if not isinstance(rows, list):
                    continue
                for row in rows:
                    try:
                        parsed = parse_flight_row(row)
                    except Exception:
                        continue
                    item = flight_result_to_dict(parsed, source="playwright_cheapest_rpc")
                    if item is not None:
                        flights.append(item)
    except Exception as e:
        logger.debug(f"Could not decode intercepted GetShoppingResults payload: {e}")

    return flights


def parse_dom_flight_cards(
    cards: list[dict[str, str]],
    origin: str,
    destination: str,
    dep_date: str,
) -> list[dict]:
    """Parse rendered Google Flights <li> cards from the 'Cheapest' tab DOM."""
    results: list[dict] = []

    for card in cards:
        aria = (card.get("aria_label") or "").replace("\u202f", " ").replace("\xa0", " ")
        text = (card.get("text") or "").replace("\u202f", " ").replace("\xa0", " ")
        combined = f"{aria} {text}"

        if not combined.strip() or _SELF_TRANSFER_RE.search(combined):
            continue

        price_match = _PRICE_ARIA_RE.search(aria) or _PRICE_SYMBOL_RE.search(text)
        if not price_match:
            continue
        try:
            price = float(price_match.group(1).replace(",", ""))
        except ValueError:
            continue
        if price <= 0:
            continue

        route_match = _ROUTE_ARIA_RE.search(aria)
        if not route_match:
            continue

        dep_time_str, dep_md, arr_time_str, arr_md = route_match.groups()
        try:
            dep_iso_date = _resolve_month_day(dep_md, dep_date)
            arr_iso_date = _resolve_month_day(arr_md, dep_iso_date)
            dep_iso_time = _to_24h(dep_time_str)
            arr_iso_time = _to_24h(arr_time_str)
        except ValueError:
            continue

        airline_match = _AIRLINE_ARIA_RE.search(aria)
        airlines = [airline_match.group(1).strip()] if airline_match else ["Various"]

        stops = 0
        stops_match = _STOPS_ARIA_RE.search(aria)
        if stops_match:
            if stops_match.group(2):
                stops = int(stops_match.group(2))
            elif stops_match.group(1).lower() == "nonstop":
                stops = 0

        total_duration = 0
        dur_search = re.search(r"Total\s+duration\s+([^.]+)", aria, re.IGNORECASE)
        if dur_search:
            dm = _DURATION_RE.search(dur_search.group(1))
            if dm:
                total_duration = int(dm.group(1) or 0) * 60 + int(dm.group(2) or 0)

        results.append({
            "price": price,
            "airlines": airlines,
            "legs": [
                {
                    "from": origin.upper(),
                    "to": destination.upper(),
                    "departure_date": dep_iso_date,
                    "departure_time": dep_iso_time,
                    "arrival_date": arr_iso_date,
                    "arrival_time": arr_iso_time,
                    "duration": total_duration,
                    "plane": "",
                }
            ],
            "stops": stops,
            "total_duration": total_duration,
            "source": "playwright_cheapest_dom",
        })

    return results


def _build_playwright_url(
    origin: str,
    destination: str,
    dep_date: str,
    ret_date: Optional[str],
    max_stops: int,
    seat: str,
    currency: str,
    language: str,
) -> str:
    """Construct Google Flights search URL with self-transfers hidden."""
    from fast_flights import FlightQuery, Passengers, create_query

    stops_filter = None if (max_stops is None or max_stops >= 99 or max_stops < 0) else max_stops
    queries = [
        FlightQuery(
            date=dep_date,
            from_airport=origin,
            to_airport=destination,
            max_stops=stops_filter,
        )
    ]
    trip_type = "one-way"
    if ret_date:
        trip_type = "round-trip"
        queries.append(
            FlightQuery(
                date=ret_date,
                from_airport=destination,
                to_airport=origin,
                max_stops=stops_filter,
            )
        )

    seat_map = {
        "economy": "economy",
        "premium_economy": "premium-economy",
        "premium-economy": "premium-economy",
        "business": "business",
        "first": "first",
    }
    query = create_query(
        flights=queries,
        trip=trip_type,
        seat=seat_map.get((seat or "economy").lower(), "economy"),
        passengers=Passengers(adults=1),
        currency=currency,
        language=language,
        hide_separate_and_self_transfer=True,
    )
    return f"{query.url()}&gl=US"


_EXTRACT_CARDS_JS = """() => {
    const out = [];
    for (const li of document.querySelectorAll('li')) {
        const text = li.innerText || '';
        if (!text.includes('$')) continue;
        const labels = Array.from(li.querySelectorAll('[aria-label]'))
            .map(el => el.getAttribute('aria-label') || '')
            .filter(Boolean);
        const ariaLabel = labels.find(l => l.includes('Leaves ') && l.includes('US dollars'))
            || labels.find(l => l.includes('Leaves '))
            || li.getAttribute('aria-label')
            || labels.join(' ');
        out.push({ aria_label: ariaLabel || '', text });
    }
    return out;
}"""


def fetch_cheapest_tab_flights(
    origin: str,
    destination: str,
    dep_date: str,
    ret_date: Optional[str] = None,
    max_stops: int = 1,
    seat: str = "economy",
    currency: str = "USD",
    language: str = "en-US",
    timeout_ms: int = 30000,
) -> list[dict]:
    """Launch headless Chromium, open Google Flights, click 'Cheapest', and parse fares."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.debug("Playwright package is not installed; skipping Cheapest-tab browser check.")
        return []

    url = _build_playwright_url(
        origin=origin,
        destination=destination,
        dep_date=dep_date,
        ret_date=ret_date,
        max_stops=max_stops,
        seat=seat,
        currency=currency,
        language=language,
    )

    captured_rpc_bodies: list[str] = []

    try:
        launch_env: Optional[dict[str, str]] = None
        local_deps = Path.home() / ".local" / "lib" / "chromium-deps" / "usr" / "lib" / "x86_64-linux-gnu"
        if local_deps.is_dir():
            launch_env = os.environ.copy()
            existing_ld = launch_env.get("LD_LIBRARY_PATH", "")
            launch_env["LD_LIBRARY_PATH"] = (
                f"{local_deps}:{existing_ld}" if existing_ld else str(local_deps)
            )

        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                ],
                env=launch_env,
            )
            try:
                context = browser.new_context(
                    locale="en-US",
                    viewport={"width": 1280, "height": 900},
                )
                page = context.new_page()
                page.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
                )

                def _on_response(resp) -> None:
                    try:
                        if "GetShoppingResults" in resp.url and resp.status == 200:
                            captured_rpc_bodies.append(resp.text())
                    except Exception:
                        pass

                page.on("response", _on_response)
                page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)

                # Dismiss Google consent wall if shown (common on EU/cloud IPs).
                for label in ("Reject all", "Accept all"):
                    btn = page.get_by_role("button", name=label)
                    if btn.count() > 0:
                        try:
                            btn.first.click(timeout=2000)
                            page.wait_for_timeout(800)
                            break
                        except Exception:
                            pass

                # Wait for flight tabs / initial results to render.
                try:
                    page.wait_for_selector('[role="tab"]', timeout=12000)
                    page.wait_for_timeout(1500)
                except Exception:
                    pass

                # Capture initial rendered cards before clicking Cheapest, because
                # headless tab-switch RPCs can be rejected by BotGuard on some IPs.
                raw_cards = list(page.evaluate(_EXTRACT_CARDS_JS) or [])

                cheapest_tab = page.locator('[role="tab"]').filter(has_text="Cheapest")
                if cheapest_tab.count() > 0:
                    try:
                        cheapest_tab.first.click(timeout=5000)
                        try:
                            page.wait_for_load_state("networkidle", timeout=6000)
                        except Exception:
                            page.wait_for_timeout(2500)
                        post_click_cards = page.evaluate(_EXTRACT_CARDS_JS) or []
                        if post_click_cards:
                            raw_cards.extend(post_click_cards)
                    except Exception as e:
                        logger.debug(f"Could not click Cheapest tab: {e}")
            finally:
                browser.close()

        results: list[dict] = []
        for body in captured_rpc_bodies:
            results.extend(parse_get_shopping_results_body(body))

        dom_results = parse_dom_flight_cards(
            raw_cards or [],
            origin=origin,
            destination=destination,
            dep_date=dep_date,
        )
        results.extend(dom_results)
        return results

    except Exception as e:
        logger.warning(f"Playwright Cheapest-tab lookup unavailable for {origin}->{destination} on {dep_date}: {e}")
        return []
