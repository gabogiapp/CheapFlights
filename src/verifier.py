"""Flight deal live verification module to eliminate phantom fares and one-way pricing errors."""

from __future__ import annotations

import logging
from typing import Optional

from fli.models import Airport, MaxStops, PassengerInfo, SeatType, TripType
from fli.models.google_flights.flights import FlightSegment
from fli.search.flights import FlightSearchFilters, SearchFlights

from src.config import TrackerConfig
from src.ds1_parser import RateLimitedError, query_ds1_flights
from src.models import DealType, FlightDeal
from src.playwright_flights import PlaywrightFlightSession, fetch_cheapest_tab_flights
from src.state import StateManager, classify_deal_anomaly

logger = logging.getLogger(__name__)


def _get_airport_enum(code: str) -> Optional[Airport]:
    """Retrieve Airport enum safely."""
    clean = code.strip().upper()
    try:
        return getattr(Airport, clean, None) or Airport(clean)
    except Exception:
        return None


class FlightVerifier:
    """Verifies discovered deals against live inventory and records verified round-trip baselines."""

    def __init__(
        self,
        config: TrackerConfig,
        state_mgr: Optional[StateManager] = None,
        pw_session: Optional[PlaywrightFlightSession] = None,
    ):
        self.config = config
        self.state_mgr = state_mgr
        self.pw_session = pw_session
        self.search_client = SearchFlights()
        self.last_status: str = "idle"
        self.rate_limited: bool = False
        self.pw_rate_limited: bool = False

    def verify_deal(self, deal: FlightDeal) -> Optional[FlightDeal]:
        """Verify deal against live Google Flights inventory.

        Sets ``self.last_status`` to one of:
        - ``"verified"``: live itinerary confirmed and passed criteria
        - ``"rejected"``: live price retrieved, but failed ceiling/drop criteria
        - ``"rate_limited"``: blocked by Google HTTP 429 / CAPTCHA
        - ``"error"``: transient fetch/parse failure without live price
        """
        self.last_status = "error"

        # Reprice credits and targeted trips are already queried against live inventory
        if deal.deal_type in (DealType.REPRICE_CREDIT, DealType.TARGETED_TRIP):
            self.last_status = "verified"
            return deal

        # Secret Flying posts with flexible dates bypass round-trip date locking
        if deal.return_date == "Flexible" or not deal.return_date or len(deal.departure_date) != 10:
            logger.info(f"[VERIFY] Passing through Secret Flying / flexible deal: {deal.destination_name}")
            self.last_status = "verified"
            return deal

        # 1. Primary: Playwright Cheapest-tab + Best/Other (sees OTA & hidden budget fares)
        live_quote = None if self.pw_rate_limited else self._fetch_via_playwright(deal)

        # 2. Fallback to single-request ds:1 parser if Playwright was unavailable, empty, or blocked
        if live_quote is None:
            live_quote = self._fetch_via_ds1(deal)

        # 3. Fallback to fli SearchFlights only on non-rate-limit misses
        if live_quote is None and self.last_status != "rate_limited":
            live_quote = self._fetch_via_fli(deal)

        if live_quote is None:
            return None

        return self._evaluate_and_record_live_quote(deal, live_quote)

    def _fetch_via_ds1(self, deal: FlightDeal) -> Optional[dict]:
        """Fetch live round-trip options in 1 HTTP request via ds1_parser."""
        try:
            flights = query_ds1_flights(
                origin=deal.origin,
                destination=deal.destination,
                dep_date=deal.departure_date,
                ret_date=deal.return_date,
                max_stops=1,
                seat="economy",
                currency=deal.currency or self.config.currency,
                language=self.config.language,
            )
            if not flights:
                self.last_status = "error"
                return None

            best = min(flights, key=lambda f: f["price"])
            live_price = float(best["price"])
            if live_price <= 0:
                return None

            airlines = best.get("airlines") or [deal.airline]
            return {
                "price": live_price,
                "airline": ", ".join(airlines),
                "stops": best.get("stops", deal.stops),
                "duration_minutes": best.get("total_duration") or deal.duration_minutes,
            }
        except RateLimitedError as e:
            logger.warning(f"[RATE LIMITED] Google CAPTCHA/429 during verify for {deal.origin}->{deal.destination}: {e}")
            self.rate_limited = True
            self.last_status = "rate_limited"
            return None
        except Exception as e:
            logger.debug(f"ds1 verify error for {deal.origin}->{deal.destination}: {e}")
            self.last_status = "error"
            return None

    def _fetch_via_fli(self, deal: FlightDeal) -> Optional[dict]:
        """Fallback live round-trip lookup via punitarani/fli SearchFlights."""
        origin_enum = _get_airport_enum(deal.origin)
        dest_enum = _get_airport_enum(deal.destination)
        if not origin_enum or not dest_enum:
            return None

        segments = [
            FlightSegment(
                departure_airport=[(origin_enum, 0)],
                arrival_airport=[(dest_enum, 0)],
                travel_date=deal.departure_date,
            ),
            FlightSegment(
                departure_airport=[(dest_enum, 0)],
                arrival_airport=[(origin_enum, 0)],
                travel_date=deal.return_date,
            ),
        ]
        filters = FlightSearchFilters(
            trip_type=TripType.ROUND_TRIP,
            passenger_info=PassengerInfo(adults=1),
            flight_segments=segments,
            stops=MaxStops.ONE_STOP_OR_FEWER,
            seat_type=SeatType.ECONOMY,
        )

        try:
            results = self.search_client.search(
                filters,
                top_n=1,
                currency=deal.currency or self.config.currency,
                language=self.config.language,
                country=self.config.country,
            )
            if not results or not results[0]:
                return None

            combo = results[0]
            outbound = combo[0]
            ret_leg = combo[1] if len(combo) > 1 else None
            raw_price = ret_leg.price if (ret_leg and ret_leg.price is not None) else outbound.price
            if raw_price is None or float(raw_price) <= 0:
                return None

            return {
                "price": float(raw_price),
                "airline": getattr(outbound, "primary_airline_name", None) or deal.airline,
                "stops": getattr(outbound, "stops", deal.stops),
                "duration_minutes": getattr(outbound, "duration", deal.duration_minutes),
            }
        except Exception as e:
            msg = str(e).lower()
            if "429" in msg or "throttl" in msg or "no ds:1" in msg:
                self.rate_limited = True
                self.last_status = "rate_limited"
            logger.debug(f"fli fallback verify failed for {deal.origin}->{deal.destination}: {e}")
            return None

    def _fetch_via_playwright(self, deal: FlightDeal) -> Optional[dict]:
        """Primary browser fetcher capturing Google Flights' JS-gated Cheapest tab + SSR fares."""
        try:
            flights = fetch_cheapest_tab_flights(
                origin=deal.origin,
                destination=deal.destination,
                dep_date=deal.departure_date,
                ret_date=deal.return_date,
                max_stops=1,
                seat="economy",
                currency=deal.currency or self.config.currency,
                language=self.config.language,
                session=self.pw_session,
                raise_on_rate_limit=True,
            )
            if not flights:
                return None
            best = min(flights, key=lambda f: f["price"])
            if float(best["price"]) <= 0:
                return None
            return {
                "price": float(best["price"]),
                "airline": ", ".join(best.get("airlines") or [deal.airline]),
                "stops": best.get("stops", deal.stops),
                "duration_minutes": best.get("total_duration") or deal.duration_minutes,
            }
        except RateLimitedError as e:
            logger.warning(f"[PLAYWRIGHT RATE LIMITED] {deal.origin}->{deal.destination}: {e}")
            self.pw_rate_limited = True
            self.last_status = "rate_limited"
            return None
        except Exception as e:
            logger.debug(f"Playwright verify lookup failed for {deal.origin}->{deal.destination}: {e}")
            return None

    def _evaluate_and_record_live_quote(self, deal: FlightDeal, live_quote: dict) -> Optional[FlightDeal]:
        """Record live round-trip baseline unconditionally, then classify deal qualification."""
        live_price = float(live_quote["price"])
        live_airline = live_quote["airline"]
        live_stops = live_quote["stops"]
        live_duration = live_quote["duration_minutes"]

        region = deal.region or self.config.get_region_for_destination(
            country=deal.country,
            destination_name=deal.destination_name,
            airport_code=deal.destination,
        )
        ceiling = self.config.get_ceiling_for_region(region)
        dep_month = deal.departure_date[:7] if deal.departure_date else None

        stats = {
            "baseline": None,
            "drop_pct": None,
            "z_score": None,
            "observations": 0,
            "historical_min": None,
            "is_new_low": False,
        }
        if self.state_mgr:
            stats = self.state_mgr.evaluate_statistical_anomaly(
                origin=deal.origin,
                destination=deal.destination,
                current_price=live_price,
                days=self.config.baseline_window_days,
                min_observations=self.config.min_baseline_observations,
                dep_month=dep_month,
                source="verified",
            )
            # Always record verified live round-trip fare BEFORE qualification check so
            # normal/rejected routes also build clean 90-day baselines.
            self.state_mgr.record_price(
                origin=deal.origin,
                destination=deal.destination,
                price=live_price,
                dep_month=dep_month,
                source="verified",
            )

        drop_pct = stats["drop_pct"]
        baseline = stats["baseline"]
        z_score = stats["z_score"]
        is_new_low = stats["is_new_low"]

        # Cold-start bridge: if verified round-trip baseline hasn't hit min_observations yet,
        # honor a strong Explore statistical anomaly ONLY when the live round-trip price
        # closely matches Explore (<= 1.25x), proving it isn't a one-way phantom quote.
        explore_drop = deal.extra_metadata.get("explore_drop_pct")
        explore_z = deal.extra_metadata.get("explore_z_score")
        explore_baseline = deal.extra_metadata.get("explore_baseline")
        if baseline is None and explore_drop is not None and deal.price > 0 and live_price <= (deal.price * 1.25):
            drop_pct = explore_drop
            baseline = explore_baseline
            z_score = explore_z
            is_new_low = bool(deal.extra_metadata.get("explore_is_new_low"))

        meets_ceiling, meets_drop, is_mistake_fare = classify_deal_anomaly(
            current_price=live_price,
            ceiling=ceiling,
            drop_pct=drop_pct,
            z_score=z_score,
            drop_threshold_pct=self.config.drop_threshold_pct,
            stat_min_pct=self.config.statistical_drop_min_pct,
            stat_z_threshold=self.config.statistical_drop_z_score,
        )

        if not (meets_ceiling or meets_drop):
            drop_info = f" (drop {drop_pct:.1f}% below ${baseline:,.0f} baseline)" if drop_pct and baseline else ""
            ceiling_str = f"${ceiling:,.0f}" if ceiling is not None else "N/A"
            logger.warning(
                f"[VERIFY REJECTED] {deal.origin} -> {deal.destination}: "
                f"Live round-trip is ${live_price:,.0f} (exceeds {ceiling_str} ceiling for {region}{drop_info})."
            )
            self.last_status = "rejected"
            return None

        deal_type = DealType.MISTAKE_FARE if is_mistake_fare else DealType.EXPLORE_DROP

        logger.info(
            f"[VERIFIED] {deal.origin} -> {deal.destination}: "
            f"Confirmed live round-trip at ${live_price:,.0f} on {live_airline} "
            f"({'MISTAKE FARE' if is_mistake_fare else 'deal below ceiling/drop'})!"
        )
        deal.price = live_price
        deal.airline = live_airline
        deal.stops = live_stops
        deal.duration_minutes = live_duration
        deal.baseline_price = baseline
        deal.drop_pct = drop_pct
        deal.deal_type = deal_type
        deal.extra_metadata.update({
            "z_score": z_score,
            "historical_min": stats["historical_min"],
            "is_new_low": is_new_low,
            "verified_observations": stats["observations"],
        })
        self.last_status = "verified"
        return deal
