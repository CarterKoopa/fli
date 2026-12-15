"""Flight Search MCP Server.

This module provides an MCP (Model Context Protocol) server for flight search
functionality, enabling AI assistants to search for flights and find cheapest
travel dates.
"""

import json
import logging
import os
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

from fastmcp import FastMCP
from mcp.types import Icon
from pydantic import BaseModel, Field, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict
from starlette.requests import Request
from starlette.responses import JSONResponse

from fli.core import (
    build_date_search_segments,
    build_flight_segments,
    build_time_restrictions,
    classify_error,
    format_validation_error,
    google_flights_url,
    parse_airlines,
    parse_alliances,
    parse_cabin_class,
    parse_currency,
    parse_emissions,
    parse_max_stops,
    parse_sort_by,
    resolve_airport,
    resolve_airports,
    search_airports,
)
from fli.core.parsers import ParseError
from fli.models import (
    Airline,
    Airport,
    BagsFilter,
    DateSearchFilters,
    ExplorePlace,
    ExploreRegion,
    ExploreSearchFilters,
    FlightSearchFilters,
    PassengerInfo,
    PriceLimit,
    SortBy,
    TripType,
    display_name,
)
from fli.models.google_flights.explore import KG_MID_PREFIXES
from fli.search import SearchDates, SearchExplore, SearchFlights
from fli.search._tfs import has_client_side_filters
from fli.search.dates import MAX_DATES_PER_SEARCH
from fli.search.exceptions import SearchParseError, SearchRejectedError
from fli.search.fares import fetch_fare_details, itinerary_price
from fli.search.flights import SPARSE_PASSENGER_MIX_WARNING

logger = logging.getLogger(__name__)


class FlightSearchConfig(BaseSettings):
    """Optional configuration for the Flight Search MCP server."""

    model_config = SettingsConfigDict(env_prefix="FLI_MCP_")

    default_passengers: int = Field(
        1,
        ge=1,
        description="Default number of adult passengers to include in searches.",
    )
    default_currency: str = Field(
        "USD",
        min_length=3,
        max_length=3,
        description="Fallback currency code when Google does not expose one in results.",
    )
    default_cabin_class: str = Field(
        "ECONOMY",
        description="Default cabin class used when none is provided.",
    )
    default_sort_by: str = Field(
        "CHEAPEST",
        description="Default sorting strategy for flight results.",
    )
    default_departure_window: str | None = Field(
        None,
        description="Optional default departure window in 'HH-HH' 24-hour format.",
    )
    max_results: int | None = Field(
        None,
        gt=0,
        description="Optional maximum number of results returned by each tool.",
    )


CONFIG = FlightSearchConfig()
CONFIG_SCHEMA = FlightSearchConfig.model_json_schema()


mcp = FastMCP(
    "Flight Search MCP Server",
    icons=[
        Icon(
            src="data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCAxMDAgMTAwIj48dGV4dCB5PSIuOWVtIiBmb250LXNpemU9IjkwIj7inIjvuI88L3RleHQ+PC9zdmc+",
            mimeType="image/svg+xml",
        )
    ],
)


@mcp.custom_route("/health", methods=["GET"])
async def health_check(_request: Request) -> JSONResponse:
    """Liveness probe for container healthchecks (see ``docker-compose.yml``).

    Deliberately does not call Google Flights: an upstream outage should not
    make the orchestrator restart an otherwise healthy server.
    """
    return JSONResponse({"status": "ok"})


# =============================================================================
# Request/Response Models
# =============================================================================

# Filters the API surface still accepts but the current transport cannot
# honour (see "Search transport" in README.md). Spelled out in every
# parameter description because an LLM caller reads the tool schema, not the
# README.
_IGNORED_BY_TRANSPORT = "Currently ignored by the search-page transport (logged as a warning)."

_EXCLUDE_BASIC_DESCRIPTION = (
    "Exclude basic economy fares: each flight is priced at its cheapest non-basic fare."
)
_CHECKED_BAGS_DESCRIPTION = (
    "Checked bags whose fees to include in the price (0-2). Google prices at most "
    "one checked bag, so 2 is priced as 1."
)
_CARRY_ON_DESCRIPTION = (
    "Include a carry-on bag's fee in the price (a fare that does not allow one is "
    "priced at the cheapest fare that does)."
)
_SEPARATE_TICKETS_DESCRIPTION = (
    "Round trips only: also price each direction as its own one-way ticket and add "
    "the cheapest pairings of the two (any airlines, e.g. Southwest out and Delta "
    "back), labeled separate_tickets with each ticket's own price, booking link "
    "and fare details. Google's round-trip search only sometimes offers such "
    "pairings. Costs 2 more page fetches (plus their fare re-pricing)."
)
# Cheapest one-way options kept per direction, and pairings of them returned.
_SEPARATE_TICKET_LEGS = 5
_SEPARATE_TICKET_PAIRS = 8

_MAX_RESULTS_DESCRIPTION = (
    "Return at most this many itineraries (best first). Fewer results also means "
    "fewer pages to re-price for fare_details."
)
_COMPACT_DESCRIPTION = (
    "Return each itinerary as one summary line per direction plus price, fare, bags "
    "and booking_url, instead of full leg detail. Default: automatic - full detail "
    "unless the response would exceed ~60 KB (large round trips), then compact."
)
# Above this many characters of JSON, an automatic-mode response switches to
# the compact form: a top_n=10 round trip measured 125-158 KB in full,
# beyond what an MCP client will pass on to the model.
_COMPACT_THRESHOLD = 60_000

_FARE_DETAILS_DESCRIPTION = (
    "Also report, per flight, whether its price is a basic-economy fare, what the "
    "next fare up costs, and what a checked bag (and a carry-on, when the fare "
    "has none) adds on these dates - details Google otherwise shows only after a "
    "flight is picked. Works by re-running the search with Google's own fare and "
    "bag filters, so it costs up to 4x the page fetches (a round trip: up to "
    "4 x (1 + top_n)). Set false for a faster, price-only search."
)


class FlightSearchParams(BaseModel):
    """Parameters for searching flights on a specific date."""

    origin: str = Field(
        description="Departure airport IATA code(s), comma-separated for multiple (e.g., 'JFK,LGA')"
    )
    destination: str = Field(
        description="Arrival airport IATA code(s), comma-separated for multiple (e.g., 'LHR,CDG')"
    )
    departure_date: str = Field(description="Outbound travel date in YYYY-MM-DD format")
    return_date: str | None = Field(
        None, description="Return date in YYYY-MM-DD format (omit for one-way)"
    )
    departure_window: str | None = Field(
        None, description="Preferred departure time window in 'HH-HH' 24h format (e.g., '6-20')"
    )
    airlines: list[str] | None = Field(
        None, description="Filter by airline IATA codes (e.g., ['BA', 'AA'])"
    )
    cabin_class: str = Field(
        CONFIG.default_cabin_class,
        description="Cabin class: ECONOMY, PREMIUM_ECONOMY, BUSINESS, or FIRST",
    )
    max_stops: str = Field(
        "ANY", description="Maximum stops: ANY, NON_STOP, ONE_STOP, or TWO_PLUS_STOPS"
    )
    sort_by: str = Field(
        CONFIG.default_sort_by,
        description="Sort results by: CHEAPEST, DURATION, DEPARTURE_TIME, or ARRIVAL_TIME",
    )
    passengers: int = Field(
        CONFIG.default_passengers,
        ge=1,
        description="Number of adult passengers",
    )
    children: int = Field(0, ge=0, description="Number of children (ages 2-11)")
    infants_in_seat: int = Field(
        0, ge=0, description="Number of infants (under 2) occupying their own seat"
    )
    infants_on_lap: int = Field(0, ge=0, description="Number of lap infants (under 2, no seat)")
    exclude_basic_economy: bool = Field(
        False,
        description=_EXCLUDE_BASIC_DESCRIPTION,
    )
    emissions: str = Field(
        "ALL",
        description=f"Filter by emissions level: ALL or LESS. {_IGNORED_BY_TRANSPORT}",
    )
    checked_bags: int = Field(
        0,
        ge=0,
        le=2,
        description=_CHECKED_BAGS_DESCRIPTION,
    )
    carry_on: bool = Field(
        False,
        description=_CARRY_ON_DESCRIPTION,
    )
    fare_details: bool = Field(True, description=_FARE_DETAILS_DESCRIPTION)
    separate_tickets: bool = Field(False, description=_SEPARATE_TICKETS_DESCRIPTION)
    max_results: int | None = Field(None, ge=1, le=200, description=_MAX_RESULTS_DESCRIPTION)
    compact: bool | None = Field(None, description=_COMPACT_DESCRIPTION)
    show_all_results: bool = Field(
        True, description="Return all available results instead of curated ~30"
    )
    currency: str | None = Field(
        None,
        description=(
            "ISO 4217 currency code (e.g. 'USD', 'EUR', 'GBP') to bill prices in. "
            "When omitted, Google picks based on locale (usually USD)."
        ),
    )
    language: str | None = Field(
        None,
        description="Optional BCP-47 language code (e.g. 'en-GB') passed to Google as `hl`.",
    )
    country: str | None = Field(
        None,
        description=(
            "Optional ISO 3166-1 alpha-2 country code (e.g. 'GB') for Google's `gl` param."
        ),
    )
    exclude_airlines: list[str] | None = Field(
        None,
        description="Airline IATA codes to EXCLUDE from results (e.g. ['DL', 'B6']).",
    )
    alliance: list[str] | None = Field(
        None,
        description=("Restrict to one or more alliances: 'ONEWORLD', 'SKYTEAM', 'STAR_ALLIANCE'."),
    )
    exclude_alliance: list[str] | None = Field(
        None,
        description="Alliance names to EXCLUDE from results.",
    )
    min_layover: int | None = Field(
        None,
        ge=1,
        description="Minimum layover duration in minutes (multi-stop trips only).",
    )
    max_layover: int | None = Field(
        None,
        ge=1,
        description="Maximum layover duration in minutes (multi-stop trips only).",
    )
    top_n: int = Field(
        5,
        description=(
            "Round-trip only: number of outbound options to expand into return-flight "
            "combinations. Cost is `1 + top_n` page fetches (one outbound search plus one "
            "per expanded candidate). The default sort expands only the cheapest `top_n` "
            "outbounds, which are often all the same airline — raise top_n (max 10) to see "
            "more carriers on a round trip, at the cost of more requests. Ignored for "
            "one-way searches."
        ),
    )


class DateSearchParams(BaseModel):
    """Parameters for finding the cheapest travel dates within a range."""

    origin: str = Field(
        description="Departure airport IATA code(s), comma-separated for multiple (e.g., 'JFK,LGA')"
    )
    destination: str = Field(
        description="Arrival airport IATA code(s), comma-separated for multiple (e.g., 'LHR,CDG')"
    )
    start_date: str = Field(description="Start of date range in YYYY-MM-DD format")
    end_date: str = Field(
        description=(
            "End of date range in YYYY-MM-DD format. A range may span at most "
            f"{MAX_DATES_PER_SEARCH} dates; each date costs its own page fetch."
        )
    )
    trip_duration: int = Field(
        3, ge=1, description="Trip duration in days (for round-trip searches)"
    )
    is_round_trip: bool = Field(False, description="Search for round-trip flights")
    airlines: list[str] | None = Field(
        None, description="Filter by airline IATA codes (e.g., ['BA', 'AA'])"
    )
    cabin_class: str = Field(
        CONFIG.default_cabin_class,
        description="Cabin class: ECONOMY, PREMIUM_ECONOMY, BUSINESS, or FIRST",
    )
    max_stops: str = Field(
        "ANY", description="Maximum stops: ANY, NON_STOP, ONE_STOP, or TWO_PLUS_STOPS"
    )
    departure_window: str | None = Field(
        None, description="Preferred departure time window in 'HH-HH' 24h format (e.g., '6-20')"
    )
    sort_by_price: bool = Field(False, description="Sort results by price (lowest first)")
    passengers: int = Field(
        CONFIG.default_passengers,
        ge=1,
        description="Number of adult passengers",
    )
    children: int = Field(0, ge=0, description="Number of children (ages 2-11)")
    infants_in_seat: int = Field(
        0, ge=0, description="Number of infants (under 2) occupying their own seat"
    )
    infants_on_lap: int = Field(0, ge=0, description="Number of lap infants (under 2, no seat)")
    currency: str | None = Field(
        None,
        description=(
            "ISO 4217 currency code (e.g. 'USD', 'EUR', 'GBP') to bill prices in. "
            "When omitted, Google picks based on locale (usually USD)."
        ),
    )
    language: str | None = Field(
        None,
        description="Optional BCP-47 language code (e.g. 'en-GB') passed to Google as `hl`.",
    )
    country: str | None = Field(
        None,
        description=(
            "Optional ISO 3166-1 alpha-2 country code (e.g. 'GB') for Google's `gl` param."
        ),
    )
    exclude_airlines: list[str] | None = Field(
        None,
        description="Airline IATA codes to EXCLUDE from results.",
    )
    alliance: list[str] | None = Field(
        None,
        description="Restrict to alliances: 'ONEWORLD', 'SKYTEAM', 'STAR_ALLIANCE'.",
    )
    exclude_alliance: list[str] | None = Field(
        None,
        description="Alliance names to EXCLUDE from results.",
    )
    min_layover: int | None = Field(
        None,
        ge=1,
        description="Minimum layover duration in minutes (multi-stop trips only).",
    )
    max_layover: int | None = Field(
        None,
        ge=1,
        description="Maximum layover duration in minutes (multi-stop trips only).",
    )


