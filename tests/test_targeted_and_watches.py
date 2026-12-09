"""Unit tests for targeted flight watches, scanner, and alert notifications."""

from __future__ import annotations

import tempfile
from pathlib import Path

from src.models import DealType, FlightDeal, TargetedWatch, WatchMode
from src.notifier import Notifier
from src.targeted import TargetedTripScanner
from src.watches import WatchManager


def test_watch_manager_crud():
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
        temp_path = tf.name

    try:
        wm = WatchManager(temp_path)
        assert len(wm.get_all()) == 0

        # Add watch
        w = TargetedWatch(
            id="fco-pvg-test",
            origin="FCO",
            destination="PVG",
            target_price=700.0,
            mode=WatchMode.ARRIVAL_DEADLINE,
            trip_type="ONE_WAY",
            must_arrive_by="2027-01-04",
            notes="Land Jan 4",
        )
        wm.add(w)
        assert len(wm.get_all()) == 1
        assert wm.get_all()[0].id == "fco-pvg-test"

        # Toggle watch
        new_state = wm.toggle("fco-pvg-test")
        assert new_state is False
        assert len(wm.get_active()) == 0

        wm.toggle("fco-pvg-test")
        assert len(wm.get_active()) == 1

        # Update result
        wm.update_result("fco-pvg-test", 563.0)
        assert wm.get_all()[0].lowest_price_found == 563.0

        # Delete watch
        deleted = wm.delete("fco-pvg-test")
        assert deleted is True
        assert len(wm.get_all()) == 0
    finally:
        Path(temp_path).unlink(missing_ok=True)


def test_unified_watch_defaults():
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
        temp_path = tf.name

    try:
        wm = WatchManager(temp_path)
        # Add unified watch with blank fields
        w = TargetedWatch(
            id="wildcard-test",
            origin="EWR, JFK",
            destination="ANY",
            target_price=350.0,
            mode=WatchMode.UNIFIED,
            trip_type="ROUND_TRIP",
            departure_date="2027-03-14",
            departure_date_end="2027-03-21",
            notes="Spring break wildcard",
        )
        wm.add(w)
        watches = wm.get_all()
        assert len(watches) == 1
        assert watches[0].origin == "EWR, JFK"
        assert watches[0].destination == "ANY"
        assert watches[0].departure_date_end == "2027-03-21"
    finally:
        Path(temp_path).unlink(missing_ok=True)


def test_targeted_trip_notification_formatting():
    deal = FlightDeal(
        origin="FCO",
        destination="PVG",
        departure_date="2027-01-03",
        return_date="2027-01-03",
        price=563.0,
        currency="USD",
        deal_type=DealType.TARGETED_TRIP,
        destination_name="Shanghai",
        airline="Finnair",
        stops=1,
        duration_minutes=945,
        deep_link="https://www.google.com/travel/flights?q=Flights%20from%20FCO%20to%20PVG",
        notes="Land Jan 4 • Lands in PVG on 2027-01-04 at 18:55",
        extra_metadata={
            "target_price": 700.0,
            "must_arrive_by": "2027-01-04",
            "arrival_info": "2027-01-04 at 18:55",
        },
    )

    notifier = Notifier(dry_run=True)
    # Ensure headline badge
    assert deal.headline_badge == "🎯 TARGET TRIP ALERT"

    # Test send_sms_email formatting
    notifier.sms_gateway_email = "test@vtext.com"
    sent_sms = notifier.send_sms_email(deal)
    assert sent_sms is True

    # Test send_telegram with mock (dry_run check)
    notifier.telegram_token = "mock_token"
    notifier.telegram_chat_id = "12345"
    # Even if network fails with mock token, format shouldn't throw an unhandled exception before the request
    try:
        notifier.send_telegram(deal)
    except Exception:
        pass


