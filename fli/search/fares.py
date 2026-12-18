"""Fare-class and bag-fee details, derived from re-priced search pages.

Google shows what a fare buys (basic economy or not, the next fare up, bag
fees) only once a flight is picked, through ``GetBookingResults`` — the call
gated behind a browser-signed header since 2026-08. The search page itself,
though, can be re-priced with two of its own filters:

* "Economy (exclude Basic)" (``tfs`` field 25) — every row is then the
  cheapest *non-basic* fare for that flight;
* the Bags filter (``tfs`` field 13) — every row then includes the fee for
  one checked bag, or a carry-on, on those exact dates.

Re-fetching the pages behind a search's results with each filter and matching
itineraries by flight number gives, per flight, whether its cheapest price is
basic economy, what the next fare up costs, and what a bag adds. Measured
2026-11-24 (JFK-LAX 2027-01-20): every $179 fare re-priced to $234 without
basic; one checked bag added $50 on JetBlue and $55 on American.

No other source fills this gap: airlines publish no fee API, Amadeus closed
its self-service APIs in July 2026, and the US BTS publishes only fee
revenue. Google's page does link each airline's own baggage-policy page
(``ds:1[11]``), which :func:`parse_baggage_policies` exposes alongside.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from fli.models import BagsFilter, FareDetails, FlightResult, FlightSearchFilters, SeatType
from fli.models.google_flights.base import TripType

if TYPE_CHECKING:
    from fli.search.flights import SearchFlights

logger = logging.getLogger(__name__)

Itinerary = FlightResult | tuple[FlightResult, ...]
_Key = tuple[tuple[str, str, str], ...]

# Each re-priced page gets one delayed retry on top of the page fetch's own:
# re-prices go out in a burst alongside the original search, and Google's
# intermittent error 13 clusters under bursts.
VARIANT_ATTEMPTS = 2
VARIANT_RETRY_DELAY = 1.5

# At most this many re-priced pages in flight at once. All of them share the
# client's rate limit anyway; capping the burst keeps fewer pages landing in
# one of Google's error-13 clusters.
MAX_PARALLEL_PAGES = 6

# Indirection so tests can skip the delay.
_sleep = time.sleep

# The included-bags count each bag re-price must raise for its price to count.
_BAG_FIELDS = {"checked_bag": "checked_bags_included", "carry_on": "carry_on_bags_included"}

# A price that moves by less than this between two searches has not changed:
# Google rounds displayed fares to whole units.
_EPSILON = 0.5


def itinerary_price(itinerary: Itinerary) -> float | None:
    """Return the price Google quotes for a whole itinerary.

    A round trip's return rows are priced as the total for that exact
    outbound + return pairing ("$344 round trip total"); the outbound row
    only says what the cheapest pairing starting with it costs ("from $238").
    So the itinerary's price is its final segment's, falling back to the
    outbound's when the final row carries none.
    """
    if isinstance(itinerary, FlightResult):
        return itinerary.price
    for segment in reversed(itinerary):
        if segment.price is not None:
            return segment.price
    return None


def _segments(itinerary: Itinerary) -> tuple[FlightResult, ...]:
    return (itinerary,) if isinstance(itinerary, FlightResult) else itinerary


def itinerary_key(itinerary: Itinerary) -> _Key:
    """Identify an itinerary by every leg's carrier, flight number and date."""
    return tuple(
        (
            getattr(leg.airline, "name", str(leg.airline)).removeprefix("_"),
            str(leg.flight_number),
            leg.departure_datetime.date().isoformat(),
        )
        for segment in _segments(itinerary)
        for leg in segment.legs
    )


def _variant(filters: FlightSearchFilters, **changes: Any) -> FlightSearchFilters:
    copy = deepcopy(filters)
    for name, value in changes.items():
        setattr(copy, name, value)
    return copy


def _bag_priced_in(itinerary: Itinerary, bag_field: str | None) -> bool:
    """Whether a bag re-price actually priced the bag in for this itinerary.

    Google only prices a bag in when it knows the airline's fee; when it does
    not (Frontier, measured 2026-11-24: "May not include checked bags"), the
    row keeps its old price and its included count stays at 0, which would
    otherwise read as a free bag.
    """
    if bag_field is None:
        return True
    return all((getattr(segment, bag_field) or 0) >= 1 for segment in _segments(itinerary))


