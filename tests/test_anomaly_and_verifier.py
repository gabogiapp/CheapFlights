"""Regression tests for statistical anomaly detection, baseline isolation, and 429 circuit breaking."""

from __future__ import annotations

import time
from types import SimpleNamespace

import fast_flights
import pytest

from src.config import TrackerConfig
from src.ds1_parser import RateLimitedError, query_ds1_flights
from src.explore import ExploreScanner
from src.models import DealType, FlightDeal
from src.notifier import Notifier
from src.state import StateManager, classify_deal_anomaly
from src.tracker import run_tracker
from src.verifier import FlightVerifier


def _make_state(tmp_path) -> StateManager:
    return StateManager(
        seen_deals_path=tmp_path / "seen.json",
        price_history_path=tmp_path / "hist.json",
    )


def _seed_observations(
    state: StateManager,
    origin: str,
    dest: str,
    prices: list[float],
    *,
    dep_month: str = "2027-05",
    source: str = "verified",
) -> None:
    key = state._route_key(origin, dest, source=source)
    now = int(time.time())
    state.price_history[key] = [
        {
            "date": f"2026-11-{10 + i:02d}",
            "dep_month": dep_month,
            "price": float(p),
            "timestamp": now - (len(prices) - i) * 86400,
        }
        for i, p in enumerate(prices)
    ]


def test_state_isolates_explore_and_verified_histories(tmp_path):
    state = _make_state(tmp_path)
    _seed_observations(state, "EWR", "LHR", [310.0, 314.0, 320.0], source="explore")
    _seed_observations(state, "EWR", "LHR", [760.0, 790.0, 810.0], source="verified")

    assert "explore:EWR-LHR" in state.price_history
    assert "EWR-LHR" in state.price_history

    exp_stats = state.evaluate_statistical_anomaly("EWR", "LHR", 315.0, source="explore")
    ver_stats = state.evaluate_statistical_anomaly("EWR", "LHR", 500.0, source="verified")

    assert exp_stats["baseline"] == 314.0
    assert exp_stats["drop_pct"] == 0.0
    assert ver_stats["baseline"] == 790.0
    assert ver_stats["drop_pct"] == 36.7
    assert ver_stats["z_score"] >= 2.0


def test_statistical_anomaly_z_score_and_mistake_fare_classification(tmp_path):
    state = _make_state(tmp_path)
    _seed_observations(state, "EWR", "NRT", [1400.0, 1420.0, 1390.0, 1410.0], source="verified")

    # 29% sharp drop on steady route triggers statistical z-score drop even under 35% pct threshold
    stats_mid = state.evaluate_statistical_anomaly("EWR", "NRT", 990.0, source="verified")
    _, meets_drop_mid, is_mistake_mid = classify_deal_anomaly(
        current_price=990.0,
        ceiling=680.0,
        drop_pct=stats_mid["drop_pct"],
        z_score=stats_mid["z_score"],
    )
    assert stats_mid["drop_pct"] >= 25.0
    assert stats_mid["z_score"] >= 2.0
    assert meets_drop_mid is True
    assert is_mistake_mid is False

    # 46% drop + high z-score classifies as MISTAKE_FARE
    stats_crash = state.evaluate_statistical_anomaly("EWR", "NRT", 750.0, source="verified")
    _, meets_drop_crash, is_mistake_crash = classify_deal_anomaly(
        current_price=750.0,
        ceiling=680.0,
        drop_pct=stats_crash["drop_pct"],
        z_score=stats_crash["z_score"],
    )
    assert meets_drop_crash is True
    assert is_mistake_crash is True
    assert stats_crash["is_new_low"] is True


def test_verifier_records_rejected_live_price_into_verified_history(tmp_path, monkeypatch):
    cfg = TrackerConfig()
    state = _make_state(tmp_path)
    verifier = FlightVerifier(cfg, state_mgr=state)

    monkeypatch.setattr("src.verifier.fetch_cheapest_tab_flights", lambda **kw: [])
    monkeypatch.setattr(
        "src.verifier.query_ds1_flights",
        lambda **kw: [{"price": 790.0, "airlines": ["United"], "stops": 0, "total_duration": 420}],
    )

    deal = FlightDeal(
        origin="EWR",
        destination="LHR",
        departure_date="2027-02-10",
        return_date="2027-02-17",
        price=314.0,
        country="United Kingdom",
        region="Europe",
    )
    res = verifier.verify_deal(deal)

    assert res is None
    assert verifier.last_status == "rejected"
    assert "EWR-LHR" in state.price_history
    assert state.price_history["EWR-LHR"][0]["price"] == 790.0