def _build_ds1_html(payload: list) -> str:
    """Build minimal Google Flights HTML carrying an AF_initDataCallback ds:1 script."""
    import json

    return (
        '<html><body><script class="ds:1" nonce="test">'
        f"AF_initDataCallback({{key: 'ds:1', hash: '1', data:{json.dumps(payload)}, sideChannel: {{}}}});"
        "</script></body></html>"
    )


def _make_ds1_row(
    airlines: list[str],
    price: int | None,
    legs: list[tuple[str, str, list[int], list[int], list[int], list[int], int]],
) -> list:
    """Build one ds:1 flight row matching Google Flights' array layout."""
    sf_rows = []
    for orig, dest, dep_d, dep_t, arr_d, arr_t, dur in legs:
        sf_row = [None] * 22
        sf_row[3] = orig
        sf_row[4] = f"{orig} Airport"
        sf_row[5] = f"{dest} Airport"
        sf_row[6] = dest
        sf_row[8] = dep_t
        sf_row[10] = arr_t
        sf_row[11] = dur
        sf_row[17] = "Boeing 787"
        sf_row[20] = dep_d
        sf_row[21] = arr_d
        sf_rows.append(sf_row)

    flight = [None] * 23
    flight[0] = airlines[0] if airlines else "XX"
    flight[1] = airlines
    flight[2] = sf_rows
    flight[22] = [None] * 9
    price_block = [[None, price], "tok"] if price is not None else [[], "tok"]
    return [flight, price_block]


def test_targeted_scanner_includes_best_flights_and_handles_missing_prices(monkeypatch):
    """Regression test: scanner must not ignore payload[2][0] ('Best flights') or crash on priceless rows."""
    # Reproduces FCO -> PVG bug:
    # - payload[2][0] has Hainan $539 landing Jan 4 + China Eastern with unavailable price
    # - payload[3][0] has EgyptAir $621 landing Jan 5 (too late) + Qatar $786 landing Jan 4
    payload = [None] * 8
    payload[2] = [[
        _make_ds1_row(
            ["Hainan"],
            539,
            [
                ("FCO", "SZX", [2027, 1, 3], [10, 20], [2027, 1, 4], [5], 640),
                ("SZX", "PVG", [2027, 1, 4], [7, 40], [2027, 1, 4], [10], 140),
            ],
        ),
        _make_ds1_row(
            ["China Eastern"],
            None,
            [("FCO", "PVG", [2027, 1, 3], [20, 40], [2027, 1, 4], [15, 5], 685)],
        ),
    ]]
    payload[3] = [[
        _make_ds1_row(
            ["EgyptAir"],
            621,
            [
                ("FCO", "CAI", [2027, 1, 3], [17, 30], [2027, 1, 3], [21, 45], 195),
                ("CAI", "PVG", [2027, 1, 4], [22, 25], [2027, 1, 5], [14, 55], 630),
            ],
        ),
        _make_ds1_row(
            ["Qatar Airways"],
            786,
            [
                ("FCO", "DOH", [2027, 1, 3], [15, 10], [2027, 1, 3], [22, 20], 310),
                ("DOH", "PVG", [2027, 1, 4], [1, 40], [2027, 1, 4], [14, 40], 480),
            ],
        ),
    ]]
    payload[7] = [None, [[], []]]
    html = _build_ds1_html(payload)

    import fast_flights
    monkeypatch.setattr(fast_flights, "fetch_flights_html", lambda *a, **kw: html)

    # Force fallback path (or verify primary fli path is tested separately) by simulating fli failure
    import fli.search
    class _FailingSearch:
        def search(self, *a, **kw):
            raise RuntimeError("simulated fli error")
    monkeypatch.setattr(fli.search, "SearchFlights", _FailingSearch)

    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
        temp_path = tf.name

    try:
        wm = WatchManager(temp_path)
        watch = TargetedWatch(
            id="fco-pvg-test",
            origin="FCO",
            destination="PVG",
            target_price=500.0,
            mode=WatchMode.UNIFIED,
            trip_type="ONE_WAY",
            departure_date="2027-01-03",
            must_arrive_by="2027-01-04",
            max_stops=99,
        )
        wm.add(watch)

        scanner = TargetedTripScanner(watch_manager=wm)
        monkeypatch.setattr(scanner, "_query_via_playwright", lambda *a, **kw: [])
        scanner.scan_watch(watch)

        assert watch.lowest_price_found == 539.0
    finally:
        Path(temp_path).unlink(missing_ok=True)