class ExploreSearchParams(BaseModel):
    """Parameters for exploring destinations from an origin (flexible destination)."""

    origin: str = Field(
        description=(
            "Departure airport IATA code (e.g., 'JFK'), or a Google knowledge-graph "
            "mid for a city (e.g., '/m/04jpl' for London)."
        )
    )
    destination: str = Field(
        "ANYWHERE",
        description=(
            "Where to explore: ANYWHERE, EUROPE, SOUTHERN_EUROPE, ASIA, AFRICA, "
            "NORTH_AMERICA, SOUTH_AMERICA, OCEANIA, or a knowledge-graph mid for a "
            "region or country (e.g., '/m/07ssc' for the UK). Airports and cities "
            "are not supported; use search_flights for a specific destination."
        ),
    )
    departure_date: str = Field(description="Departure date in YYYY-MM-DD format (required)")
    round_trip: bool = Field(
        False,
        description=(
            "Price round trips instead of one-ways. Requires a fixed trip length: set "
            "trip_min_nights (and trip_max_nights, if given) to the same value."
        ),
    )
    trip_min_nights: int | None = Field(
        None, ge=0, le=23, description="Trip length in nights (round trips must pin one value)"
    )
    trip_max_nights: int | None = Field(
        None, ge=0, le=23, description="Must equal trip_min_nights for round trips"
    )
    max_price: int | None = Field(None, gt=0, description="Maximum price cap for fares")
    cabin_class: str = Field(
        CONFIG.default_cabin_class,
        description="Cabin class: ECONOMY, PREMIUM_ECONOMY, BUSINESS, or FIRST",
    )
    max_stops: str = Field(
        "ANY", description="Maximum stops: ANY, NON_STOP, ONE_STOP, or TWO_PLUS_STOPS"
    )
    airlines: list[str] | None = Field(
        None, description="Filter by airline IATA codes (e.g., ['BA', 'AA'])"
    )
    exclude_airlines: list[str] | None = Field(
        None, description="Airline IATA codes to EXCLUDE from results."
    )
    alliance: list[str] | None = Field(
        None, description="Restrict to alliances: 'ONEWORLD', 'SKYTEAM', 'STAR_ALLIANCE'."
    )
    exclude_alliance: list[str] | None = Field(
        None, description="Alliance names to EXCLUDE from results."
    )
    max_flight_duration: int | None = Field(
        None, gt=0, description="Maximum flight duration in minutes"
    )
    passengers: int = Field(
        CONFIG.default_passengers, ge=1, description="Number of adult passengers"
    )
    currency: str | None = Field(
        None,
        description=(
            "ISO 4217 currency code (e.g. 'USD', 'EUR', 'GBP') to bill prices in. "
            "When omitted, Google picks based on locale (usually USD)."
        ),
    )
    language: str | None = Field(
        None,
        description="Optional BCP-47 language code (e.g. 'en-GB') passed to Google as `hl`.",
    )
    country: str | None = Field(
        None,
        description=(
            "Optional ISO 3166-1 alpha-2 country code (e.g. 'GB') for Google's `gl` param."
        ),
    )
    sort_by_price: bool = Field(True, description="Sort destinations by price (lowest first)")
    limit: int | None = Field(None, gt=0, description="Maximum number of destinations to return")


# =============================================================================
# Result Serialization
# =============================================================================


def _airline_code(airline: Any) -> str:
    return getattr(airline, "name", str(airline)).lstrip("_")


def _iata(airport: Any) -> str:
    """Return the bare IATA code from an ``Airport`` enum or plain string."""
    return getattr(airport, "name", str(airport)).lstrip("_")


def _google_flights_url(
    origins: list[Airport],
    destinations: list[Airport],
    departure_date: str,
    return_date: str | None,
    currency: str | None,
    language: str | None,
    country: str | None,
) -> str:
    """Build a shareable Google Flights deep link for the search.

    Thin wrapper over :func:`fli.core.google_flights_url` that takes the
    resolved airport lists used internally; the first airport of each side is
    used when multiple are given, keeping the query unambiguous for Google's
    parser.
    """
    return google_flights_url(
        _iata(origins[0]),
        _iata(destinations[0]),
        departure_date,
        return_date,
        currency=currency,
        language=language,
        country=country,
    )


def _serialize_booking_option(option: Any) -> dict[str, Any]:
    """Serialize a single bookable fare to a clean dictionary."""
    out: dict[str, Any] = {}
    for key in (
        "vendor_name",
        "vendor_code",
        "fare_name",
        "currency",
        "booking_url",
        "google_click_url",
    ):
        value = getattr(option, key, None)
        if value not in (None, ""):
            out[key] = value
    if getattr(option, "price", None) is not None:
        out["price"] = option.price
    if getattr(option, "is_airline_direct", False):
        out["is_airline_direct"] = True
    return out


def _flight_legs(flight: Any) -> list[Any]:
    """Flatten a result (or round-trip/multi-city tuple) into its legs."""
    if isinstance(flight, tuple):
        return [leg for segment in flight for leg in segment.legs]
    return list(flight.legs)


def _leg_identifiers(leg: Any) -> set[str]:
    """Return the accepted identifier spellings for a leg ('178' and 'BA178')."""
    number = str(leg.flight_number).upper().replace(" ", "")
    code = _airline_code(leg.airline).upper()
    # Strip a leading airline-code prefix if the flight_number already carries
    # it (e.g. "BA178" -> "178") so the bare and prefixed forms are always both
    # valid and we never produce a double-prefixed token ("BABA178").
    bare = number[len(code) :] if code and number.startswith(code) else number
    return {bare, f"{code}{bare}"}


def _match_flight(flights: list[Any], flight_numbers: list[str] | None) -> Any | None:
    """Pick the result matching ``flight_numbers`` (order-sensitive).

    Each entry is matched against either the bare flight number ('178') or
    the airline-prefixed form ('BA178'), case-insensitively. When no flight
    numbers are supplied the first result is returned (the top/cheapest row
    under the default sort).
    """
    if not flight_numbers:
        return flights[0] if flights else None
    want = [fn.upper().replace(" ", "") for fn in flight_numbers]
    for flight in flights:
        legs = _flight_legs(flight)
        if len(legs) != len(want):
            continue
        if all(token in _leg_identifiers(leg) for token, leg in zip(want, legs, strict=True)):
            return flight
    return None


def _flight_idents(flight: Any) -> list[str]:
    """Human-readable airline+number labels for each leg of a result."""
    return [f"{_airline_code(leg.airline)}{leg.flight_number}" for leg in _flight_legs(flight)]


def _plain_name(value: Any) -> Any:
    """Return an airport/airline's display name without the internal `` (CODE)`` suffix.

    Legs are duck-typed here (tests and callers may pass plain strings), so
    anything that is not an ``Airport``/``Airline`` member passes through as is.
    """
    return display_name(value) if isinstance(value, Airport | Airline) else value


def _serialize_flight_leg(leg: Any) -> dict[str, Any]:
    """Serialize a single flight leg to a dictionary."""
    out: dict[str, Any] = {
        "departure_airport": _plain_name(leg.departure_airport),
        "arrival_airport": _plain_name(leg.arrival_airport),
        "departure_time": leg.departure_datetime,
        "arrival_time": leg.arrival_datetime,
        "duration": leg.duration,
        "airline": _plain_name(leg.airline),
        "airline_code": _airline_code(leg.airline),
        "flight_number": leg.flight_number,
    }
    if getattr(leg, "departure_airport_name", None):
        out["departure_airport_name"] = leg.departure_airport_name
    if getattr(leg, "arrival_airport_name", None):
        out["arrival_airport_name"] = leg.arrival_airport_name
    if getattr(leg, "operating_airline", None):
        out["operating_airline"] = _airline_code(leg.operating_airline)
    if getattr(leg, "aircraft", None):
        out["aircraft"] = leg.aircraft
    if getattr(leg, "legroom", None):
        out["legroom"] = leg.legroom
    cabin_name = getattr(getattr(leg, "cabin", None), "name", None)
    if isinstance(cabin_name, str):
        # Report the SeatType member name (ECONOMY / BUSINESS / ...) so it
        # matches the `cabin_class` tool parameter rather than Google's
        # numeric code.
        out["cabin"] = cabin_name
    if getattr(leg, "overnight", False):
        out["overnight"] = True
    amenities = getattr(leg, "amenities", None)
    if amenities is not None:
        a = amenities.model_dump(exclude_none=True)
        if a:
            out["amenities"] = a
    return out


def _serialize_layover(layover: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "airport": _airline_code(layover.airport),
        "duration": layover.duration,
    }
    if layover.overnight:
        out["overnight"] = True
    if layover.change_of_airport:
        out["change_of_airport"] = True
    return out


def _flight_extras(flight: Any) -> dict[str, Any]:
    """Surface optional rich fields when populated by the parser.

    Emissions fields (``co2_emissions_g`` etc.) are deliberately omitted:
    raw CO₂ numbers are not part of the tool's response shape. Note the
    ``emissions`` filter itself is currently ignored by the search-page
    transport too — it has no ``tfs`` field — and the search logs a warning
    naming it. See "Search transport" in README.md.
    """
    out: dict[str, Any] = {}
    for src, key in (
        ("primary_airline_name", "primary_airline_name"),
        ("self_transfer", "self_transfer"),
        ("mixed_cabin", "mixed_cabin"),
    ):
        v = getattr(flight, src, None)
        if v is not None and v != "":
            out[key] = v
    primary = getattr(flight, "primary_airline", None)
    if primary is not None:
        out["primary_airline"] = _airline_code(primary)
    layovers = getattr(flight, "layovers", None)
    if layovers:
        out["layovers"] = [_serialize_layover(lo) for lo in layovers]
    checked = getattr(flight, "checked_bags_included", None)
    carry_on = getattr(flight, "carry_on_bags_included", None)
    if checked is not None or carry_on is not None:
        out["bags_included"] = {"carry_on": carry_on, "checked": checked}
    return out


# Carriers that sell no through-tickets with other airlines, so a round trip
# pairing one of them with any other airline is two separate tickets. Kept to
# low-cost carriers whose model is exactly that (it changes rarely); a fuller
# alliance/interline table would go stale, and Google exposes no such flag in
# the page rows.
_NO_INTERLINE_CARRIERS = frozenset(
    {"WN", "F9", "NK", "G4", "SY", "MX", "XP", "FR", "U2", "W6", "TR", "AK", "5J"}
)

_SEPARATE_TICKETS_NOTE = (
    "Itineraries with separate_tickets are two one-way tickets on different airlines: "
    "each airline charges its own bag fee, and if a delay makes you miss the second "
    "flight neither airline has to rebook you."
)


def _carriers(flight: Any) -> set[str]:
    return {_airline_code(leg.airline) for leg in flight.legs}