def test_verifier_catches_statistical_drop_above_regional_ceiling(tmp_path, monkeypatch):
    cfg = TrackerConfig()
    state = _make_state(tmp_path)
    _seed_observations(state, "EWR", "NRT", [1400.0, 1450.0, 1380.0, 1420.0], dep_month="2027-05", source="verified")
    verifier = FlightVerifier(cfg, state_mgr=state)

    monkeypatch.setattr("src.verifier.fetch_cheapest_tab_flights", lambda **kw: [])
    monkeypatch.setattr(
        "src.verifier.query_ds1_flights",
        lambda **kw: [{"price": 790.0, "airlines": ["ANA"], "stops": 0, "total_duration": 840}],
    )

    deal = FlightDeal(
        origin="EWR",
        destination="NRT",
        departure_date="2027-05-04",
        return_date="2027-05-18",
        price=790.0,
        country="Japan",
        region="Asia / Japan",
    )
    res = verifier.verify_deal(deal)

    assert res is not None
    assert verifier.last_status == "verified"
    assert res.deal_type == DealType.MISTAKE_FARE
    assert res.baseline_price == 1410.0
    assert res.drop_pct >= 40.0
    assert res.extra_metadata["z_score"] >= 2.5
    assert state.price_history["EWR-NRT"][-1]["price"] == 790.0


def test_verifier_cold_start_explore_bridge_blocks_phantom_and_allows_match(tmp_path, monkeypatch):
    cfg = TrackerConfig()
    state = _make_state(tmp_path)
    verifier = FlightVerifier(cfg, state_mgr=state)

    monkeypatch.setattr("src.verifier.fetch_cheapest_tab_flights", lambda **kw: [])
    # Phantom mismatch: Explore claimed $720 (-48%), live round-trip is $1450 -> reject & record $1450
    monkeypatch.setattr(
        "src.verifier.query_ds1_flights",
        lambda **kw: [{"price": 1450.0, "airlines": ["Qantas"], "stops": 1, "total_duration": 1300}],
    )
    phantom = FlightDeal(
        origin="EWR",
        destination="SYD",
        departure_date="2027-05-04",
        return_date="2027-05-18",
        price=720.0,
        country="Australia",
        region="International",
        extra_metadata={"explore_baseline": 1400.0, "explore_drop_pct": 48.6, "explore_z_score": 4.2, "explore_is_new_low": True},
    )
    assert verifier.verify_deal(phantom) is None
    assert verifier.last_status == "rejected"
    assert state.price_history["EWR-SYD"][0]["price"] == 1450.0

    # Real match: Explore claimed $720 (-48%), live round-trip is $740 (<= 1.25 * 720) -> verify!
    monkeypatch.setattr(
        "src.verifier.query_ds1_flights",
        lambda **kw: [{"price": 740.0, "airlines": ["Air New Zealand"], "stops": 1, "total_duration": 1280}],
    )
    real = FlightDeal(
        origin="EWR",
        destination="AKL",
        departure_date="2027-05-04",
        return_date="2027-05-18",
        price=720.0,
        country="New Zealand",
        region="International",
        extra_metadata={"explore_baseline": 1400.0, "explore_drop_pct": 48.6, "explore_z_score": 4.2, "explore_is_new_low": True},
    )
    verified = verifier.verify_deal(real)
    assert verified is not None
    assert verified.deal_type == DealType.MISTAKE_FARE
    assert verified.price == 740.0


def test_ds1_rate_limited_html_raises():
    with pytest.raises(RateLimitedError):
        try:
            orig = fast_flights.fetch_flights_html
            fast_flights.fetch_flights_html = lambda *a, **kw: "<html><title>Sorry</title>Our systems have detected unusual traffic /sorry/index</html>"
            query_ds1_flights("EWR", "LHR", "2027-02-10", "2027-02-17")
        finally:
            fast_flights.fetch_flights_html = orig


