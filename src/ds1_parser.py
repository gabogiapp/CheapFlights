"""Safe parser and fallback fetcher for Google Flights ds:1 SSR payloads.

fast-flights 3.1.0 only reads payload[3][0] ("Other flights"), silently dropping
payload[2][0] ("Best flights"), and raises IndexError when a row has no inline
price (e.g. "Price unavailable"). This module parses both lists safely.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

from selectolax.lexbor import LexborHTMLParser

logger = logging.getLogger(__name__)

_DS_DATA_RE = re.compile(r"data:(.*?)(?:,\s*sideChannel|\}\);?\s*$)", re.S)


class RateLimitedError(RuntimeError):
    """Raised when Google returns a CAPTCHA / sorry / HTTP 429 block page."""


def is_rate_limited_html(html: str) -> bool:
    """Detect Google anti-bot / sorry / HTTP 429 block pages when ds:1 is absent."""
    if not html or not html.strip():
        return True
    if "ds:1" in html and "AF_initDataCallback" in html:
        return False
    lower = html.lower()
    return any(
        marker in lower
        for marker in (
            "/sorry/index",
            "unusual traffic",
            "g-recaptcha",
            "our systems have detected",
        )
    )


def _parse_time(value: list[int | None] | None) -> tuple[int, int]:
    """Expand a Google Flights time pair where trailing zeros/leading None are omitted."""
    padded = [*(value or []), None, None]
    return (int(padded[0] or 0), int(padded[1] or 0))


def _extract_ds1_json(script_text: str) -> Optional[str]:
    """Extract the JSON payload string from an AF_initDataCallback ds:1 script."""
    if "data:" not in script_text:
        return None
    m = _DS_DATA_RE.search(script_text)
    if m:
        return m.group(1).strip()
    return script_text.split("data:", 1)[1].rsplit(",", 1)[0].strip()


def _parse_ds1_row(row: Any) -> Optional[dict]:
    """Parse one flight row from ds:1 payload[2][0] or payload[3][0]."""
    if not isinstance(row, list) or len(row) < 2:
        return None

    flight = row[0]
    price_block = row[1]
    if not isinstance(flight, list) or len(flight) < 3:
        return None

    # Price block is [[..., price], token]; [[], token] means price unavailable.
    if (
        not isinstance(price_block, list)
        or not price_block
        or not isinstance(price_block[0], list)
        or len(price_block[0]) < 2
        or price_block[0][1] is None
    ):
        return None

    try:
        price = float(price_block[0][1])
    except (TypeError, ValueError):
        return None
    if price <= 0:
        return None

    airlines = flight[1] if isinstance(flight[1], list) else []
    if len(flight) > 12 and flight[12]:
        return None
    raw_legs = flight[2] if isinstance(flight[2], list) else []

    parsed_legs: list[dict] = []
    for sf in raw_legs:
        if not isinstance(sf, list) or len(sf) < 22:
            continue
        dep_d = sf[20]
        arr_d = sf[21]
        if not (isinstance(dep_d, list) and len(dep_d) >= 3 and isinstance(arr_d, list) and len(arr_d) >= 3):
            continue
        dep_t = _parse_time(sf[8])
        arr_t = _parse_time(sf[10])
        airline_info = sf[22] if len(sf) > 22 and isinstance(sf[22], list) else []
        airline_code = str(airline_info[0] or "") if len(airline_info) > 0 else ""
        flight_number = str(airline_info[1] or "") if len(airline_info) > 1 else ""
        parsed_legs.append({
            "from": str(sf[3] or ""),
            "to": str(sf[6] or ""),
            "departure_date": f"{int(dep_d[0]):04d}-{int(dep_d[1]):02d}-{int(dep_d[2]):02d}",
            "departure_time": f"{dep_t[0]:02d}:{dep_t[1]:02d}",
            "arrival_date": f"{int(arr_d[0]):04d}-{int(arr_d[1]):02d}-{int(arr_d[2]):02d}",
            "arrival_time": f"{arr_t[0]:02d}:{arr_t[1]:02d}",
            "duration": int(sf[11] or 0),
            "plane": str(sf[17] or ""),
            "airline_code": airline_code,
            "flight_number": flight_number,
        })

    if not parsed_legs:
        return None

    return {
        "price": price,
        "airlines": [str(a) for a in airlines if a],
        "legs": parsed_legs,
        "stops": max(0, len(parsed_legs) - 1),
        "total_duration": sum(leg["duration"] for leg in parsed_legs),
    }


def parse_ds1_html(html: str) -> list[dict]:
    """Parse both Best flights (payload[2][0]) and Other flights (payload[3][0]) from HTML."""
    if not html:
        return []

    parser = LexborHTMLParser(html)
    script = parser.css_first(r"script.ds\:1")
    if script is None:
        return []

    raw_json = _extract_ds1_json(script.text())
    if not raw_json or raw_json.endswith("errorHasStatus: true"):
        return []

    payload = json.loads(raw_json)
    if not isinstance(payload, list):
        return []

    parsed: list[dict] = []
    for section_idx in (2, 3):
        if len(payload) <= section_idx:
            continue
        section = payload[section_idx]
        if not isinstance(section, list) or not section or not isinstance(section[0], list):
            continue
        for row in section[0]:
            item = _parse_ds1_row(row)
            if item is not None:
                parsed.append(item)

    return parsed


def query_ds1_flights(
    origin: str,
    destination: str,
    dep_date: str,
    ret_date: Optional[str] = None,
    max_stops: Optional[int] = 1,
    seat: str = "economy",
    currency: str = "USD",
    language: str = "en-US",
) -> list[dict]:
    """Fetch Google Flights SSR page via fast-flights and parse all ds:1 flight rows."""
    from fast_flights import FlightQuery, Passengers, create_query, fetch_flights_html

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
    seat_val = seat_map.get(seat.lower(), "economy")

    query = create_query(
        flights=queries,
        trip=trip_type,
        seat=seat_val,
        passengers=Passengers(adults=1),
        currency=currency,
        language=language,
        hide_separate_and_self_transfer=True,
    )
    html = fetch_flights_html(query)
    if is_rate_limited_html(html):
        raise RateLimitedError("Google returned CAPTCHA / unusual-traffic block page")
    return parse_ds1_html(html)


def build_itinerary_booking_url(
    segments: list[list[dict]],
    *,
    is_one_way: bool = True,
    seat: str = "ECONOMY",
    currency: str = "USD",
) -> Optional[str]:
    """Build a direct Google Flights booking page URL (/booking?tfs=...) for exact legs."""
    try:
        from fli.search._proto import LegSpec, build_tfs_token

        seat_code_map = {
            "ECONOMY": 1,
            "PREMIUM_ECONOMY": 2,
            "PREMIUM-ECONOMY": 2,
            "BUSINESS": 3,
            "FIRST": 4,
        }
        seat_code = seat_code_map.get((seat or "ECONOMY").strip().upper(), 1)

        proto_segments: list[list[LegSpec]] = []
        for seg_legs in segments:
            specs: list[LegSpec] = []
            for leg in seg_legs:
                orig = (leg.get("from") or "").strip().upper()
                dest = (leg.get("to") or "").strip().upper()
                dep_date = (leg.get("departure_date") or "").strip()
                airline_code = (leg.get("airline_code") or "").strip().upper()
                flight_no = (leg.get("flight_number") or "").strip()
                if not (orig and dest and dep_date and airline_code and flight_no):
                    return None
                specs.append(
                    LegSpec(
                        origin=orig,
                        dep_date=dep_date,
                        dest=dest,
                        airline=airline_code,
                        flight_number=flight_no,
                    )
                )
            if not specs:
                return None
            proto_segments.append(specs)

        if not proto_segments:
            return None

        tfs = build_tfs_token(proto_segments, is_one_way=is_one_way, seat=seat_code)
        return f"https://www.google.com/travel/flights/booking?tfs={tfs}&curr={currency.upper()}&hl=en-US&gl=US"
    except Exception:
        return None