def _ticketing(outbound: Any, return_flight: Any) -> dict[str, Any]:
    """Label a round-trip pairing that is not one airline's ticket.

    ``mixed_airlines`` is a plain fact: the two directions share no marketing
    carrier. ``separate_tickets`` is only claimed when it must be so — one side
    flies a carrier that does not interline (Southwest, the low-cost
    carriers), or Google flagged a self-transfer — since allied airlines can
    sell one ticket across both directions.
    """
    out_carriers, back_carriers = _carriers(outbound), _carriers(return_flight)
    mixed = not (out_carriers & back_carriers)
    self_transfer = bool(outbound.self_transfer or return_flight.self_transfer)
    labels: dict[str, Any] = {}
    if mixed:
        labels["mixed_airlines"] = True
    if self_transfer or (mixed and (out_carriers | back_carriers) & _NO_INTERLINE_CARRIERS):
        labels["separate_tickets"] = True
    return labels


def _direction_summary(flight: Any) -> str:
    """One line per direction: flights, airports, times, duration, stops."""
    first, last = flight.legs[0], flight.legs[-1]
    numbers = "+".join(f"{_airline_code(leg.airline)}{leg.flight_number}" for leg in flight.legs)
    departs = first.departure_datetime
    arrives = last.arrival_datetime
    days = (arrives.date() - departs.date()).days
    hours, minutes = divmod(flight.duration, 60)
    stops = (
        "nonstop"
        if flight.stops == 0
        else f"{flight.stops} stop{'s' if flight.stops > 1 else ''} via "
        + ",".join(_iata(leg.arrival_airport) for leg in flight.legs[:-1])
    )
    return (
        f"{numbers} {_iata(first.departure_airport)} {departs:%a %b %d %H:%M} -> "
        f"{_iata(last.arrival_airport)} {arrives:%H:%M}{f' (+{days})' if days else ''}"
        f" | {hours}h{minutes:02d} | {stops}"
    )


def _one_way_filters(filters: FlightSearchFilters, index: int) -> FlightSearchFilters:
    """Copy ``filters`` as a one-way search for direction ``index`` alone."""
    one_way = deepcopy(filters)
    segment = deepcopy(filters.flight_segments[index])
    segment.selected_flight = None
    one_way.trip_type = TripType.ONE_WAY
    one_way.flight_segments = [segment]
    return one_way


def _sum_known(*values: float | None) -> float | None:
    return None if any(v is None for v in values) else float(sum(values))


def _separate_ticket_pairings(
    filters: FlightSearchFilters,
    params: FlightSearchParams,
    currency: str | None,
    round_trips: list[Any] | None = None,
) -> list[tuple[tuple[Any, Any], dict[str, Any]]]:
    """Pair the cheapest one-way tickets each way into round trips.

    Google's round-trip board only sometimes offers pairings across airlines
    ("separate tickets"), so this builds them directly: the cheapest
    :data:`_SEPARATE_TICKET_LEGS` one-ways per direction, paired, and the
    :data:`_SEPARATE_TICKET_PAIRS` cheapest pairings kept. Each is priced as
    the sum of its two tickets and carries both tickets' booking links and
    fare details, since they are bought - and checked in - separately. A
    direction that fails to load means no pairings, never a failed search.
    """
    directions = []
    for index in (0, 1):
        one_way = _one_way_filters(filters, index)
        client = SearchFlights()
        try:
            found = client.search(
                one_way, currency=currency, language=params.language, country=params.country
            )
        except Exception as exc:  # noqa: BLE001 - an optional extra must not sink the search
            logger.warning("Could not price one-way tickets for separate pairings: %s", exc)
            return []
        found = sorted((f for f in found or [] if f.price is not None), key=lambda f: f.price)
        # The cheapest flight per airline, not the cheapest flights overall:
        # those are usually one carrier, whose own round trip already covers
        # them, while the point here is pairings across airlines.
        by_airline: dict[frozenset[str], Any] = {}
        for flight in found:
            by_airline.setdefault(frozenset(_carriers(flight)), flight)
        found = list(by_airline.values())[:_SEPARATE_TICKET_LEGS]
        fares = (
            fetch_fare_details(
                one_way,
                found,
                search_factory=SearchFlights,
                currency=currency,
                language=params.language,
                country=params.country,
            )
            if params.fare_details
            else [None] * len(found)
        )
        directions.append(
            [
                (
                    flight,
                    fare,
                    client.build_flight_booking_url(
                        flight,
                        currency=params.currency,
                        language=params.language,
                        country=params.country,
                        seat_type=filters.seat_type,
                        passenger_info=filters.passenger_info,
                    ),
                )
                for flight, fare in zip(found, fares, strict=True)
            ]
        )

    # Cheapest round-trip ticket per (outbound airlines, return airlines): a
    # same-airline pair of one-ways it already beats adds nothing.
    best_ticket: dict[tuple[frozenset[str], frozenset[str]], float] = {}
    for itinerary in round_trips or []:
        price = itinerary_price(itinerary)
        if isinstance(itinerary, tuple) and len(itinerary) == 2 and price is not None:
            key = (frozenset(_carriers(itinerary[0])), frozenset(_carriers(itinerary[1])))
            best_ticket[key] = min(price, best_ticket.get(key, price))

    def redundant(out: Any, back: Any) -> bool:
        key = (frozenset(_carriers(out)), frozenset(_carriers(back)))
        return key in best_ticket and best_ticket[key] <= out.price + back.price

    pairs = sorted(
        (
            (out, back)
            for out in directions[0]
            for back in directions[1]
            if not redundant(out[0], back[0])
        ),
        key=lambda pair: pair[0][0].price + pair[1][0].price,
    )[:_SEPARATE_TICKET_PAIRS]

    results = []
    for (outbound, out_fare, out_url), (back, back_fare, back_url) in pairs:
        tickets = []
        for flight, fare, url in ((outbound, out_fare, out_url), (back, back_fare, back_url)):
            ticket: dict[str, Any] = {
                "price": flight.price,
                "flights": [
                    f"{_airline_code(leg.airline)}{leg.flight_number}" for leg in flight.legs
                ],
                "booking_url": url,
            }
            extras = _flight_extras(flight)
            if "bags_included" in extras:
                ticket["bags_included"] = extras["bags_included"]
            fare_fields = fare.model_dump(exclude_none=True) if fare is not None else {}
            if fare_fields:
                ticket["fare"] = fare_fields
            tickets.append(ticket)

        full: dict[str, Any] = {
            "price": outbound.price + back.price,
            "currency": outbound.currency or back.currency or CONFIG.default_currency,
            "legs": [_serialize_flight_leg(leg) for leg in (*outbound.legs, *back.legs)],
            "separate_tickets": True,
            "tickets": tickets,
        }
        if not (_carriers(outbound) & _carriers(back)):
            full["mixed_airlines"] = True
        if out_fare is not None and back_fare is not None:
            # Totals only where both tickets' figure is known.
            summary = {
                "upgrade_cost": _sum_known(out_fare.upgrade_cost, back_fare.upgrade_cost),
                "checked_bag_fee": _sum_known(out_fare.checked_bag_fee, back_fare.checked_bag_fee),
            }
            if out_fare.basic_economy or back_fare.basic_economy:
                summary["basic_economy"] = True
            elif out_fare.basic_economy is False and back_fare.basic_economy is False:
                summary["basic_economy"] = False
            summary = {k: v for k, v in summary.items() if v is not None}
            if summary:
                full["fare"] = summary
        results.append(((outbound, back), full))
    return results


def _compact_flight_result(flight: Any, full: dict[str, Any]) -> dict[str, Any]:
    """Shrink a result to one summary line per direction plus the decision fields."""
    segments = list(flight) if isinstance(flight, tuple) else [flight]
    out: dict[str, Any] = {"price": full["price"], "currency": full["currency"]}
    out["outbound"] = _direction_summary(segments[0])
    if len(segments) > 1:
        out["return"] = _direction_summary(segments[-1])
    for key in (
        "bags_included",
        "fare",
        "mixed_airlines",
        "separate_tickets",
        "tickets",
        "booking_url",
    ):
        if key in full:
            out[key] = full[key]
    return out


def _serialize_flight_result(
    flight: Any,
    is_round_trip: bool = False,
    *,
    booking_url: str | None = None,
) -> dict[str, Any]:
    """Serialize a flight result (or round-trip/multi-city tuple) to a dictionary."""
    if not isinstance(flight, tuple):
        out = {
            "price": flight.price,
            "currency": flight.currency or CONFIG.default_currency,
            "legs": [_serialize_flight_leg(leg) for leg in flight.legs],
        }
        out.update(_flight_extras(flight))
        if booking_url:
            out["booking_url"] = booking_url
        return out

    segments = list(flight)

    if len(segments) == 2 and is_round_trip:
        # The return row is priced as this exact pairing's round-trip total;
        # the outbound row only says what its cheapest pairing costs.
        outbound, return_flight = segments
        out = {
            "price": itinerary_price(flight),
            "currency": return_flight.currency or outbound.currency or CONFIG.default_currency,
            "legs": [
                *[_serialize_flight_leg(leg) for leg in outbound.legs],
                *[_serialize_flight_leg(leg) for leg in return_flight.legs],
            ],
        }
        out.update(_flight_extras(outbound))
        return_extras = _flight_extras(return_flight)
        if return_extras:
            out["return_flight"] = return_extras
        out.update(_ticketing(outbound, return_flight))
        if booking_url:
            out["booking_url"] = booking_url
        return out

    # Multi-city (3+ legs) or 2-leg non-round-trip: combined price on the
    # final leg (matches Google Flights pricing and the CLI display logic).
    price_segment = segments[-1] if len(segments) > 2 else segments[0]
    out = {
        "price": price_segment.price,
        "currency": price_segment.currency or CONFIG.default_currency,
        "legs": [_serialize_flight_leg(leg) for segment in segments for leg in segment.legs],
    }
    out.update(_flight_extras(price_segment))
    if booking_url:
        out["booking_url"] = booking_url
    return out


_INSIGHTS_SCOPE_NOTE = (
    "Google's price insights cover every flight matching the route, date and airline "
    "filters. This search's price, duration and departure-time filters are applied "
    "afterwards, so the current price and range can be below anything listed in flights."
)


def _days_until(reported: int | None, departure_date: str | None) -> int | None:
    """Google's own count when the panel has one, else counted from today."""
    if reported is not None or not departure_date:
        return reported
    try:
        departure = datetime.strptime(departure_date, "%Y-%m-%d").date()
    except ValueError:
        return None
    return max((departure - datetime.now().date()).days, 0)


def _insights_scope(filters: Any, departure: str | None, return_date: str | None) -> dict[str, Any]:
    """Say exactly which search a price-insights panel describes.

    Google's typical range depends on everything the request carries - trip
    type and length, airlines and alliances, cabin, stops, travellers - so
    two panels for "the same trip" differ whenever any of these do (a
    Delta-only round trip measured $195-570 against $160-360 for all
    airlines). Stating the scope lets the ranges be compared like for like.
    """
    segment = filters.flight_segments[0]
    route = (
        f"{','.join(_iata(a[0]) for a in segment.departure_airport)}->"
        f"{','.join(_iata(a[0]) for a in segment.arrival_airport)}"
    )
    scope: dict[str, Any] = {
        "route": route,
        "trip": "round_trip" if return_date else "one_way",
        "departure_date": departure,
    }
    if return_date:
        scope["return_date"] = return_date
    airlines = [_airline_code(a) for a in (getattr(filters, "airlines", None) or [])]
    excluded = [_airline_code(a) for a in (getattr(filters, "airlines_exclude", None) or [])]
    alliances = [a.value for a in (getattr(filters, "alliances", None) or [])]
    if airlines or alliances:
        scope["airlines"] = airlines + alliances
    if excluded:
        scope["excluding_airlines"] = excluded
    scope["cabin"] = filters.seat_type.name
    if filters.stops.name != "ANY":
        scope["max_stops"] = filters.stops.name
    info = filters.passenger_info
    travellers = info.adults + info.children + info.infants_in_seat + info.infants_on_lap
    if travellers > 1:
        scope["travellers"] = travellers
    return scope


def _money(amount: float, currency: str) -> str:
    return f"{currency} {amount:,.0f}"