def test_tracker_circuit_breaker_skips_marking_429_candidates_and_keeps_secret_flying(tmp_path, monkeypatch):
    cfg = TrackerConfig(origins=["EWR"], max_verifications_per_run=8)
    monkeypatch.setattr("src.tracker.load_config", lambda *a, **kw: cfg)

    seen_path = tmp_path / "seen.json"
    hist_path = tmp_path / "hist.json"
    orig_sm = StateManager

    def _patched_sm(*a, **kw):
        return orig_sm(seen_deals_path=seen_path, price_history_path=hist_path, **kw)

    monkeypatch.setattr("src.tracker.StateManager", _patched_sm)

    explore_cands = [
        FlightDeal(
            origin="EWR",
            destination=dest,
            departure_date="2027-04-01",
            return_date="2027-04-08",
            price=290.0 + i,
            country="United Kingdom",
            region="Europe",
            deal_type=DealType.EXPLORE_DROP,
        )
        for i, dest in enumerate(("LHR", "CDG", "MAD"))
    ]
    sf_deal = FlightDeal(
        origin="JFK",
        destination="Montego Bay",
        destination_name="Montego Bay",
        departure_date="January 2027",
        return_date="Flexible",
        price=283.0,
        deal_type=DealType.SECRET_FLYING,
        deep_link="https://www.secretflying.com/posts/test",
        source="secret_flying",
    )

    monkeypatch.setattr("src.tracker.ExploreScanner.scan_all_origins", lambda self: explore_cands)
    monkeypatch.setattr("src.tracker.PinnedWatcher.check_all", lambda self: [])
    monkeypatch.setattr("src.tracker.SecretFlyingScanner.scan", lambda self: [sf_deal])
    monkeypatch.setattr("src.targeted.TargetedTripScanner.scan_all", lambda self: [])
    monkeypatch.setattr("src.watches.WatchManager.get_active", lambda self: [])
    monkeypatch.setattr("src.verifier.fetch_cheapest_tab_flights", lambda **kw: [])

    ds1_calls = []

    def _rate_limited_ds1(**kw):
        ds1_calls.append(kw["destination"])
        raise RateLimitedError("429 CAPTCHA")

    monkeypatch.setattr("src.verifier.query_ds1_flights", _rate_limited_ds1)
    monkeypatch.setattr("src.verifier.SearchFlights.search", lambda *a, **kw: None)
    monkeypatch.setattr("src.verifier.fetch_cheapest_tab_flights", lambda *a, **kw: [])

    alerts = []
    monkeypatch.setattr("src.tracker.Notifier.notify", lambda self, deal: alerts.append(deal) or {"telegram": True})

    run_tracker(dry_run=True)

    # Circuit breaker stopped after 1st Google HTML 429 instead of hammering all 3
    assert len(ds1_calls) == 1
    # Flexible Secret Flying deal still passed through and alerted
    assert len(alerts) == 1
    assert alerts[0].deal_type == DealType.SECRET_FLYING

    # Only Secret Flying deal was marked seen; rate-limited Explore deals were NOT buried
    final_state = orig_sm(seen_deals_path=seen_path, price_history_path=hist_path)
    assert len(final_state.seen_deals) == 1
    assert any(v["source"] == "secret_flying" for v in final_state.seen_deals.values())


def test_explore_records_baseline_even_for_expensive_routes(tmp_path):
    cfg = TrackerConfig(origins=["EWR"])
    state = _make_state(tmp_path)
    scanner = ExploreScanner(cfg, state)

    fake_dest = SimpleNamespace(
        price=1120.0,
        destination_airport="NRT",
        name="Tokyo",
        country="Japan",
        stops=1,
        layover_minutes=90,
        departure_date="2027-05-04",
        airline_name="ANA",
        airline="NH",
        duration_minutes=850,
    )
    scanner.search_client = SimpleNamespace(search=lambda *a, **kw: SimpleNamespace(destinations=[fake_dest]))
    scanner.generate_scan_dates = lambda: ["2027-05-04"]

    deals = scanner.scan_origin("EWR")
    assert deals == []  # $1,120 exceeds $680 ceiling and has no baseline yet
    assert "explore:EWR-NRT" in state.price_history
    assert state.price_history["explore:EWR-NRT"][0]["price"] == 1120.0