def test_targeted_scanner_arrival_deadline_allows_early_arrival(monkeypatch):
    """ARRIVAL_DEADLINE mode should accept flights landing on or before must_arrive_by."""
    scanner = TargetedTripScanner()
    monkeypatch.setattr(
        scanner,
        "_query_flights",
        lambda **kwargs: [
            {
                "price": 510.0,
                "airlines": ["Hainan"],
                "stops": 1,
                "total_duration": 900,
                "legs": [
                    {
                        "from": "FCO",
                        "to": "PVG",
                        "departure_date": "2027-01-02",
                        "departure_time": "10:00",
                        "arrival_date": "2027-01-03",
                        "arrival_time": "12:00",
                        "duration": 900,
                    }
                ],
            }
        ],
    )

    watch = TargetedWatch(
        id="early-land",
        origin="FCO",
        destination="PVG",
        target_price=550.0,
        mode=WatchMode.ARRIVAL_DEADLINE,
        trip_type="ONE_WAY",
        departure_date="2027-01-02",
        must_arrive_by="2027-01-04",
    )
    deals = scanner.scan_watch(watch)
    assert len(deals) == 1
    assert deals[0].price == 510.0


def test_targeted_scanner_fli_primary_one_way_and_round_trip(monkeypatch):
    """Verify fli primary path handles priceless rows and round-trip (outbound, return) tuples."""
    from datetime import datetime
    from fli.models import Airline, Airport, FlightLeg, FlightResult

    priceless = FlightResult(
        legs=[
            FlightLeg(
                airline=Airline.MU,
                flight_number="788",
                departure_airport=Airport.FCO,
                arrival_airport=Airport.PVG,
                departure_datetime=datetime(2027, 1, 3, 20, 40),
                arrival_datetime=datetime(2027, 1, 4, 15, 5),
                duration=685,
            )
        ],
        price=None,
        duration=685,
        stops=0,
    )
    hainan = FlightResult(
        legs=[
            FlightLeg(
                airline=Airline.HU,
                flight_number="438",
                departure_airport=Airport.FCO,
                arrival_airport=Airport.SZX,
                departure_datetime=datetime(2027, 1, 3, 10, 20),
                arrival_datetime=datetime(2027, 1, 4, 5, 0),
                duration=640,
            ),
            FlightLeg(
                airline=Airline.HU,
                flight_number="7721",
                departure_airport=Airport.SZX,
                arrival_airport=Airport.PVG,
                departure_datetime=datetime(2027, 1, 4, 7, 40),
                arrival_datetime=datetime(2027, 1, 4, 10, 0),
                duration=140,
            ),
        ],
        price=539.0,
        duration=1000,
        stops=1,
        primary_airline_name="Hainan",
    )
    ret_flight = FlightResult(
        legs=[
            FlightLeg(
                airline=Airline.HU,
                flight_number="7722",
                departure_airport=Airport.PVG,
                arrival_airport=Airport.FCO,
                departure_datetime=datetime(2027, 1, 15, 12, 0),
                arrival_datetime=datetime(2027, 1, 15, 20, 0),
                duration=720,
            )
        ],
        price=612.0,
        duration=720,
        stops=0,
        primary_airline_name="Hainan",
    )

    class _FakeSearchFlights:
        def search(self, filters, **kwargs):
            if len(filters.flight_segments) == 2:
                return [(hainan, ret_flight)]
            return [priceless, hainan]

    import fli.search
    monkeypatch.setattr(fli.search, "SearchFlights", _FakeSearchFlights)

    scanner = TargetedTripScanner()
    monkeypatch.setattr(scanner, "_query_via_playwright", lambda *a, **kw: [])
    ow = scanner._query_flights("FCO", "PVG", "2027-01-03", max_stops=99)
    assert len(ow) == 1
    assert ow[0]["price"] == 539.0
    assert ow[0]["stops"] == 1
    assert ow[0]["legs"][-1]["arrival_date"] == "2027-01-04"

    rt = scanner._query_flights("FCO", "PVG", "2027-01-03", ret_date="2027-01-15", max_stops=1)
    assert len(rt) == 1
    assert rt[0]["price"] == 612.0
    assert rt[0]["stops"] == 1