def _serialize_price_insights(insights: Any, departure_date: str | None = None) -> dict[str, Any]:
    """Shape Google's "Price insights" panel for the tool response.

    ``summary`` restates the panel in one or two sentences, so a caller can
    quote it without re-deriving the wording from the numbers.
    """
    currency = insights.currency or CONFIG.default_currency
    level = insights.price_level.value if insights.price_level is not None else None
    out: dict[str, Any] = {
        "current_price": insights.current_price,
        "price_level": level,
        "typical_range": (
            {"low": insights.typical_low, "high": insights.typical_high}
            if insights.typical_low is not None and insights.typical_high is not None
            else None
        ),
        "currency": currency,
        "days_until_departure": _days_until(insights.days_until_departure, departure_date),
        "history": [
            {"date": point.date.isoformat(), "price": point.price} for point in insights.history
        ],
    }

    parts = []
    if insights.current_price is not None and level is not None:
        sentence = f"{_money(insights.current_price, currency)} is {level} for this search"
        if out["typical_range"]:
            sentence += (
                f" (similar trips usually cost {_money(insights.typical_low, currency)}"
                f"-{_money(insights.typical_high, currency)})"
            )
        parts.append(sentence + ".")
    if insights.history:
        lowest = min(insights.history, key=lambda point: point.price)
        parts.append(
            f"Lowest in the last {len(insights.history)} days: "
            f"{_money(lowest.price, currency)} on {lowest.date.isoformat()}."
        )

    window = insights.booking_window
    if window is not None:
        out["cheapest_time_to_book"] = {
            "start_date": window.start_date.isoformat(),
            "end_date": window.end_date.isoformat(),
            "days_before_departure": (
                [window.days_before_departure_start, window.days_before_departure_end]
                if window.days_before_departure_start is not None
                and window.days_before_departure_end is not None
                else None
            ),
            "average_savings": window.average_savings,
        }
        sentence = (
            "The cheapest time to book is usually "
            f"{window.start_date.isoformat()} to {window.end_date.isoformat()}"
        )
        if window.average_savings is not None:
            sentence += f", when prices average {_money(window.average_savings, currency)} less"
        parts.append(sentence + ".")
    if parts:
        out["summary"] = " ".join(parts)
    return out


def _date_str(value: Any) -> str | None:
    """Coerce a ``DatePrice`` date element (datetime) to ``YYYY-MM-DD``."""
    if value is None:
        return None
    if hasattr(value, "date"):
        return value.date().isoformat()
    return str(value)


def _serialize_date_result(
    date_result: Any,
    origins: list[Airport],
    destinations: list[Airport],
    locale: tuple[str | None, str | None, str | None],
) -> dict[str, Any]:
    """Serialize a date price result, including a deep link for that date."""
    dates = date_result.date
    departure = _date_str(dates[0]) if dates else None
    return_date = _date_str(dates[1]) if dates and len(dates) > 1 else None
    out: dict[str, Any] = {
        "date": departure,
        "price": date_result.price,
        "currency": date_result.currency or CONFIG.default_currency,
        "return_date": return_date,
    }
    level = getattr(date_result, "price_level", None)
    if level is not None:
        out["price_level"] = level.value
    if getattr(date_result, "typical_low", None) is not None:
        out["typical_range"] = {"low": date_result.typical_low, "high": date_result.typical_high}
    if departure:
        out["booking_url"] = _google_flights_url(
            origins, destinations, departure, return_date, *locale
        )
    return out


# =============================================================================
# Search Execution
# =============================================================================


# Shared with the CLI; the private name is kept for backwards compatibility.
_resolve_airports = resolve_airports


def _build_flight_filters(
    params: FlightSearchParams,
) -> tuple[FlightSearchFilters, TripType, list[Airport], list[Airport]]:
    """Translate request params into search filters and resolved airports.

    Shared by :func:`_execute_flight_search` and
    :func:`_execute_booking_options` so both build identical filters from
    the same inputs.
    """
    # Parse inputs using shared utilities (supports comma-separated multi-airport)
    origins = _resolve_airports(params.origin)
    destinations = _resolve_airports(params.destination)
    cabin_class = parse_cabin_class(params.cabin_class)
    max_stops = parse_max_stops(params.max_stops)
    sort_by = parse_sort_by(params.sort_by)
    airlines = parse_airlines(params.airlines)
    airlines_exclude = parse_airlines(params.exclude_airlines)
    alliances = parse_alliances(params.alliance)
    alliances_exclude = parse_alliances(params.exclude_alliance)

    # Build time restrictions
    departure_window = params.departure_window or CONFIG.default_departure_window
    time_restrictions = build_time_restrictions(departure_window) if departure_window else None

    # Build flight segments (pass full lists for multi-airport support)
    segments, trip_type = build_flight_segments(
        origin=origins,
        destination=destinations,
        departure_date=params.departure_date,
        return_date=params.return_date,
        time_restrictions=time_restrictions,
    )

    # Parse new filters
    emissions_filter = parse_emissions(params.emissions)
    bags_filter = None
    if params.checked_bags > 0 or params.carry_on:
        bags_filter = BagsFilter(checked_bags=params.checked_bags, carry_on=params.carry_on)

    layover_restrictions = None
    if params.min_layover is not None or params.max_layover is not None:
        from fli.models import LayoverRestrictions

        layover_restrictions = LayoverRestrictions(
            min_duration=params.min_layover,
            max_duration=params.max_layover,
        )

    filters = FlightSearchFilters(
        trip_type=trip_type,
        passenger_info=PassengerInfo(
            adults=params.passengers,
            children=params.children,
            infants_in_seat=params.infants_in_seat,
            infants_on_lap=params.infants_on_lap,
        ),
        flight_segments=segments,
        stops=max_stops,
        seat_type=cabin_class,
        airlines=airlines,
        airlines_exclude=airlines_exclude,
        alliances=alliances,
        alliances_exclude=alliances_exclude,
        layover_restrictions=layover_restrictions,
        sort_by=sort_by,
        exclude_basic_economy=params.exclude_basic_economy,
        emissions=emissions_filter,
        bags=bags_filter,
        show_all_results=params.show_all_results,
    )
    return filters, trip_type, origins, destinations


def _search_error_message(exc: Exception, prefix: str = "Search failed") -> str:
    """Render a search exception for an MCP response, with actionable hints.

    `SearchParseError` means a page arrived that we could not read, which is
    most often Google's regional consent interstitial. The CLI already points
    at `FLI_SOCS_COOKIE` for that; an MCP caller has no log file to consult, so
    it needs the hint in the response itself.
    """
    if isinstance(exc, SearchParseError):
        return (
            f"{prefix}: {exc} This is usually a transient page variant or a regional "
            "consent interstitial — retry, or check FLI_SOCS_COOKIE if you are in the "
            "EU/EEA."
        )
    # Everything else already carries its own actionable text —
    # `SearchRejectedError` explains its code (the gated header, an invalid
    # request, or Explore's intermittent refusal), and the client's typed
    # errors name the host and what to check.
    return f"{prefix}: {exc}"


def _execute_flight_search(params: FlightSearchParams) -> dict[str, Any]:
    """Execute a flight search and return formatted results."""
    try:
        filters, trip_type, origins, destinations = _build_flight_filters(params)

        # Perform search
        currency = parse_currency(params.currency)
        search_client = SearchFlights()
        flights = search_client.search(
            filters,
            top_n=params.top_n,
            currency=currency,
            language=params.language,
            country=params.country,
        )

        booking_url = _google_flights_url(
            origins,
            destinations,
            params.departure_date,
            params.return_date,
            params.currency,
            params.language,
            params.country,
        )

        if not flights:
            response: dict[str, Any] = {
                "success": True,
                "flights": [],
                "count": 0,
                "trip_type": trip_type.name,
                "booking_url": booking_url,
            }
            # Read the library's own verdict rather than recomputing "empty +
            # children/infants" here: SearchFlights.search already knows
            # whether the empty result traces back to a page Google itself
            # served with zero rows, versus the caller's own airline/price/
            # duration/window filter removing rows Google did inline — that
            # distinction lives in the fetch path, not in params, so it can
            # only be answered correctly once, there.
            if search_client.sparse_passenger_mix:
                response["note"] = SPARSE_PASSENGER_MIX_WARNING
            return response

        # Serialize results; attach per-flight deep-link booking URL.
        is_round_trip = trip_type == TripType.ROUND_TRIP
        flight_results = [
            _serialize_flight_result(
                f,
                is_round_trip,
                booking_url=search_client.build_flight_booking_url(
                    f,
                    currency=params.currency,
                    language=params.language,
                    country=params.country,
                    seat_type=filters.seat_type,
                    passenger_info=filters.passenger_info,
                ),
            )
            for f in flights
        ]

        # Truncate before re-pricing, so fare_details only fetches the pages
        # behind itineraries the caller will actually see.
        limits = [n for n in (params.max_results, CONFIG.max_results) if n]
        if limits:
            flights = flights[: min(limits)]
            flight_results = flight_results[: min(limits)]

        if params.fare_details:
            fares = fetch_fare_details(
                filters,
                flights,
                search_factory=SearchFlights,
                top_n=params.top_n,
                currency=currency,
                language=params.language,
                country=params.country,
            )
            for serialized, fare in zip(flight_results, fares, strict=True):
                fare_fields = fare.model_dump(exclude_none=True)
                if fare_fields:
                    serialized["fare"] = fare_fields

        if is_round_trip and params.separate_tickets:
            merged = list(zip(flights, flight_results, strict=True))
            merged += _separate_ticket_pairings(filters, params, currency, flights)
            if filters.sort_by == SortBy.CHEAPEST:
                merged.sort(key=lambda pair: (pair[1]["price"] is None, pair[1]["price"] or 0.0))
            if limits:
                merged = merged[: min(limits)]
            flights = [itinerary for itinerary, _ in merged]
            flight_results = [serialized for _, serialized in merged]

        response = {
            "success": True,
            "flights": flight_results,
            "count": len(flight_results),
            "trip_type": trip_type.name,
            "booking_url": booking_url,
        }
        notes = []
        if any(f.get("separate_tickets") for f in flight_results):
            notes.append(_SEPARATE_TICKETS_NOTE)
        if search_client.unexpanded_outbounds:
            notes.append(
                f"Return flights for {search_client.unexpanded_outbounds} outbound "
                "option(s) failed to load, so their pairings are missing. Retrying the "
                "search later may fill them in."
            )
        carriers = {
            _airline_code(leg.airline)
            for f in flights
            for segment in (f if isinstance(f, tuple) else (f,))
            for leg in segment.legs
        }
        policies = {
            code: url
            for code, url in (search_client.baggage_policies or {}).items()
            if code in carriers
        }
        if policies:
            response["baggage_policies"] = policies
        if search_client.price_insights is not None:
            insights = _serialize_price_insights(
                search_client.price_insights, params.departure_date
            )
            insights["scope"] = _insights_scope(filters, params.departure_date, params.return_date)
            if has_client_side_filters(filters):
                insights["note"] = _INSIGHTS_SCOPE_NOTE
            response["price_insights"] = insights

        compact = params.compact
        if compact is None:
            compact = len(json.dumps(response, default=str)) > _COMPACT_THRESHOLD
            if compact:
                notes.append(
                    "Shown in compact form (one line per direction) because the full "
                    "response was too large; pass compact=false with a smaller "
                    "max_results for full leg detail."
                )
        if compact:
            response["flights"] = [
                _compact_flight_result(f, full)
                for f, full in zip(flights, flight_results, strict=True)
            ]
            response["compact"] = True
        if notes:
            response["notes"] = notes
        return response

    except ParseError as e:
        return {
            "success": False,
            "error": str(e),
            "flights": [],
            **classify_error(e).as_fields(),
        }
    except ValidationError as e:
        return {
            "success": False,
            "error": format_validation_error(e),
            "flights": [],
            **classify_error(e).as_fields(),
        }
    except Exception as e:
        return {
            "success": False,
            "error": _search_error_message(e),
            "flights": [],
            **classify_error(e).as_fields(),
        }