def _difference(other: float | None, base: float | None) -> float | None:
    if other is None or base is None:
        return None
    delta = other - base
    # A fare never gets cheaper by adding a bag or dropping basic economy; a
    # negative difference means Google re-ranked the rows, not a real price.
    if delta < -_EPSILON:
        return None
    return max(delta, 0.0)


def _upgrade_tolerance(upgrade: float) -> float:
    """How far below the upgrade a carry-on price still means "upgrade".

    Google prices each re-fetched page on its own, so the cheapest fare with a
    carry-on and the cheapest non-basic fare can differ by a few dollars for
    the same pairing (live: $110 vs $120 on a United round trip).
    """
    return max(15.0, 0.15 * upgrade)


def _includes_carry_on(itinerary: Itinerary) -> bool | None:
    counts = [s.carry_on_bags_included for s in _segments(itinerary)]
    if any(c is None for c in counts):
        return None
    return all(c > 0 for c in counts)


def _outbounds(results: list[Itinerary]) -> list[FlightResult]:
    """List the distinct outbound flights a round trip's pairings were built from."""
    seen: dict[_Key, FlightResult] = {}
    for itinerary in results:
        outbound = _segments(itinerary)[0]
        seen.setdefault(itinerary_key(outbound), outbound)
    return list(seen.values())


def _pages(
    variant: FlightSearchFilters, results: list[Itinerary], round_trip: bool
) -> list[tuple[FlightSearchFilters, FlightResult | None]]:
    """List the pages to re-fetch for one variant: the very pages behind ``results``.

    A one-way search is one page. A round trip's pairings each come from the
    return page of one selected outbound, so those return pages are re-fetched
    with the same outbound selected. Re-running the whole search instead
    would let Google re-rank the outbounds under the variant and expand
    different ones, and pairings that were not re-expanded could not be
    matched (their fees came back empty).
    """
    if not round_trip:
        return [(variant, None)]
    pages = []
    for outbound in _outbounds(results):
        page = deepcopy(variant)
        page.flight_segments[0].selected_flight = outbound
        pages.append((page, outbound))
    return pages