def test_playwright_dom_parser_excludes_self_transfer_and_handles_rollover():
    """Playwright DOM parser extracts Cheapest-tab fares and filters out self-transfers."""
    from src.playwright_flights import parse_dom_flight_cards

    cards = [
        {
            "aria_label": (
                "From 450 US dollars. 1 stop flight with Ryanair. "
                "Leaves Leonardo da Vinci International Airport at 10:00 AM on Sunday, January 3 "
                "and arrives at Shanghai Pudong International Airport at 9:00 AM on Monday, January 4. "
                "Total duration 15 hr 0 min."
            ),
            "text": "Self-transfer\nSeparate tickets booked together\n$450",
        },
        {
            "aria_label": (
                "From 491 US dollars. 1 stop flight with Hainan. "
                "Leaves Leonardo da Vinci International Airport at 10:20\u202fAM on Sunday, January 3 "
                "and arrives at Shanghai Pudong International Airport at 10:00\u202fAM on Monday, January 4. "
                "Total duration 16 hr 40 min. Select flight"
            ),
            "text": "10:20 AM – 10:00 AM+1 | Hainan | 16 hr 40 min | 1 stop | $491",
        },
        {
            "aria_label": (
                "From 515 US dollars. Nonstop flight with China Eastern. "
                "Leaves Leonardo da Vinci International Airport at 8:40 PM on Thursday, December 31 "
                "and arrives at Shanghai Pudong International Airport at 3:05 PM on Friday, January 1. "
                "Total duration 11 hr 25 min."
            ),
            "text": "8:40 PM – 3:05 PM+1 | China Eastern | Nonstop | $515",
        },
    ]

    parsed = parse_dom_flight_cards(cards, origin="FCO", destination="PVG", dep_date="2026-12-31")
    assert len(parsed) == 2
    assert parsed[0]["price"] == 491.0
    assert parsed[0]["airlines"] == ["Hainan"]
    assert parsed[0]["stops"] == 1
    assert parsed[0]["total_duration"] == 1000
    assert parsed[1]["price"] == 515.0
    assert parsed[1]["stops"] == 0
    assert parsed[1]["legs"][0]["departure_date"] == "2026-12-31"
    assert parsed[1]["legs"][0]["arrival_date"] == "2027-01-01"