def _execute_booking_options(
    params: FlightSearchParams, flight_numbers: list[str] | None
) -> dict[str, Any]:
    """Fetch real bookable fares (vendor URLs + prices) for one itinerary.

    Re-runs the search so the client captures a fresh shopping session,
    selects the itinerary identified by ``flight_numbers`` (or the top
    result when omitted), then calls
    :meth:`fli.search.SearchFlights.get_booking_options` and serializes the
    vendor list — each carrying a direct ``booking_url``. ``params.top_n``
    is forwarded to the re-run search so a round-trip itinerary that was
    only discoverable with a raised ``top_n`` (see :func:`search_flights`)
    can still be matched here.
    """
    try:
        filters, trip_type, origins, destinations = _build_flight_filters(params)

        currency = parse_currency(params.currency)
        search_client = SearchFlights()
        flights = search_client.search(
            filters,
            top_n=params.top_n,
            currency=currency,
            language=params.language,
            country=params.country,
        )

        booking_url = _google_flights_url(
            origins,
            destinations,
            params.departure_date,
            params.return_date,
            params.currency,
            params.language,
            params.country,
        )

        if not flights:
            return {"success": True, "options": [], "count": 0, "booking_url": booking_url}

        flight = _match_flight(flights, flight_numbers)
        if (
            flight is None
            and flight_numbers
            and params.top_n < 10
            and len(filters.flight_segments) > 1
        ):
            # A round trip only pairs its top_n cheapest outbounds; the
            # requested itinerary may sit just past them. One wider search
            # before giving up.
            wider = search_client.search(
                filters,
                top_n=10,
                currency=currency,
                language=params.language,
                country=params.country,
            )
            if wider:
                flights = wider
                flight = _match_flight(flights, flight_numbers)
        if flight is None:
            return {
                "success": False,
                "error": (
                    "No flight matched the requested flight_numbers. Pass values "
                    "from a prior search_flights result (e.g. ['BA178'] or ['178'])."
                ),
                "available_flights": [_flight_idents(f) for f in flights[:20]],
                "options": [],
                "booking_url": booking_url,
                # Not an exception — the caller passed flight_numbers that don't
                # match any result from this search. Deterministic and
                # caller-fixable, same bucket as a bad parameter.
                "error_type": "validation_error",
                "retryable": False,
            }

        is_round_trip = trip_type == TripType.ROUND_TRIP
        flight_booking_url = search_client.build_flight_booking_url(
            flight,
            currency=params.currency,
            language=params.language,
            country=params.country,
            seat_type=filters.seat_type,
            passenger_info=filters.passenger_info,
        )
        try:
            options = search_client.get_booking_options(
                flight,
                filters,
                currency=currency,
                language=params.language,
                country=params.country,
            )
        except SearchRejectedError as e:
            # Google still gates the per-seller list (#223), but the matched
            # itinerary, its booking page and its fare details are all
            # available — return those rather than a bare refusal.
            selected = _serialize_flight_result(
                flight, is_round_trip, booking_url=flight_booking_url
            )
            (fare,) = fetch_fare_details(
                filters,
                [flight],
                search_factory=SearchFlights,
                currency=currency,
                language=params.language,
                country=params.country,
            )
            fare_fields = fare.model_dump(exclude_none=True)
            if fare_fields:
                selected["fare"] = fare_fields
            return {
                "success": False,
                "error": str(e),
                "selected_flight": selected,
                "options": [],
                "booking_url": booking_url,
                "note": (
                    "Per-seller fares are unavailable (Google requires a browser-signed "
                    "request for them). selected_flight.booking_url opens this itinerary's "
                    "booking page on Google Flights, where the sellers are listed; "
                    "selected_flight.fare has its basic-economy status, next-fare cost "
                    "and bag fees."
                ),
                **classify_error(e).as_fields(),
            }
        serialized = [_serialize_booking_option(o) for o in options]
        result = {
            "success": True,
            "selected_flight": _serialize_flight_result(
                flight, is_round_trip, booking_url=flight_booking_url
            ),
            "options": serialized,
            "count": len(serialized),
            "booking_url": booking_url,
        }
        if not serialized:
            # Google's GetBookingResults frequently returns no vendors without a
            # browser-minted session token that fli does not reproduce server-side.
            # The per-flight deep link in selected_flight.booking_url opens the
            # specific itinerary's booking page directly.
            result["note"] = (
                "Google returned no per-vendor booking fares for this itinerary. "
                "Use selected_flight.booking_url to open the specific flight's "
                "booking page on Google Flights."
            )
        return result

    except ParseError as e:
        return {
            "success": False,
            "error": str(e),
            "options": [],
            **classify_error(e).as_fields(),
        }
    except ValidationError as e:
        return {
            "success": False,
            "error": format_validation_error(e),
            "options": [],
            **classify_error(e).as_fields(),
        }
    except Exception as e:
        return {
            "success": False,
            "error": _search_error_message(e, "Booking lookup failed"),
            "options": [],
            **classify_error(e).as_fields(),
        }


def _date_search_extras(
    search_client: Any, dates: list | None, filters: Any = None
) -> dict[str, Any]:
    """Report the dates a sweep could not price, and its cheapest date's insights."""
    out: dict[str, Any] = {}
    skipped = list(getattr(search_client, "skipped_dates", None) or [])
    if skipped:
        out["skipped_dates"] = [
            {
                "date": d.date.isoformat(),
                "reason": d.reason,
                **({"detail": d.detail} if d.detail else {}),
            }
            for d in skipped
        ]
        failed = sum(1 for d in skipped if d.reason == "failed")
        if failed:
            out["note"] = (
                f"{failed} date(s) failed to load even after a retry, so they are missing "
                "from dates - not because they have no flights. Search them again with "
                "search_flights, or retry the range later."
            )
    insights = getattr(search_client, "price_insights", None)
    if insights is not None and dates:
        # SearchDates keeps the insights of its cheapest date's page.
        best = min(dates, key=lambda d: d.price)
        cheapest = _date_str(best.date[0])
        out["price_insights"] = {
            "date": cheapest,
            **_serialize_price_insights(insights, cheapest),
        }
        if filters is not None:
            back = _date_str(best.date[1]) if len(best.date) > 1 else None
            out["price_insights"]["scope"] = _insights_scope(filters, cheapest, back)
    return out


def _execute_date_search(params: DateSearchParams) -> dict[str, Any]:
    """Execute a date search and return formatted results."""
    try:
        # Parse inputs using shared utilities (supports comma-separated multi-airport)
        origins = _resolve_airports(params.origin)
        destinations = _resolve_airports(params.destination)
        cabin_class = parse_cabin_class(params.cabin_class)
        max_stops = parse_max_stops(params.max_stops)
        airlines = parse_airlines(params.airlines)
        airlines_exclude = parse_airlines(params.exclude_airlines)
        alliances = parse_alliances(params.alliance)
        alliances_exclude = parse_alliances(params.exclude_alliance)

        # Build time restrictions
        departure_window = params.departure_window or CONFIG.default_departure_window
        time_restrictions = build_time_restrictions(departure_window) if departure_window else None

        # Build flight segments (pass full lists for multi-airport support)
        segments, trip_type = build_date_search_segments(
            origin=origins,
            destination=destinations,
            start_date=params.start_date,
            trip_duration=params.trip_duration,
            is_round_trip=params.is_round_trip,
            time_restrictions=time_restrictions,
        )

        layover_restrictions = None
        if params.min_layover is not None or params.max_layover is not None:
            from fli.models import LayoverRestrictions

            layover_restrictions = LayoverRestrictions(
                min_duration=params.min_layover,
                max_duration=params.max_layover,
            )

        # Create search filters
        filters = DateSearchFilters(
            trip_type=trip_type,
            passenger_info=PassengerInfo(
                adults=params.passengers,
                children=params.children,
                infants_in_seat=params.infants_in_seat,
                infants_on_lap=params.infants_on_lap,
            ),
            flight_segments=segments,
            stops=max_stops,
            seat_type=cabin_class,
            airlines=airlines,
            airlines_exclude=airlines_exclude,
            alliances=alliances,
            alliances_exclude=alliances_exclude,
            layover_restrictions=layover_restrictions,
            from_date=params.start_date,
            to_date=params.end_date,
            duration=params.trip_duration if params.is_round_trip else None,
        )

        # ``filters`` holds the range actually searched: the model swaps a
        # reversed start/end and clamps a stale start to today, so the
        # response reports that rather than echoing the raw parameters.

        # Perform search
        currency = parse_currency(params.currency)
        search_client = SearchDates()
        dates = search_client.search(
            filters,
            currency=currency,
            language=params.language,
            country=params.country,
        )

        extras = _date_search_extras(search_client, dates, filters)
        if not dates:
            return {
                "success": True,
                "dates": [],
                "count": 0,
                "trip_type": trip_type.name,
                "date_range": f"{filters.from_date} to {filters.to_date}",
                **extras,
            }

        if params.sort_by_price:
            dates.sort(key=lambda x: x.price)

        # Serialize results
        locale = (params.currency, params.language, params.country)
        date_results = [_serialize_date_result(d, origins, destinations, locale) for d in dates]

        if CONFIG.max_results:
            date_results = date_results[: CONFIG.max_results]

        return {
            "success": True,
            "dates": date_results,
            "count": len(date_results),
            "trip_type": trip_type.name,
            "date_range": f"{filters.from_date} to {filters.to_date}",
            "duration": params.trip_duration if params.is_round_trip else None,
            **extras,
        }

    except ParseError as e:
        return {
            "success": False,
            "error": str(e),
            "dates": [],
            **classify_error(e).as_fields(),
        }
    except ValidationError as e:
        return {
            "success": False,
            "error": format_validation_error(e),
            "dates": [],
            **classify_error(e).as_fields(),
        }
    except Exception as e:
        return {
            "success": False,
            "error": _search_error_message(e),
            "dates": [],
            **classify_error(e).as_fields(),
        }


def _parse_explore_origin(value: str) -> Airport | ExplorePlace:
    """Resolve an explore origin: airport IATA code or a city knowledge-graph mid."""
    cleaned = value.strip()
    if cleaned.startswith(KG_MID_PREFIXES):
        # City/metro type — the only origin mid type observed in captures.
        return ExplorePlace(mid=cleaned, type_code=4)
    return resolve_airport(cleaned)


def _parse_explore_destination(value: str) -> ExploreRegion | ExplorePlace:
    """Resolve an explore destination: a region name or a knowledge-graph mid.

    An airport code raises ``ParseError`` pointing at ``search_flights``.
    """
    cleaned = value.strip()
    if cleaned.startswith(KG_MID_PREFIXES):
        # Sent as a region (type 6). Region, continent and country mids work;
        # a city mid comes back empty and surfaces as a parse_error.
        return ExplorePlace(mid=cleaned)
    region_key = cleaned.upper().replace(" ", "_").replace("-", "_")
    if region_key in ExploreRegion.__members__:
        return ExploreRegion[region_key]
    regions = ", ".join(ExploreRegion.__members__)
    try:
        airport = resolve_airport(cleaned)
    except ParseError:
        raise ParseError(
            f"Unknown explore destination '{value}'. Use one of: {regions}; "
            "or a knowledge-graph mid for a region or country, like '/m/07ssc'."
        ) from None
    raise ParseError(
        f"Explore cannot search to a single airport ('{airport.name.removeprefix('_')}'): "
        f"Google rejects it. Use search_flights or search_dates for that route, or "
        f"explore one of: {regions}; or a region or country mid like '/m/07ssc'."
    )


def _serialize_explore_destination(
    destination: Any,
    origin_label: str | None,
    locale: tuple[str | None, str | None, str | None],
    exact_nights: int | None = None,
) -> dict[str, Any]:
    """Serialize one explore destination for tool output.

    ``exact_nights`` is set only when a round-trip search pinned the trip
    length to a single value — the one case where the return date is
    derivable as fact. Google's Explore response does not reveal the chosen
    return date otherwise (verified by live probing: no destination-record
    slot, price-record slot, or booking-token field moves when the
    trip-length window changes).
    """
    currency, language, country = locale
    entry: dict[str, Any] = {
        "name": destination.name,
        "country": destination.country,
        "mid": destination.mid,
        "price": destination.price,
        "currency": (
            destination.currency or CONFIG.default_currency
            if destination.price is not None
            else destination.currency
        ),
        "departure_date": destination.departure_date,
        "arrival_date": destination.arrival_date,
        "airline": destination.airline,
        "airline_name": destination.airline_name,
        "stops": destination.stops,
        "duration_minutes": destination.duration_minutes,
        "destination_airport": destination.destination_airport,
        "latitude": destination.latitude,
        "longitude": destination.longitude,
        "image_url": destination.hero_image_url or destination.thumbnail_url,
    }
    if origin_label and destination.destination_airport and destination.departure_date:
        link_return_date = None
        if exact_nights is not None:
            # The date comes from Google's response, so a malformed one must
            # only drop the return date from this link, not fail the search
            # (a bare ValueError would also be misreported as the caller's
            # validation_error).
            try:
                departure = datetime.strptime(destination.departure_date, "%Y-%m-%d")
            except ValueError:
                pass
            else:
                link_return_date = (departure + timedelta(days=exact_nights)).strftime("%Y-%m-%d")
        entry["flights_url"] = google_flights_url(
            origin_label,
            destination.destination_airport,
            destination.departure_date,
            link_return_date,
            currency=currency,
            language=language,
            country=country,
        )
    return entry