def test_telegram_alert_includes_z_score_and_new_low(monkeypatch):
    sent = {}

    def _fake_post(url, json=None, timeout=10):
        sent["payload"] = json
        return SimpleNamespace(raise_for_status=lambda: None)

    monkeypatch.setattr("requests.post", _fake_post)
    notifier = Notifier(telegram_token="tok", telegram_chat_id="123")
    deal = FlightDeal(
        origin="EWR",
        destination="NRT",
        destination_name="Tokyo, Japan",
        departure_date="2027-05-04",
        return_date="2027-05-18",
        price=620.0,
        deal_type=DealType.MISTAKE_FARE,
        airline="ANA",
        stops=0,
        duration_minutes=840,
        baseline_price=1400.0,
        drop_pct=55.7,
        deep_link="https://www.google.com/travel/flights",
        extra_metadata={"z_score": 4.5, "is_new_low": True},
    )
    assert notifier.send_telegram(deal) is True
    assert "4.5σ outlier • 90d low" in sent["payload"]["text"]


def test_verifier_uses_playwright_primary_to_find_cheapest_tab_fare(tmp_path, monkeypatch):
    """Playwright primary catches Cheapest-tab fares invisible to ds:1/flights endpoints."""
    cfg = TrackerConfig()
    state = _make_state(tmp_path)
    verifier = FlightVerifier(cfg, state_mgr=state)

    ds1_called = {"count": 0}

    def _fake_ds1(**kw):
        ds1_called["count"] += 1
        return [{"price": 470.0, "airlines": ["Iberia"], "stops": 1, "total_duration": 520}]

    monkeypatch.setattr(
        "src.verifier.fetch_cheapest_tab_flights",
        lambda **kw: [{"price": 375.0, "airlines": ["TAP Air Portugal"], "stops": 1, "total_duration": 560}],
    )
    monkeypatch.setattr("src.verifier.query_ds1_flights", _fake_ds1)

    deal = FlightDeal(
        origin="EWR",
        destination="MAD",
        departure_date="2027-03-03",
        return_date="2027-03-17",
        price=285.0,
        country="Spain",
        region="Europe",
    )
    verified = verifier.verify_deal(deal)

    assert verified is not None
    assert verified.price == 375.0
    assert ds1_called["count"] == 0
    assert state.price_history["EWR-MAD"][0]["price"] == 375.0


def test_verifier_playwright_rate_limit_disables_playwright_and_falls_back_to_ds1(tmp_path, monkeypatch):
    """If Playwright hits /sorry/, pw_rate_limited trips and verifier falls back to ds1 once."""
    cfg = TrackerConfig()
    state = _make_state(tmp_path)
    verifier = FlightVerifier(cfg, state_mgr=state)

    pw_calls = {"count": 0}

    def _pw_sorry(**kw):
        pw_calls["count"] += 1
        raise RateLimitedError("sorry page")

    monkeypatch.setattr("src.verifier.fetch_cheapest_tab_flights", _pw_sorry)
    monkeypatch.setattr(
        "src.verifier.query_ds1_flights",
        lambda **kw: [{"price": 395.0, "airlines": ["Aer Lingus"], "stops": 0, "total_duration": 410}],
    )

    deal1 = FlightDeal(
        origin="EWR",
        destination="DUB",
        departure_date="2027-04-01",
        return_date="2027-04-08",
        price=380.0,
        country="Ireland",
        region="Europe",
    )
    deal2 = FlightDeal(
        origin="EWR",
        destination="MAD",
        departure_date="2027-04-02",
        return_date="2027-04-09",
        price=390.0,
        country="Spain",
        region="Europe",
    )

    res1 = verifier.verify_deal(deal1)
    res2 = verifier.verify_deal(deal2)

    assert res1 is not None and res1.price == 395.0
    assert res2 is not None and res2.price == 395.0
    assert verifier.pw_rate_limited is True
    assert pw_calls["count"] == 1