def test_query_flights_merges_fli_and_playwright_keeping_cheapest(monkeypatch):
    """_query_flights always runs fli/ds:1 AND Playwright and merges keeping lowest non-self-transfer."""
    scanner = TargetedTripScanner()
    fli_called = {"count": 0}

    def _fake_fli(*a, **kw):
        fli_called["count"] += 1
        return [
            {
                "price": 539.0,
                "airlines": ["Hainan"],
                "stops": 1,
                "total_duration": 1000,
                "legs": [
                    {
                        "from": "FCO",
                        "to": "SZX",
                        "departure_date": "2027-01-03",
                        "departure_time": "10:20",
                        "arrival_date": "2027-01-04",
                        "arrival_time": "05:00",
                        "duration": 640,
                    },
                    {
                        "from": "SZX",
                        "to": "PVG",
                        "departure_date": "2027-01-04",
                        "departure_time": "07:40",
                        "arrival_date": "2027-01-04",
                        "arrival_time": "10:00",
                        "duration": 140,
                    },
                ],
            }
        ]

    def _fake_pw(*a, **kw):
        return [
            {
                "price": 491.0,
                "airlines": ["Hainan"],
                "stops": 1,
                "total_duration": 1000,
                "legs": [
                    {
                        "from": "FCO",
                        "to": "PVG",
                        "departure_date": "2027-01-03",
                        "departure_time": "10:20",
                        "arrival_date": "2027-01-04",
                        "arrival_time": "10:00",
                        "duration": 1000,
                    }
                ],
                "source": "playwright_cheapest_dom",
            }
        ]

    monkeypatch.setattr(scanner, "_query_via_fli", _fake_fli)
    monkeypatch.setattr(scanner, "_query_via_playwright", _fake_pw)

    merged = scanner._query_flights("FCO", "PVG", "2027-01-03", max_stops=99)
    assert fli_called["count"] == 1
    assert len(merged) == 1
    assert merged[0]["price"] == 491.0


def test_scanner_stores_direct_booking_link_even_above_target(monkeypatch):
    """Watch stores direct Google Flights booking link & summary even when above target price."""
    from src.ds1_parser import build_itinerary_booking_url

    direct_url = build_itinerary_booking_url(
        [[
            {"from": "FCO", "to": "SZX", "departure_date": "2027-01-03", "airline_code": "HU", "flight_number": "438"},
            {"from": "SZX", "to": "PVG", "departure_date": "2027-01-04", "airline_code": "HU", "flight_number": "7721"},
        ]],
        is_one_way=True,
        seat="ECONOMY",
        currency="USD",
    )
    assert direct_url is not None
    assert direct_url.startswith("https://www.google.com/travel/flights/booking?tfs=")

    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
        temp_path = tf.name

    try:
        wm = WatchManager(temp_path)
        watch = TargetedWatch(
            id="fco-pvg-link-test",
            origin="FCO",
            destination="PVG",
            target_price=500.0,
            mode=WatchMode.UNIFIED,
            trip_type="ONE_WAY",
            departure_date="2027-01-03",
            must_arrive_by="2027-01-04",
            max_stops=99,
        )
        wm.add(watch)

        scanner = TargetedTripScanner(watch_manager=wm)
        monkeypatch.setattr(
            scanner,
            "_query_flights",
            lambda **kwargs: [
                {
                    "price": 602.0,
                    "airlines": ["Hainan"],
                    "stops": 1,
                    "total_duration": 1000,
                    "legs": [
                        {
                            "from": "FCO",
                            "to": "SZX",
                            "departure_date": "2027-01-03",
                            "departure_time": "10:20",
                            "arrival_date": "2027-01-04",
                            "arrival_time": "05:00",
                            "duration": 640,
                            "airline_code": "HU",
                            "flight_number": "438",
                        },
                        {
                            "from": "SZX",
                            "to": "PVG",
                            "departure_date": "2027-01-04",
                            "departure_time": "07:40",
                            "arrival_date": "2027-01-04",
                            "arrival_time": "10:00",
                            "duration": 140,
                            "airline_code": "HU",
                            "flight_number": "7721",
                        },
                    ],
                }
            ],
        )

        deals = scanner.scan_watch(watch)
        assert deals == []
        assert watch.lowest_price_found == 602.0
        assert watch.lowest_price_link == direct_url
        assert "Hainan" in (watch.lowest_price_summary or "")

        # Verify persistence reload preserves lowest_price_link and lowest_price_summary
        reloaded = WatchManager(temp_path).get_all()[0]
        assert reloaded.lowest_price_link == direct_url
        assert reloaded.lowest_price_summary == watch.lowest_price_summary
    finally:
        Path(temp_path).unlink(missing_ok=True)