def _execute_explore_search(params: ExploreSearchParams) -> dict[str, Any]:
    """Execute an explore search and return formatted results."""
    try:
        origin = _parse_explore_origin(params.origin)
        destination = _parse_explore_destination(params.destination)
        cabin_class = parse_cabin_class(params.cabin_class)
        max_stops = parse_max_stops(params.max_stops)
        airlines = parse_airlines(params.airlines)
        airlines_exclude = parse_airlines(params.exclude_airlines)
        alliances = parse_alliances(params.alliance)
        alliances_exclude = parse_alliances(params.exclude_alliance)
        currency = parse_currency(params.currency)

        trip_length_window = None
        if params.round_trip:
            # Explore quotes one-way prices for a range of nights, so a round
            # trip must pin the length (see ExploreSearchFilters).
            nights = {n for n in (params.trip_min_nights, params.trip_max_nights) if n is not None}
            if len(nights) != 1 or min(nights) < 1:
                raise ParseError(
                    "Round-trip explore needs a fixed trip length: set trip_min_nights "
                    "(and trip_max_nights, if given) to the same number of nights, 1 to 23. "
                    "For a range of nights Google quotes one-way prices, so round-trip "
                    "fares would be wrong. Search a few fixed lengths instead."
                )
            (pinned,) = nights
            trip_length_window = [4, 23, pinned, pinned]
        elif params.trip_min_nights is not None or params.trip_max_nights is not None:
            min_nights = params.trip_min_nights if params.trip_min_nights is not None else 0
            max_nights = params.trip_max_nights if params.trip_max_nights is not None else 23
            if min_nights > max_nights:
                raise ParseError(
                    f"trip_min_nights ({min_nights}) cannot exceed trip_max_nights ({max_nights})"
                )
            trip_length_window = [4, 23, min_nights, max_nights]

        filters = ExploreSearchFilters(
            trip_type=TripType.ROUND_TRIP if params.round_trip else TripType.ONE_WAY,
            passenger_info=PassengerInfo(adults=params.passengers),
            origin=origin,
            destination=destination,
            departure_date=params.departure_date,
            stops=max_stops,
            seat_type=cabin_class,
            price_limit=PriceLimit(max_price=params.max_price) if params.max_price else None,
            airlines=airlines,
            airlines_exclude=airlines_exclude,
            alliances=alliances,
            alliances_exclude=alliances_exclude,
            max_duration=params.max_flight_duration,
            trip_length_window=trip_length_window,
        )

        result = SearchExplore().search(
            filters,
            currency=currency,
            language=params.language,
            country=params.country,
        )

        destinations = list(result.destinations)
        if params.sort_by_price:
            destinations.sort(key=lambda d: (d.price is None, d.price or 0))

        # FLI_MCP_MAX_RESULTS caps every tool's output; a caller's own limit
        # can narrow it further but never raise it.
        limits = [n for n in (params.limit, CONFIG.max_results) if n]
        if limits:
            destinations = destinations[: min(limits)]

        origin_label = (
            origin.name.removeprefix("_") if isinstance(origin, Airport) else result.origin_name
        )
        locale = (params.currency, params.language, params.country)
        # The return date is only knowable when the trip length is pinned to
        # a single value; Google's response never reveals it otherwise.
        exact_nights = trip_length_window[2] if params.round_trip and trip_length_window else None
        serialized = [
            _serialize_explore_destination(d, origin_label, locale, exact_nights)
            for d in destinations
        ]

        return {
            "success": True,
            "origin": params.origin,
            "origin_name": result.origin_name,
            "destination": params.destination,
            "region_name": result.region_name,
            "departure_date": params.departure_date,
            "trip_type": "ROUND_TRIP" if params.round_trip else "ONE_WAY",
            "count": len(serialized),
            "priced_count": sum(1 for d in serialized if d["price"] is not None),
            "destinations": serialized,
        }

    except ParseError as e:
        return {
            "success": False,
            "error": str(e),
            "destinations": [],
            **classify_error(e).as_fields(),
        }
    except ValidationError as e:
        return {
            "success": False,
            "error": format_validation_error(e),
            "destinations": [],
            **classify_error(e).as_fields(),
        }
    except Exception as e:
        return {
            "success": False,
            "error": _search_error_message(e),
            "destinations": [],
            **classify_error(e).as_fields(),
        }


# =============================================================================
# MCP Tools
# =============================================================================


@mcp.tool(
    annotations={
        "title": "Search Flights",
        "readOnlyHint": True,
        "idempotentHint": True,
    },
)
def search_flights(
    origin: Annotated[
        str,
        Field(
            description="Departure airport IATA code(s), comma-separated for multiple "
            "(e.g., 'JFK' or 'JFK,LGA')"
        ),
    ],
    destination: Annotated[
        str,
        Field(
            description="Arrival airport IATA code(s), comma-separated for multiple "
            "(e.g., 'LHR' or 'LHR,CDG')"
        ),
    ],
    departure_date: Annotated[str, Field(description="Travel date in YYYY-MM-DD format")],
    return_date: Annotated[
        str | None,
        Field(description="Return date in YYYY-MM-DD format (omit for one-way)"),
    ] = None,
    departure_window: Annotated[
        str | None,
        Field(description="Departure time window in 'HH-HH' 24h format (e.g., '6-20')"),
    ] = None,
    airlines: Annotated[
        list[str] | None,
        Field(description="Filter by airline IATA codes (e.g., ['BA', 'AA'])"),
    ] = None,
    cabin_class: Annotated[
        str,
        Field(description="Cabin class: ECONOMY, PREMIUM_ECONOMY, BUSINESS, FIRST"),
    ] = CONFIG.default_cabin_class,
    max_stops: Annotated[
        str,
        Field(description="Maximum stops: ANY, NON_STOP, ONE_STOP, TWO_PLUS_STOPS"),
    ] = "ANY",
    sort_by: Annotated[
        str,
        Field(
            description="Sort by: TOP_FLIGHTS, BEST, CHEAPEST,"
            " DEPARTURE_TIME, ARRIVAL_TIME, DURATION, EMISSIONS"
        ),
    ] = CONFIG.default_sort_by,
    passengers: Annotated[
        int | None,
        Field(description="Number of adult passengers", ge=1),
    ] = None,
    children: Annotated[
        int,
        Field(description="Number of children (ages 2-11)", ge=0),
    ] = 0,
    infants_in_seat: Annotated[
        int,
        Field(description="Number of infants (under 2) occupying their own seat", ge=0),
    ] = 0,
    infants_on_lap: Annotated[
        int,
        Field(description="Number of lap infants (under 2, no seat)", ge=0),
    ] = 0,
    exclude_basic_economy: Annotated[
        bool,
        Field(description=_EXCLUDE_BASIC_DESCRIPTION),
    ] = False,
    emissions: Annotated[
        str,
        Field(description=f"Filter by emissions level: ALL or LESS. {_IGNORED_BY_TRANSPORT}"),
    ] = "ALL",
    checked_bags: Annotated[
        int,
        Field(
            description=_CHECKED_BAGS_DESCRIPTION,
            ge=0,
            le=2,
        ),
    ] = 0,
    carry_on: Annotated[
        bool,
        Field(description=_CARRY_ON_DESCRIPTION),
    ] = False,
    show_all_results: Annotated[
        bool,
        Field(description="Return all available results instead of curated ~30"),
    ] = True,
    currency: Annotated[
        str | None,
        Field(
            description=(
                "ISO 4217 currency code (USD, EUR, GBP, JPY...) for prices. "
                "When omitted, Google picks based on locale."
            )
        ),
    ] = None,
    language: Annotated[
        str | None,
        Field(description="Optional BCP-47 language code (e.g., 'en-GB') for the `hl` URL param."),
    ] = None,
    country: Annotated[
        str | None,
        Field(description="Optional ISO 3166-1 alpha-2 country code (e.g., 'GB')."),
    ] = None,
    exclude_airlines: Annotated[
        list[str] | None,
        Field(description="Airline IATA codes to EXCLUDE from results."),
    ] = None,
    alliance: Annotated[
        list[str] | None,
        Field(description="Restrict to alliances: ONEWORLD, SKYTEAM, STAR_ALLIANCE."),
    ] = None,
    exclude_alliance: Annotated[
        list[str] | None,
        Field(description="Alliance names to EXCLUDE from results."),
    ] = None,
    min_layover: Annotated[
        int | None,
        Field(description="Minimum layover duration in minutes.", ge=1),
    ] = None,
    max_layover: Annotated[
        int | None,
        Field(description="Maximum layover duration in minutes.", ge=1),
    ] = None,
    top_n: Annotated[
        int,
        Field(
            description=(
                "Round-trip only: number of outbound options to expand into return-flight "
                "combinations. Cost is `1 + top_n` page fetches. Round-trip results all "
                "from one airline? Raise top_n to see more carriers (max 10) — the default "
                "sort otherwise only expands the cheapest 5 outbounds, which are often the "
                "same carrier. Ignored for one-way searches."
            ),
            ge=1,
            le=10,
        ),
    ] = 5,
    fare_details: Annotated[bool, Field(description=_FARE_DETAILS_DESCRIPTION)] = True,
    max_results: Annotated[
        int | None, Field(description=_MAX_RESULTS_DESCRIPTION, ge=1, le=200)
    ] = None,
    compact: Annotated[bool | None, Field(description=_COMPACT_DESCRIPTION)] = None,
    separate_tickets: Annotated[bool, Field(description=_SEPARATE_TICKETS_DESCRIPTION)] = False,
) -> dict[str, Any]:
    """Search for flights between two airports on a specific date.

    Returns a list of available flights with prices, durations, and leg details.
    Supports one-way and round-trip searches with various filtering options.

    Each flight also says which bags its fare includes (`bags_included`) and,
    with `fare_details` (default on), a `fare` block: `basic_economy`,
    `price_without_basic` / `upgrade_cost` (the next fare up),
    `checked_bag_fee`, and for fares without a carry-on either `carry_on_fee`
    or `carry_on_requires_upgrade` (bringing one means buying the next fare).
    `baggage_policies` links each airline's own bag-fee page. The top-level
    `price_insights` is Google's "Price insights" panel for the search:
    whether the current price is low / typical / high, the usual range, about
    60 days of price history, and when it is usually cheapest to book.

    Round-trip prices are the total for that outbound + return pairing.
    A pairing on two airlines carries `mixed_airlines`, and `separate_tickets`
    when it is certainly two tickets (own bag fees, no protection if a delay
    breaks the connection). Google offers such pairings only sometimes; pass
    `separate_tickets=true` to add the cheapest one-way pairings across
    airlines, each with a `tickets` list (price, booking link, fare per
    ticket). `price_insights.scope` says which search its range describes.
    Large responses switch to `compact` form, one
    line per direction; `max_results` caps the list. `notes` explains
    anything incomplete.

    On failure (`success: false`), the response also carries `error_type`
    (e.g. `validation_error`, `timeout`, `parse_error`) and a `retryable`
    bool — classify the failure from `error_type` instead of parsing the
    `error` message text. The client has already retried internally with
    backoff; if `retryable` is true, retry at most once or twice more with
    your own exponential backoff in seconds (429 means slow down further).
    """
    effective_departure_window = departure_window or CONFIG.default_departure_window
    params = FlightSearchParams(
        origin=origin,
        destination=destination,
        departure_date=departure_date,
        return_date=return_date,
        departure_window=effective_departure_window,
        airlines=airlines,
        cabin_class=cabin_class,
        max_stops=max_stops,
        sort_by=sort_by,
        passengers=passengers or CONFIG.default_passengers,
        children=children,
        infants_in_seat=infants_in_seat,
        infants_on_lap=infants_on_lap,
        exclude_basic_economy=exclude_basic_economy,
        emissions=emissions,
        checked_bags=checked_bags,
        carry_on=carry_on,
        show_all_results=show_all_results,
        currency=currency,
        language=language,
        country=country,
        exclude_airlines=exclude_airlines,
        top_n=top_n,
        alliance=alliance,
        exclude_alliance=exclude_alliance,
        min_layover=min_layover,
        max_layover=max_layover,
        fare_details=fare_details,
        max_results=max_results,
        compact=compact,
        separate_tickets=separate_tickets,
    )
    return _execute_flight_search(params)