def fetch_fare_details(
    filters: FlightSearchFilters,
    results: list[Itinerary],
    *,
    search_factory: type[SearchFlights] | Callable[[], Any] | None = None,
    top_n: int = 5,
    currency: str | None = None,
    language: str | None = None,
    country: str | None = None,
) -> list[FareDetails]:
    """Work out :class:`FareDetails` for each of ``results``.

    Re-fetches the pages behind ``results`` — one for a one-way search, one
    return page per outbound for a round trip — with basic economy excluded,
    with one checked bag priced in, and (only when some fare lacks one) with
    a carry-on priced in, then compares each itinerary's price across them.

    Checks that cannot apply are skipped rather than reported as findings:
    the basic-economy check outside economy or when ``filters`` already
    exclude basic fares, the bag checks when ``filters`` already price bags.

    A page that still fails after a retry costs only the fields it would
    have filled — they come back ``None`` — never the caller's results. An
    itinerary the re-priced page did not list also gets ``None``.

    Args:
        filters: The filters ``results`` were searched with.
        results: What :meth:`SearchFlights.search` returned for them.
        search_factory: Callable returning a ``SearchFlights``-like object
            with :meth:`~fli.search.SearchFlights.fetch_page`; defaults to
            :class:`fli.search.SearchFlights`.
        top_n: Unused; kept for callers that pass the original search's.
        currency: Same ``curr`` the original search used.
        language: Same ``hl`` the original search used.
        country: Same ``gl`` the original search used.

    Returns:
        One :class:`FareDetails` per entry of ``results``, in order.

    """
    del top_n  # the pages are taken from the results themselves
    if search_factory is None:
        from fli.search.flights import SearchFlights

        search_factory = SearchFlights

    if filters.trip_type == TripType.MULTI_CITY or not results:
        return [FareDetails() for _ in results]

    round_trip = filters.trip_type == TripType.ROUND_TRIP
    bags = filters.bags
    variants: dict[str, FlightSearchFilters] = {}
    if filters.seat_type == SeatType.ECONOMY and not filters.exclude_basic_economy:
        variants["no_basic"] = _variant(filters, exclude_basic_economy=True)
    if bags is None or bags.checked_bags == 0:
        variants["checked_bag"] = _variant(
            filters, bags=BagsFilter(checked_bags=1, carry_on=bool(bags and bags.carry_on))
        )
    if (bags is None or not bags.carry_on) and any(_includes_carry_on(r) is False for r in results):
        variants["carry_on"] = _variant(
            filters, bags=BagsFilter(checked_bags=bags.checked_bags if bags else 0, carry_on=True)
        )

    jobs = [
        (name, page, outbound)
        for name, variant in variants.items()
        for page, outbound in _pages(variant, results, round_trip)
    ]

    def run(job: tuple[str, FlightSearchFilters, FlightResult | None]) -> Any:
        name, page, outbound = job
        for attempt in range(VARIANT_ATTEMPTS):
            try:
                rows = search_factory().fetch_page(
                    page, currency=currency, language=language, country=country
                )
            except Exception as exc:  # noqa: BLE001 — one failed page must not sink the search
                if attempt + 1 < VARIANT_ATTEMPTS:
                    _sleep(VARIANT_RETRY_DELAY)
                    continue
                logger.warning("Could not re-price a page for fare details (%s): %s", name, exc)
                return name, None
            found = {}
            for row in rows or []:
                itinerary = (outbound, row) if outbound is not None else row
                price = itinerary_price(itinerary)
                # Only the re-fetched row says whether the bag was priced in: a
                # round trip's outbound is the original search's, never re-priced.
                if price is not None and _bag_priced_in(row, _BAG_FIELDS.get(name)):
                    found.setdefault(itinerary_key(itinerary), price)
            return name, found
        return name, None  # pragma: no cover — the loop always returns

    # A private pool, not the shared one: callers may already be running on
    # the shared pool, and nesting work on one bounded pool can deadlock (see
    # fli.search.dates). The rate limiter still caps the combined rate.
    priced: dict[str, dict[_Key, float]] = {name: {} for name in variants}
    failed: set[str] = set()
    with ThreadPoolExecutor(max_workers=max(1, min(len(jobs), MAX_PARALLEL_PAGES))) as pool:
        for name, found in pool.map(run, jobs):
            if found is None:
                failed.add(name)
            else:
                priced[name].update(found)
    if failed:
        logger.info("Fare details incomplete; some re-priced pages failed: %s", sorted(failed))

    details = []
    for itinerary in results:
        key = itinerary_key(itinerary)
        price = itinerary_price(itinerary)

        price_without_basic = priced["no_basic"].get(key) if "no_basic" in priced else None
        upgrade = _difference(price_without_basic, price)
        if filters.exclude_basic_economy:
            # The caller already excluded basic fares, so none of these is one.
            basic: bool | None = False
        else:
            basic = None if upgrade is None else upgrade > _EPSILON

        checked_fee = None
        if "checked_bag" in priced:
            checked_fee = _difference(priced["checked_bag"].get(key), price)

        carry_on_fee = None
        carry_on_requires_upgrade = None
        if _includes_carry_on(itinerary) is False and "carry_on" in priced:
            carry_on_cost = _difference(priced["carry_on"].get(key), price)
            # Only judged against the next fare up: without it a carry-on
            # price cannot say whether it bought a bag or a better fare, and
            # guessing produced contradictory answers for the same airline.
            if carry_on_cost is not None and upgrade is not None and upgrade > _EPSILON:
                if carry_on_cost >= upgrade - _upgrade_tolerance(upgrade):
                    # Google had to move to a fare that allows one.
                    carry_on_requires_upgrade = True
                else:
                    # Cheaper than the upgrade: sold on its own.
                    carry_on_requires_upgrade = False
                    carry_on_fee = carry_on_cost

        details.append(
            FareDetails(
                basic_economy=basic,
                price_without_basic=price_without_basic if upgrade is not None else None,
                upgrade_cost=upgrade,
                checked_bag_fee=checked_fee,
                carry_on_fee=carry_on_fee,
                carry_on_requires_upgrade=carry_on_requires_upgrade,
            )
        )
    return details


def parse_baggage_policies(payload: Any) -> dict[str, str]:
    """Map each airline on the page to its own baggage-policy page.

    ``ds:1[11]`` lists ``[iata, name, url]`` for the carriers in the results
    — the "bag fees" links Google shows. Malformed entries are skipped.
    """
    entries = payload[11] if isinstance(payload, list) and len(payload) > 11 else None
    policies: dict[str, str] = {}
    for entry in entries if isinstance(entries, list) else []:
        if (
            isinstance(entry, list)
            and len(entry) >= 3
            and isinstance(entry[0], str)
            and isinstance(entry[2], str)
            and entry[2].startswith("https://")
        ):
            policies.setdefault(entry[0], entry[2])
    return policies
