"""Pinned route watcher for reprice alerts and airline eCredit savings."""

from __future__ import annotations

import logging
from typing import Optional

from fli.core.links import google_flights_url
from fli.models import Airport, MaxStops, PassengerInfo, SeatType, TripType
from fli.models.google_flights.flights import FlightSegment
from fli.search.flights import FlightSearchFilters, SearchFlights

from src.ds1_parser import RateLimitedError, query_ds1_flights
from src.models import DealType, FlightDeal, PinnedWatch
from src.playwright_flights import PlaywrightFlightSession, fetch_cheapest_tab_flights
from src.state import StateManager

logger = logging.getLogger(__name__)

SEAT_TYPE_MAP = {
    "ECONOMY": SeatType.ECONOMY,
    "PREMIUM_ECONOMY": SeatType.PREMIUM_ECONOMY,
    "BUSINESS": SeatType.BUSINESS,
    "FIRST": SeatType.FIRST,
}


def _get_airport_enum(code: str) -> Optional[Airport]:
    """Retrieve Airport enum by code safely."""
    code_clean = code.strip().upper()
    try:
        return getattr(Airport, code_clean, None) or Airport(code_clean)
    except Exception:
        return None


class PinnedWatcher:
    """Monitors pinned booked routes for price drops eligible for rebooking credits."""

    def __init__(
        self,
        watches: list[PinnedWatch],
        currency: str = "USD",
        max_layover_hours: float = 6.0,
        state_mgr: Optional[StateManager] = None,
        pw_session: Optional[PlaywrightFlightSession] = None,
    ):
        self.watches = watches
        self.currency = currency
        self.max_layover_minutes = int(max_layover_hours * 60)
        self.state_mgr = state_mgr
        self.pw_session = pw_session
        self.search_client = SearchFlights()

    def search_via_fli(self, watch: PinnedWatch) -> Optional[FlightDeal]:
        """Search pinned route using punitarani/fli SearchFlights."""
        origin_enum = _get_airport_enum(watch.origin)
        dest_enum = _get_airport_enum(watch.destination)

        if not origin_enum or not dest_enum:
            logger.warning(
                f"Unknown airport code in pinned watch: {watch.origin} or {watch.destination}"
            )
            return None

        seat_type = SEAT_TYPE_MAP.get(watch.cabin_class.upper(), SeatType.ECONOMY)

        segments = [
            FlightSegment(
                departure_airport=[(origin_enum, 0)],
                arrival_airport=[(dest_enum, 0)],
                travel_date=watch.departure_date,
            ),
            FlightSegment(
                departure_airport=[(dest_enum, 0)],
                arrival_airport=[(origin_enum, 0)],
                travel_date=watch.return_date,
            ),
        ]

        filters = FlightSearchFilters(
            trip_type=TripType.ROUND_TRIP,
            passenger_info=PassengerInfo(adults=1),
            flight_segments=segments,
            stops=MaxStops.ONE_STOP_OR_FEWER,
            seat_type=seat_type,
        )

        try:
            results = self.search_client.search(filters, currency=self.currency)
            if not results:
                return None

            best_deal: Optional[FlightDeal] = None
            lowest_price = float("inf")

            for item in results:
                # Round-trip results come as (outbound, return) tuple
                if isinstance(item, tuple) and len(item) > 0:
                    outbound = item[0]
                    ret_leg = item[1] if len(item) > 1 else None
                    price = ret_leg.price if (ret_leg and ret_leg.price is not None) else outbound.price
                    airline = getattr(outbound, "primary_airline_name", None) or (
                        outbound.primary_airline.name if hasattr(outbound, "primary_airline") and outbound.primary_airline else "Various"
                    )
                    stops = outbound.stops
                    duration = outbound.duration

                    # Check layover restrictions
                    if outbound.layovers:
                        longest_layover = max((l.duration for l in outbound.layovers if hasattr(l, "duration")), default=0)
                        if longest_layover > self.max_layover_minutes:
                            continue
                elif hasattr(item, "price"):
                    price = item.price
                    airline = getattr(item, "primary_airline_name", "Various")
                    stops = getattr(item, "stops", 0)
                    duration = getattr(item, "duration", None)
                else:
                    continue

                if price and price < lowest_price:
                    lowest_price = price
                    deep_link = google_flights_url(
                        watch.origin,
                        watch.destination,
                        watch.departure_date,
                        watch.return_date,
                        currency=self.currency,
                    )
                    best_deal = FlightDeal(
                        origin=watch.origin,
                        destination=watch.destination,
                        departure_date=watch.departure_date,
                        return_date=watch.return_date,
                        price=lowest_price,
                        currency=self.currency,
                        deal_type=DealType.REPRICE_CREDIT,
                        airline=str(airline),
                        stops=stops,
                        duration_minutes=duration,
                        booked_price=watch.booked_price,
                        potential_savings=(watch.booked_price - lowest_price) if watch.booked_price and lowest_price < watch.booked_price else None,
                        deep_link=deep_link,
                        notes=watch.notes,
                        source="fli_search_flights",
                    )

            return best_deal

        except Exception as e:
            logger.warning(f"Error querying fli SearchFlights for {watch.origin}->{watch.destination}: {e}")
            return None

    def search_via_fast_flights_fallback(self, watch: PinnedWatch) -> Optional[FlightDeal]:
        """Fallback to safe ds:1 parser if fli encounters schema errors."""
        try:
            flights = query_ds1_flights(
                origin=watch.origin,
                destination=watch.destination,
                dep_date=watch.departure_date,
                ret_date=watch.return_date,
                max_stops=1,
                seat=watch.cabin_class,
                currency=self.currency,
            )
            if not flights:
                return None

            best_flight = min(flights, key=lambda f: f["price"])
            price = float(best_flight["price"])
            if price <= 0:
                return None

            airlines = best_flight.get("airlines") or ["Various"]
            airline_str = ", ".join(airlines)

            deep_link = google_flights_url(
                watch.origin,
                watch.destination,
                watch.departure_date,
                watch.return_date,
                currency=self.currency,
            )

            return FlightDeal(
                origin=watch.origin,
                destination=watch.destination,
                departure_date=watch.departure_date,
                return_date=watch.return_date,
                price=price,
                currency=self.currency,
                deal_type=DealType.REPRICE_CREDIT,
                airline=airline_str,
                stops=best_flight.get("stops", 1),
                duration_minutes=best_flight.get("total_duration"),
                booked_price=watch.booked_price,
                potential_savings=(watch.booked_price - price) if watch.booked_price and price < watch.booked_price else None,
                deep_link=deep_link,
                notes=watch.notes,
                source="fast_flights_fallback",
            )
        except RateLimitedError:
            raise
        except Exception as e:
            logger.warning(f"ds1 lookup failed for {watch.origin}->{watch.destination}: {e}")
            return None

    def search_via_playwright(self, watch: PinnedWatch) -> Optional[FlightDeal]:
        """Search Google Flights Cheapest tab via Playwright so lower OTA fares aren't missed."""
        flights = fetch_cheapest_tab_flights(
            origin=watch.origin,
            destination=watch.destination,
            dep_date=watch.departure_date,
            ret_date=watch.return_date,
            max_stops=1,
            seat=watch.cabin_class,
            currency=self.currency,
            session=self.pw_session,
            raise_on_rate_limit=True,
        )
        if not flights:
            return None

        best_flight = min(flights, key=lambda f: f["price"])
        price = float(best_flight["price"])
        if price <= 0:
            return None

        airlines = best_flight.get("airlines") or ["Various"]
        deep_link = google_flights_url(
            watch.origin,
            watch.destination,
            watch.departure_date,
            watch.return_date,
            currency=self.currency,
        )
        return FlightDeal(
            origin=watch.origin,
            destination=watch.destination,
            departure_date=watch.departure_date,
            return_date=watch.return_date,
            price=price,
            currency=self.currency,
            deal_type=DealType.REPRICE_CREDIT,
            airline=", ".join(airlines),
            stops=best_flight.get("stops", 1),
            duration_minutes=best_flight.get("total_duration"),
            booked_price=watch.booked_price,
            potential_savings=(watch.booked_price - price) if watch.booked_price and price < watch.booked_price else None,
            deep_link=deep_link,
            notes=watch.notes,
            source="playwright_cheapest",
        )

    def check_all(self) -> list[FlightDeal]:
        """Check all configured pinned watches and return qualifying drop deals."""
        qualifying_deals: list[FlightDeal] = []
        pw_rate_limited = False

        for watch in self.watches:
            logger.info(
                f"Checking pinned watch {watch.origin} -> {watch.destination} "
                f"({watch.departure_date} to {watch.return_date}, target: ${watch.target_price})"
            )

            # 1. Try Playwright Cheapest-tab first (captures JS-only / OTA fares)
            deal: Optional[FlightDeal] = None
            if not pw_rate_limited:
                try:
                    deal = self.search_via_playwright(watch)
                except RateLimitedError as e:
                    logger.warning(f"Pinned Playwright {watch.origin}->{watch.destination} rate limited: {e}")
                    pw_rate_limited = True
                except Exception as e:
                    logger.debug(f"Pinned Playwright lookup failed for {watch.origin}->{watch.destination}: {e}")

            # 2. Fallback to single-request ds:1 parser if Playwright unavailable/empty/blocked
            rate_limited = False
            if not deal:
                try:
                    deal = self.search_via_fast_flights_fallback(watch)
                except RateLimitedError as e:
                    logger.warning(f"Pinned watch {watch.origin}->{watch.destination} hit rate limit: {e}")
                    rate_limited = True

            # 3. Fall back to fli SearchFlights only if not rate-limited
            if not deal and not rate_limited:
                logger.info(f"Trying fli SearchFlights fallback for {watch.origin} -> {watch.destination}")
                deal = self.search_via_fli(watch)

            if not deal:
                continue

            if self.state_mgr and deal.price > 0:
                dep_month = watch.departure_date[:7] if watch.departure_date else None
                self.state_mgr.record_price(
                    origin=watch.origin,
                    destination=watch.destination,
                    price=deal.price,
                    dep_month=dep_month,
                    source="verified",
                )

            # Check qualification criteria:
            # 1. Price is below target_price
            # 2. Or price is below already-booked price (eligible for eCredit rebooking)
            is_target_met = deal.price <= watch.target_price
            has_reprice_credit = watch.booked_price and deal.price < watch.booked_price

            if is_target_met or has_reprice_credit:
                if has_reprice_credit:
                    savings = watch.booked_price - deal.price
                    deal.potential_savings = savings
                    deal.notes = (
                        f"Price dropped from ${watch.booked_price:.0f} to ${deal.price:.0f}! "
                        f"Cancel and rebook for ${savings:.0f} airline eCredit."
                    )
                logger.info(
                    f"Pinned deal matched! {watch.origin} -> {watch.destination} @ ${deal.price:.0f} "
                    f"(Target: ${watch.target_price:.0f}, Booked: ${watch.booked_price or 0:.0f})"
                )
                qualifying_deals.append(deal)
            else:
                logger.info(
                    f"Pinned route {watch.origin} -> {watch.destination} current price ${deal.price:.0f} "
                    f"does not beat target (${watch.target_price:.0f}) or booked (${watch.booked_price or 0:.0f})."
                )

        return qualifying_deals