def _search_flights_from_params(params: FlightSearchParams) -> dict[str, Any]:
    """Entry point for tests that call the tool via a params object."""
    return _execute_flight_search(params)


@mcp.tool(
    annotations={
        "title": "Search Dates",
        "readOnlyHint": True,
        "idempotentHint": True,
    },
)
def search_dates(
    origin: Annotated[
        str,
        Field(
            description="Departure airport IATA code(s), comma-separated for multiple "
            "(e.g., 'JFK' or 'JFK,LGA')"
        ),
    ],
    destination: Annotated[
        str,
        Field(
            description="Arrival airport IATA code(s), comma-separated for multiple "
            "(e.g., 'LHR' or 'LHR,CDG')"
        ),
    ],
    start_date: Annotated[str, Field(description="Start of date range in YYYY-MM-DD format")],
    end_date: Annotated[
        str,
        Field(
            description=(
                "End of date range in YYYY-MM-DD format. A range may span at most "
                f"{MAX_DATES_PER_SEARCH} dates; each date costs its own page fetch."
            )
        ),
    ],
    trip_duration: Annotated[
        int,
        Field(description="Trip duration in days for round-trips", ge=1),
    ] = 3,
    is_round_trip: Annotated[
        bool,
        Field(description="Search for round-trip flights"),
    ] = False,
    airlines: Annotated[
        list[str] | None,
        Field(description="Filter by airline IATA codes (e.g., ['BA', 'AA'])"),
    ] = None,
    cabin_class: Annotated[
        str,
        Field(description="Cabin class: ECONOMY, PREMIUM_ECONOMY, BUSINESS, FIRST"),
    ] = CONFIG.default_cabin_class,
    max_stops: Annotated[
        str,
        Field(description="Maximum stops: ANY, NON_STOP, ONE_STOP, TWO_PLUS_STOPS"),
    ] = "ANY",
    departure_window: Annotated[
        str | None,
        Field(description="Departure time window in 'HH-HH' 24h format (e.g., '6-20')"),
    ] = None,
    sort_by_price: Annotated[
        bool,
        Field(description="Sort results by price (lowest first)"),
    ] = False,
    passengers: Annotated[
        int | None,
        Field(description="Number of adult passengers", ge=1),
    ] = None,
    children: Annotated[
        int,
        Field(description="Number of children (ages 2-11)", ge=0),
    ] = 0,
    infants_in_seat: Annotated[
        int,
        Field(description="Number of infants (under 2) occupying their own seat", ge=0),
    ] = 0,
    infants_on_lap: Annotated[
        int,
        Field(description="Number of lap infants (under 2, no seat)", ge=0),
    ] = 0,
    currency: Annotated[
        str | None,
        Field(description="ISO 4217 currency code (USD, EUR, GBP, JPY...) for prices."),
    ] = None,
    language: Annotated[
        str | None,
        Field(description="Optional BCP-47 language code (e.g., 'en-GB') for the `hl` URL param."),
    ] = None,
    country: Annotated[
        str | None,
        Field(description="Optional ISO 3166-1 alpha-2 country code (e.g., 'GB')."),
    ] = None,
    exclude_airlines: Annotated[
        list[str] | None,
        Field(description="Airline IATA codes to EXCLUDE from results."),
    ] = None,
    alliance: Annotated[
        list[str] | None,
        Field(description="Restrict to alliances: ONEWORLD, SKYTEAM, STAR_ALLIANCE."),
    ] = None,
    exclude_alliance: Annotated[
        list[str] | None,
        Field(description="Alliance names to EXCLUDE from results."),
    ] = None,
    min_layover: Annotated[
        int | None,
        Field(description="Minimum layover duration in minutes.", ge=1),
    ] = None,
    max_layover: Annotated[
        int | None,
        Field(description="Maximum layover duration in minutes.", ge=1),
    ] = None,
) -> dict[str, Any]:
    """Find the cheapest travel dates between two airports within a date range.

    Returns a list of dates with their prices, useful for flexible travel planning.
    Supports both one-way and round-trip searches. Each date carries
    `price_level` (low / typical / high against that date's usual range) and
    `typical_range`. Every date in the range is either priced or listed in
    `skipped_dates` with a reason (`no_flights`, `failed`,
    `beyond_booking_window`, `not_attempted`); a `failed` date is missing
    because its page did not load, not because it has no flights.
    `price_insights` is Google's panel for the cheapest date.

    On failure (`success: false`), the response also carries `error_type`
    (e.g. `validation_error`, `timeout`, `parse_error`) and a `retryable`
    bool — classify the failure from `error_type` instead of parsing the
    `error` message text. The client has already retried internally with
    backoff; if `retryable` is true, retry at most once or twice more with
    your own exponential backoff in seconds (429 means slow down further).
    """
    effective_departure_window = departure_window or CONFIG.default_departure_window
    params = DateSearchParams(
        origin=origin,
        destination=destination,
        start_date=start_date,
        end_date=end_date,
        trip_duration=trip_duration,
        is_round_trip=is_round_trip,
        airlines=airlines,
        cabin_class=cabin_class,
        max_stops=max_stops,
        departure_window=effective_departure_window,
        sort_by_price=sort_by_price,
        passengers=passengers or CONFIG.default_passengers,
        children=children,
        infants_in_seat=infants_in_seat,
        infants_on_lap=infants_on_lap,
        currency=currency,
        language=language,
        country=country,
        exclude_airlines=exclude_airlines,
        alliance=alliance,
        exclude_alliance=exclude_alliance,
        min_layover=min_layover,
        max_layover=max_layover,
    )
    return _execute_date_search(params)


def _search_dates_from_params(params: DateSearchParams) -> dict[str, Any]:
    """Entry point for tests that call the tool via a params object."""
    return _execute_date_search(params)


@mcp.tool(
    annotations={
        "title": "Explore Destinations",
        "readOnlyHint": True,
        "idempotentHint": True,
    },
)
def search_explore(
    origin: Annotated[
        str,
        Field(
            description="Departure airport IATA code (e.g., 'JFK'), or a Google "
            "knowledge-graph mid for a city (e.g., '/m/04jpl' for London)"
        ),
    ],
    departure_date: Annotated[str, Field(description="Departure date in YYYY-MM-DD format")],
    destination: Annotated[
        str,
        Field(
            description="Where to explore: ANYWHERE, EUROPE, SOUTHERN_EUROPE, ASIA, "
            "AFRICA, NORTH_AMERICA, SOUTH_AMERICA, OCEANIA, or a knowledge-graph mid for "
            "a region or country (e.g., '/m/07ssc' for the UK). Not an airport or city: "
            "use search_flights for a specific destination"
        ),
    ] = "ANYWHERE",
    round_trip: Annotated[
        bool,
        Field(
            description="Price round trips instead of one-ways. Requires a fixed trip "
            "length: set trip_min_nights (and trip_max_nights, if given) to the same value"
        ),
    ] = False,
    trip_min_nights: Annotated[
        int | None,
        Field(description="Trip length in nights (round trips must pin one value)", ge=0, le=23),
    ] = None,
    trip_max_nights: Annotated[
        int | None,
        Field(description="Must equal trip_min_nights for round trips", ge=0, le=23),
    ] = None,
    max_price: Annotated[
        int | None,
        Field(description="Maximum price cap for fares", gt=0),
    ] = None,
    cabin_class: Annotated[
        str,
        Field(description="Cabin class: ECONOMY, PREMIUM_ECONOMY, BUSINESS, FIRST"),
    ] = CONFIG.default_cabin_class,
    max_stops: Annotated[
        str,
        Field(description="Maximum stops: ANY, NON_STOP, ONE_STOP, TWO_PLUS_STOPS"),
    ] = "ANY",
    airlines: Annotated[
        list[str] | None,
        Field(description="Filter by airline IATA codes (e.g., ['BA', 'AA'])"),
    ] = None,
    exclude_airlines: Annotated[
        list[str] | None,
        Field(description="Airline IATA codes to EXCLUDE from results."),
    ] = None,
    alliance: Annotated[
        list[str] | None,
        Field(description="Restrict to alliances: ONEWORLD, SKYTEAM, STAR_ALLIANCE."),
    ] = None,
    exclude_alliance: Annotated[
        list[str] | None,
        Field(description="Alliance names to EXCLUDE from results."),
    ] = None,
    max_flight_duration: Annotated[
        int | None,
        Field(description="Maximum flight duration in minutes", gt=0),
    ] = None,
    passengers: Annotated[
        int | None,
        Field(description="Number of adult passengers", ge=1),
    ] = None,
    currency: Annotated[
        str | None,
        Field(description="ISO 4217 currency code (USD, EUR, GBP, JPY...) for prices."),
    ] = None,
    language: Annotated[
        str | None,
        Field(description="Optional BCP-47 language code (e.g., 'en-GB') for the `hl` URL param."),
    ] = None,
    country: Annotated[
        str | None,
        Field(description="Optional ISO 3166-1 alpha-2 country code (e.g., 'GB')."),
    ] = None,
    sort_by_price: Annotated[
        bool,
        Field(description="Sort destinations by price (lowest first)"),
    ] = True,
    limit: Annotated[
        int | None,
        Field(description="Maximum number of destinations to return", gt=0),
    ] = None,
) -> dict[str, Any]:
    """Discover where you can fly cheaply when the destination is flexible.

    Use this when the user asks "where can I go?", "cheapest places to fly",
    or gives a broad destination like a continent instead of a city. One call
    returns dozens of destinations with their cheapest fares (some come back
    unpriced — Google found no itinerary matching the filters for them).

    Follow up with `search_flights` using a result's `destination_airport`
    and `departure_date` for bookable itineraries; each priced destination
    also carries a `flights_url` deep link, which for round trips includes
    the return date.

    Round trips need a fixed trip length (e.g. trip_min_nights=7): for a
    range of nights Google quotes one-way prices. Destinations must be a
    region, continent or country; for a specific airport use search_flights.
    Google intermittently refuses Explore requests; the tool retries a few
    times, and a `rejected_error` with `retryable: true` is worth one more
    try after a few seconds.
    """
    params = ExploreSearchParams(
        origin=origin,
        destination=destination,
        departure_date=departure_date,
        round_trip=round_trip,
        trip_min_nights=trip_min_nights,
        trip_max_nights=trip_max_nights,
        max_price=max_price,
        cabin_class=cabin_class,
        max_stops=max_stops,
        airlines=airlines,
        exclude_airlines=exclude_airlines,
        alliance=alliance,
        exclude_alliance=exclude_alliance,
        max_flight_duration=max_flight_duration,
        passengers=passengers or CONFIG.default_passengers,
        currency=currency,
        language=language,
        country=country,
        sort_by_price=sort_by_price,
        limit=limit,
    )
    return _execute_explore_search(params)


def _search_explore_from_params(params: ExploreSearchParams) -> dict[str, Any]:
    """Entry point for tests that call the tool via a params object."""
    return _execute_explore_search(params)


@mcp.tool(
    annotations={
        "title": "Get Booking Options",
        "readOnlyHint": True,
        "idempotentHint": True,
    },
)
def get_booking_options(
    origin: Annotated[
        str,
        Field(description="Departure airport IATA code(s), comma-separated for multiple"),
    ],
    destination: Annotated[
        str,
        Field(description="Arrival airport IATA code(s), comma-separated for multiple"),
    ],
    departure_date: Annotated[str, Field(description="Travel date in YYYY-MM-DD format")],
    flight_numbers: Annotated[
        list[str] | None,
        Field(
            description=(
                "Flight numbers identifying the itinerary to price, in order, taken from a "
                "prior search_flights result (e.g. ['BA178'] one-way, ['AA100', 'AA200'] "
                "round-trip). Accepts bare numbers ('178') or airline-prefixed ('BA178'). "
                "Omit to price the top result."
            )
        ),
    ] = None,
    return_date: Annotated[
        str | None,
        Field(description="Return date in YYYY-MM-DD format (omit for one-way)"),
    ] = None,
    cabin_class: Annotated[
        str,
        Field(description="Cabin class: ECONOMY, PREMIUM_ECONOMY, BUSINESS, FIRST"),
    ] = CONFIG.default_cabin_class,
    max_stops: Annotated[
        str,
        Field(description="Maximum stops: ANY, NON_STOP, ONE_STOP, TWO_PLUS_STOPS"),
    ] = "ANY",
    passengers: Annotated[
        int | None,
        Field(description="Number of adult passengers", ge=1),
    ] = None,
    children: Annotated[
        int,
        Field(description="Number of children (ages 2-11)", ge=0),
    ] = 0,
    infants_in_seat: Annotated[
        int,
        Field(description="Number of infants (under 2) occupying their own seat", ge=0),
    ] = 0,
    infants_on_lap: Annotated[
        int,
        Field(description="Number of lap infants (under 2, no seat)", ge=0),
    ] = 0,
    airlines: Annotated[
        list[str] | None,
        Field(description="Filter by airline IATA codes (e.g., ['BA', 'AA'])"),
    ] = None,
    exclude_basic_economy: Annotated[
        bool,
        Field(description=_EXCLUDE_BASIC_DESCRIPTION),
    ] = False,
    currency: Annotated[
        str | None,
        Field(description="ISO 4217 currency code (USD, EUR, GBP, JPY...) for prices."),
    ] = None,
    language: Annotated[
        str | None,
        Field(description="Optional BCP-47 language code (e.g., 'en-GB') for the `hl` URL param."),
    ] = None,
    country: Annotated[
        str | None,
        Field(description="Optional ISO 3166-1 alpha-2 country code (e.g., 'GB')."),
    ] = None,
    departure_window: Annotated[
        str | None,
        Field(description="Departure time window in 'HH-HH' 24h format (e.g., '6-20')"),
    ] = None,
    sort_by: Annotated[
        str,
        Field(
            description="Sort by: TOP_FLIGHTS, BEST, CHEAPEST,"
            " DEPARTURE_TIME, ARRIVAL_TIME, DURATION, EMISSIONS"
        ),
    ] = CONFIG.default_sort_by,
    exclude_airlines: Annotated[
        list[str] | None,
        Field(description="Airline IATA codes to EXCLUDE from results."),
    ] = None,
    alliance: Annotated[
        list[str] | None,
        Field(description="Restrict to alliances: ONEWORLD, SKYTEAM, STAR_ALLIANCE."),
    ] = None,
    exclude_alliance: Annotated[
        list[str] | None,
        Field(description="Alliance names to EXCLUDE from results."),
    ] = None,
    min_layover: Annotated[
        int | None,
        Field(description="Minimum layover duration in minutes.", ge=1),
    ] = None,
    max_layover: Annotated[
        int | None,
        Field(description="Maximum layover duration in minutes.", ge=1),
    ] = None,
    emissions: Annotated[
        str,
        Field(description=f"Filter by emissions level: ALL or LESS. {_IGNORED_BY_TRANSPORT}"),
    ] = "ALL",
    checked_bags: Annotated[
        int,
        Field(
            description=_CHECKED_BAGS_DESCRIPTION,
            ge=0,
            le=2,
        ),
    ] = 0,
    carry_on: Annotated[
        bool,
        Field(description=_CARRY_ON_DESCRIPTION),
    ] = False,
    top_n: Annotated[
        int,
        Field(
            description=(
                "Round-trip only: number of outbound options the re-run search expands "
                "into return-flight combinations — pass the same value used for the "
                "search_flights call that found this itinerary, or a flight found with a "
                "higher top_n may not be reproduced here. Cost is `1 + top_n` page fetches. "
                "Ignored for one-way searches."
            ),
            ge=1,
            le=10,
        ),
    ] = 5,
) -> dict[str, Any]:
    """Get bookable fares (vendor names, prices, and direct booking URLs) for a flight.

    Runs a fresh search, selects the itinerary identified by ``flight_numbers``
    (or the top result when omitted), and returns the airline-direct and
    online-travel-agency options Google surfaces for it — each with a
    clickable ``booking_url``. Use ``search_flights`` first to discover the
    flight numbers, then call this tool to retrieve where and at what price
    it can be booked.

    Pass the same filters (``sort_by``, ``departure_window``, ``top_n``,
    ``exclude_airlines``, ``alliance``, layover/bags/emissions, …) that were
    used for ``search_flights`` so the re-run search reproduces the same result
    set — otherwise, when ``flight_numbers`` is omitted, the priced "top
    result" may differ from the one the user saw, and a flight found only
    because ``search_flights`` was called with a higher ``top_n`` may not be
    found at all.

    **Currently** Google refuses the per-seller list (``rejected_error``), but
    the response still carries ``selected_flight`` with its ``booking_url``
    (the itinerary's booking page, where sellers are listed) and ``fare``
    (basic economy, next fare, bag fees). A round-trip itinerary not found
    among the default ``top_n`` outbounds is looked for once more with
    ``top_n`` = 10.

    On failure (``success: false``, including "no flight matched
    flight_numbers"), the response also carries ``error_type`` (e.g.
    ``validation_error``, ``rejected_error``) and a ``retryable`` bool —
    classify the failure from ``error_type`` instead of parsing the
    ``error`` message text. The client has already retried internally with
    backoff; if ``retryable`` is true, retry at most once or twice more
    with your own exponential backoff in seconds (429 means slow down
    further).
    """
    effective_departure_window = departure_window or CONFIG.default_departure_window
    params = FlightSearchParams(
        origin=origin,
        destination=destination,
        departure_date=departure_date,
        return_date=return_date,
        departure_window=effective_departure_window,
        cabin_class=cabin_class,
        max_stops=max_stops,
        sort_by=sort_by,
        passengers=passengers or CONFIG.default_passengers,
        children=children,
        infants_in_seat=infants_in_seat,
        infants_on_lap=infants_on_lap,
        airlines=airlines,
        exclude_basic_economy=exclude_basic_economy,
        emissions=emissions,
        checked_bags=checked_bags,
        carry_on=carry_on,
        currency=currency,
        language=language,
        country=country,
        exclude_airlines=exclude_airlines,
        alliance=alliance,
        exclude_alliance=exclude_alliance,
        min_layover=min_layover,
        max_layover=max_layover,
        top_n=top_n,
    )
    return _execute_booking_options(params, flight_numbers)


def _get_booking_options_from_params(
    params: FlightSearchParams, flight_numbers: list[str] | None = None
) -> dict[str, Any]:
    """Entry point for tests that call the tool via a params object."""
    return _execute_booking_options(params, flight_numbers)


def _find_airports_impl(query: str, limit: int = 10) -> dict[str, Any]:
    """Run search_airports and shape the result into the MCP response dict."""
    try:
        results = search_airports(query, limit=limit)
    except Exception as exc:
        return {
            "success": False,
            "error": str(exc),
            "query": query,
            **classify_error(exc).as_fields(),
        }

    return {
        "success": True,
        "query": query,
        "count": len(results),
        "airports": [
            {"code": r.code.name, "name": r.name, "match_type": r.match_type} for r in results
        ],
    }


@mcp.tool(
    annotations={
        "title": "Search Airports",
        "readOnlyHint": True,
        "idempotentHint": True,
    },
)
def find_airports(
    query: Annotated[
        str,
        Field(
            description=(
                "City name, airport name, IATA code, or ICAO code "
                "(e.g., 'new york', 'heathrow', 'JFK', 'KJFK')"
            )
        ),
    ],
    limit: Annotated[int, Field(description="Maximum results to return", ge=1, le=50)] = 10,
) -> dict[str, Any]:
    """Search for airports by city name, airport name, IATA code, or ICAO code.

    Use this tool to find airport IATA codes before searching for flights.
    Supports city names (e.g., "new york" returns JFK, LGA, EWR),
    airport names (e.g., "heathrow" returns LHR), IATA codes, and 4-letter
    ICAO codes (e.g., "KJFK" returns JFK).

    On failure (``success: false``), the response also carries ``error_type``
    (currently always ``unexpected_error`` for this tool, since airport
    lookup is local and has no known-transient failure modes) and a
    ``retryable`` bool.
    """
    return _find_airports_impl(query, limit=limit)


# =============================================================================
# Prompts
# =============================================================================


@mcp.prompt(
    name="search-direct-flight",
    description=(
        "Generate a tool call to find direct flights between two airports on a target date."
    ),
)
def search_direct_flight_prompt(
    origin: str,
    destination: str,
    date: str | None = None,
    prefer_non_stop: bool = True,
) -> str:
    """Create a helper prompt to guide flight searches."""
    travel_date = date or datetime.now(timezone.utc).date().isoformat()
    max_stops_hint = "NON_STOP" if prefer_non_stop else "ANY"
    return (
        "Use the `search_flights` tool to look for flights from "
        f"{origin.upper()} to {destination.upper()} departing on {travel_date}. "
        f"Set `max_stops` to '{max_stops_hint}' and highlight the three most affordable options."
    )


@mcp.prompt(
    name="find-budget-window",
    description="Suggest the cheapest travel dates for a route within a flexible window.",
)
def find_budget_window_prompt(
    origin: str,
    destination: str,
    start_date: str | None = None,
    end_date: str | None = None,
    duration: int = 7,
) -> str:
    """Create a helper prompt to guide flexible date searches."""
    today = datetime.now(timezone.utc).date()
    travel_start = start_date or (today + timedelta(days=30)).isoformat()
    travel_end = end_date or (today + timedelta(days=90)).isoformat()
    return (
        "Use the `search_dates` tool to find the lowest fares between "
        f"{origin.upper()} and {destination.upper()} for trips between "
        f"{travel_start} and {travel_end}. "
        f"Set trip_duration to {duration} days and sort the results by price."
    )


# =============================================================================
# Resources
# =============================================================================


@mcp.resource(
    "resource://fli-mcp/configuration",
    name="Fli MCP Configuration",
    description=(
        "Optional configuration defaults and environment variables for the Flight "
        "Search MCP server."
    ),
    mime_type="application/json",
)
def configuration_resource() -> str:
    """Expose configuration defaults and schema as a resource."""
    payload = {
        "defaults": CONFIG.model_dump(),
        "schema": CONFIG_SCHEMA,
        "environment": {
            "prefix": "FLI_MCP_",
            "variables": {
                "FLI_MCP_DEFAULT_PASSENGERS": "Adjust the default passenger count.",
                "FLI_MCP_DEFAULT_CURRENCY": "Override the fallback currency code for results.",
                "FLI_MCP_DEFAULT_CABIN_CLASS": "Set a default cabin class.",
                "FLI_MCP_DEFAULT_SORT_BY": "Set the default result sorting strategy.",
                "FLI_MCP_DEFAULT_DEPARTURE_WINDOW": "Provide a default departure window (HH-HH).",
                "FLI_MCP_MAX_RESULTS": "Limit the maximum number of results returned by tools.",
            },
        },
    }
    return json.dumps(payload, indent=2)


# =============================================================================
# Entry Points
# =============================================================================


def run():
    """Run the MCP server on STDIO."""
    mcp.run(transport="stdio")


def run_http(host: str = "0.0.0.0", port: int = 8000) -> None:
    """Run the MCP server over HTTP (streamable).

    The default host is ``0.0.0.0`` so the server is reachable from outside the
    container when deployed (e.g. Railway, Docker). When running locally this
    exposes the server on every network interface — set ``HOST=127.0.0.1`` to
    restrict it to loopback.
    """
    env_host = os.getenv("HOST")
    env_port = os.getenv("PORT")

    bind_host = env_host if env_host else host
    bind_port = int(env_port) if env_port else port

    mcp.run(transport="http", host=bind_host, port=bind_port)


if __name__ == "__main__":
    run()
