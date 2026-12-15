"""Search transport built on Google Flights' public ``/travel/flights`` page.

Since 2026-08 the ``FlightsFrontendService`` RPC endpoints
(``GetShoppingResults``, ``GetCalendarGraph``) require an
``x-goog-batchexecute-bgr`` header that only the page's own JavaScript can
produce. The signature is bound to the exact request bytes, so a captured
token cannot be replayed against a different body — every plain HTTP client
gets HTTP 200 with a payload-less ``wrb.fr`` row carrying error 13.

The public search page is not gated that way. It serves the same result
payload inline, in an ``AF_initDataCallback`` blob keyed ``ds:1``, whose
elements ``[2]`` and ``[3]`` hold exactly the flight rows the RPC used to
return — so :mod:`fli.search._decoders` keeps working untouched. The page is
addressed by a ``tfs`` protobuf parameter instead of the ``f.req`` JSON
struct, which is what this module builds.

Scope note: ``tfs`` carries trip type, segments, stop limit, cabin,
passengers, airlines and alliances, layover restrictions, priced-in bags and
the basic-economy exclusion. Filters with no known
``tfs`` field (airline include/exclude, price cap, duration, departure
window) are applied to the decoded results instead — see
:func:`apply_client_side_filters`. Anything that can be
neither encoded nor filtered after the fact is reported by
:func:`unsupported_filters` so the caller can warn rather than silently
return results that ignore it.

Multi-city is out of reach here entirely: the page inlines no rows for it,
so :func:`build_tfs` refuses those searches rather than returning the first
leg's one-way board.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from fli.models.google_flights.base import TripType
from fli.search import _pacing
from fli.search._proto import (
    MAX_PRICED_CHECKED_BAGS,
    LegSpec,
    encode_tfs_payload,
    encode_tfs_segment,
    passenger_codes,
)
from fli.search.exceptions import SearchHTTPError, SearchRejectedError, SearchUnsupportedError

if TYPE_CHECKING:
    from fli.models import FlightResult

logger = logging.getLogger(__name__)

PAGE_URL = "https://www.google.com/travel/flights"

# Roughly one page in sixty comes back HTTP 200 with no usable ``ds:1``
# payload, and the identical request usually succeeds seconds later. A round
# trip fetches six pages and a date sweep one per date, so at that rate an
# unretried search fails noticeably often. Two shapes were seen (2026-11-25):
#
# - ``ds:1`` carries Google's ``ErrorResponse`` envelope (code 13, the
#   throttling answer from #276) instead of results. A plain retry clears it.
# - Google redirects to its "Verifying..." bot check (``/sgsync``). That one
#   sticks to the session's cookies: retrying unchanged failed for 14s+, while
#   the same request with cleared cookies loaded at once, so the cookies are
#   reset (``Client._reset_cookies``) before the next attempt.
#
# A redirect to ``/travel/flights/unsupported`` (#270) is deterministic and is
# not retried. HTTP errors are handled (and retried) by the client, and
# re-fetching them here would just multiply a hard failure. Worst case is 3
# fetches per page, so a healthy N-date sweep stays N requests.
PAGE_FETCH_ATTEMPTS = 3
PAGE_RETRY_BACKOFF = (0.5, 1.5)

# A page can also arrive with ``ds:1`` holding an error instead of results —
# ``data:[13, null, [["...ErrorResponse", ...]]], errorHasStatus: true`` —
# when Google's own server-side search call was refused (code 13). That is
# the Explore RPC's intermittent refusal reaching search pages: rare in normal
# use but clustered, and under a burst from one IP it reached most pages
# (measured 2026-11-24: 10 of 12 spaced fetches). It clears with time, not
# with fast retries, so it gets a longer schedule, and once that is spent the
# fetch raises a retryable SearchRejectedError instead of the consent-page
# hint a genuinely blob-less page gets.
PAGE_ERROR_BACKOFF = (1.5, 4.0)

# Indirection so tests can observe the backoff without sleeping and without
# patching the global ``time`` module.
_sleep = time.sleep

# ``AF_initDataCallback({key: 'ds:1', hash: '..', data:[...], sideChannel: {}});``
_DS_BLOB = re.compile(r"AF_initDataCallback\((\{.*?\})\);", re.S)
_DS_KEY = re.compile(r"key:\s*'([^']+)'")
_DS_DATA = re.compile(r"data:(.*?), sideChannel", re.S)
_DS_ERROR_CODE = re.compile(r"data:\s*\[(\d+),")
_DS_ERROR_MARKERS = ("errorHasStatus", "ErrorResponse")

# Filters with no ``tfs`` encoding and no reliable post-hoc equivalent —
# the decoded rows don't carry the data needed to apply them locally.
_UNSUPPORTED = ("emissions",)


def _iata(value: Any) -> str:
    """Return the bare IATA code for an ``Airport``/``Airline`` enum or string."""
    name = getattr(value, "name", None)
    return (name or str(value)).removeprefix("_")


def _legs_of(flight: FlightResult) -> list[LegSpec]:
    """Describe a chosen itinerary as the leg specs ``tfs`` pins it by."""
    return [
        LegSpec(
            origin=_iata(leg.departure_airport),
            dep_date=leg.departure_datetime.strftime("%Y-%m-%d"),
            dest=_iata(leg.arrival_airport),
            airline=_iata(leg.airline),
            flight_number=str(leg.flight_number),
        )
        for leg in flight.legs
    ]


def build_tfs(filters: Any, *, travel_dates: list[str] | None = None) -> str:
    """Build the ``tfs`` URL parameter for ``filters``.

    Args:
        filters: A ``FlightSearchFilters`` or ``DateSearchFilters``. Both
            carry ``trip_type``, ``passenger_info``, ``flight_segments``,
            ``stops`` and ``seat_type``, which is all this encoder reads.
        travel_dates: Optional per-segment date overrides, used by the date
            sweep to reprice one segment set across a range without
            deep-copying the whole filter object per day.

    Returns:
        The base64url ``tfs`` value, unpadded, as Google's own URLs carry it.

    Raises:
        SearchUnsupportedError: For multi-city trips, which this transport
            cannot serve at all.

    """
    # Field 19 is the trip type. Multi-city is 3, but sending 2 (one-way)
    # makes Google ignore every segment past the first and serve the first
    # leg's one-way board, which decodes cleanly into wrong results; sending
    # 3 renders the right board in a browser but inlines no flight rows —
    # multi-city is fetched client-side through the RPC gated since 2026-08.
    if filters.trip_type == TripType.MULTI_CITY:
        raise SearchUnsupportedError(
            "Multi-city search is not available through the search-page transport: "
            "Google loads those results client-side through the gated RPC, so the "
            "page carries no rows to read. Search each leg separately. "
            "See github.com/punitarani/fli#223."
        )

    stops = filters.stops.value
    passengers = passenger_codes(filters.passenger_info)

    # Google reads airline codes and alliance names out of the same carrier
    # lists (segment fields 6 / 7). Sending airlines there, not just filtering
    # rows afterwards, lets Google back-fill the board with that airline's
    # flights and makes its price insights describe them (measured
    # 2026-11-24: excluding DL and B6 on JFK-LAX surfaced an Alaska flight the
    # unfiltered page never listed; a DL-only page priced its panel at $203 /
    # $100-355 against $199 / $85-200 unfiltered).
    carriers = [_iata(a) for a in (getattr(filters, "airlines", None) or [])] + [
        a.value for a in (getattr(filters, "alliances", None) or [])
    ]
    carriers_exclude = [_iata(a) for a in (getattr(filters, "airlines_exclude", None) or [])] + [
        a.value for a in (getattr(filters, "alliances_exclude", None) or [])
    ]
    layovers = getattr(filters, "layover_restrictions", None)

    segments = b""
    for index, segment in enumerate(filters.flight_segments):
        selected = segment.selected_flight
        segments += encode_tfs_segment(
            [_iata(entry[0]) for entry in segment.departure_airport],
            [_iata(entry[0]) for entry in segment.arrival_airport],
            travel_dates[index] if travel_dates else segment.travel_date,
            legs=_legs_of(selected) if selected is not None else (),
            # MaxStops.ANY (0) must leave the field out — writing 0 for it
            # would silently pin every search to non-stop.
            max_stops=stops - 1 if stops else None,
            carriers=carriers,
            carriers_exclude=carriers_exclude,
            layover_airports=[_iata(a) for a in (getattr(layovers, "airports", None) or [])],
            min_layover=getattr(layovers, "min_duration", None),
            max_layover=getattr(layovers, "max_duration", None),
        )

    bags = getattr(filters, "bags", None)
    checked = bags.checked_bags if bags is not None else 0
    if checked > MAX_PRICED_CHECKED_BAGS:
        logger.warning(
            "Google Flights prices at most %d checked bag; showing prices with %d, not %d",
            MAX_PRICED_CHECKED_BAGS,
            MAX_PRICED_CHECKED_BAGS,
            checked,
        )

    return encode_tfs_payload(
        segments,
        is_one_way=filters.trip_type == TripType.ONE_WAY,
        passengers=passengers,
        seat=filters.seat_type.value,
        carry_on_bags=int(bags.carry_on) if bags is not None else 0,
        checked_bags=checked,
        exclude_basic_economy=bool(getattr(filters, "exclude_basic_economy", False)),
    )


def page_url(
    tfs: str,
    currency: str | None = None,
    language: str | None = None,
    country: str | None = None,
) -> str:
    """Build the search-page URL for a ``tfs`` value and locale."""
    params = [f"tfs={tfs}", f"hl={language or 'en'}", f"gl={country or 'US'}"]
    if currency:
        params.append(f"curr={currency}")
    return f"{PAGE_URL}?{'&'.join(params)}"


def _payload_text(html: str) -> str | None:
    """Return the raw JSON text of the page's ``ds:1`` results, if present."""
    for match in _DS_BLOB.finditer(html):
        blob = match.group(1)
        key = _DS_KEY.search(blob)
        if not key or key.group(1) != "ds:1":
            continue
        data = _DS_DATA.search(blob)
        if data:
            return data.group(1)
    return None


def extract_payload(html: str) -> Any | None:
    """Pull the ``ds:1`` payload out of a rendered search page.

    Returns the same structure the RPC used to hand back, so callers can
    keep reading ``payload[2]`` / ``payload[3]`` for flight rows.
    """
    return _parse_payload(_payload_text(html))


def _parse_payload(text: str | None) -> Any | None:
    if text is None:
        return None
    try:
        return json.loads(text)
    except (ValueError, json.JSONDecodeError) as exc:
        # One concise line. This sits on the per-page path, which the retry
        # below runs up to three times and a date sweep runs once per date —
        # with no logging configured, `exc_info` here would put hundreds of
        # full tracebacks on stderr through `logging.lastResort`. The
        # traceback stays at DEBUG.
        logger.warning("ds:1 blob is not valid JSON: %s", exc)
        logger.debug("ds:1 blob decode failed", exc_info=True)
        return None


def extract_page_error(html: str) -> int | None:
    """Return the error code ``ds:1`` carries in place of results, if any."""
    for match in _DS_BLOB.finditer(html):
        blob = match.group(1)
        key = _DS_KEY.search(blob)
        if not key or key.group(1) != "ds:1":
            continue
        if _DS_DATA.search(blob) or not any(m in blob for m in _DS_ERROR_MARKERS):
            return None
        code = _DS_ERROR_CODE.search(blob)
        return int(code.group(1)) if code else 0
    return None


_VERIFICATION = "verification"
_UNSUPPORTED_REDIRECT = "unsupported"
_ERROR_RESPONSE = "error_response"

_NO_PAYLOAD_MESSAGES = {
    _VERIFICATION: (
        'Google served its "Verifying..." bot check instead of results on every attempt'
    ),
    _UNSUPPORTED_REDIRECT: (
        "Google redirected to /travel/flights/unsupported: it is treating this client "
        "as unsupported, so no retry can load results"
    ),
    _ERROR_RESPONSE: (
        "Google answered with an ErrorResponse instead of results on every attempt, "
        "which usually means this IP is being throttled; wait a few minutes or switch "
        "networks"
    ),
}


def _blocked_page_reason(response: Any) -> str | None:
    """Name why a page carried no ``ds:1`` payload, when it is a known shape."""
    # Match the final URL's path only: a query string (a consent page's
    # ``continue=``, say) can carry another URL that names either path.
    try:
        final_path = urlsplit(str(getattr(response, "url", "") or "")).path
    except ValueError:
        final_path = ""
    if "/sgsync" in final_path:
        return _VERIFICATION
    if "/travel/flights/unsupported" in final_path:
        return _UNSUPPORTED_REDIRECT
    for match in _DS_BLOB.finditer(getattr(response, "text", "") or ""):
        blob = match.group(1)
        key = _DS_KEY.search(blob)
        if key and key.group(1) == "ds:1" and "ErrorResponse" in blob:
            return _ERROR_RESPONSE
    return None


def fetch_payload(client: Any, url: str) -> Any | None:
    """Fetch a search page and return its ``ds:1`` payload, or ``None``.

    The single entry point both the flight search and the date sweep use, so
    the transient-page retry described at :data:`PAGE_FETCH_ATTEMPTS` applies
    identically to each. Only a 200 with no usable ``ds:1`` payload is retried;
    HTTP and network errors propagate on the first attempt exactly as before. A
    "Verifying..." page resets the client's cookies before the next attempt,
    and an ``/unsupported`` redirect is not retried. When every attempt hit the
    same known shape, or Google redirected to ``/unsupported``, one warning
    names it.

    Args:
        client: Anything with a ``get(url, **kwargs)`` returning a response
            with ``.text`` and ``.raise_for_status()`` (and optionally ``.url``
            and a ``_reset_cookies()`` method, as :class:`Client` has).
        url: The fully built search-page URL.

    Returns:
        The decoded payload, or ``None`` when no attempt carried one — the
        caller decides whether that is fatal.

    """
    cached = _parse_payload(_pacing.cache.get(url))
    if cached is not None:
        return cached

    reasons: list[str | None] = []
    # Whether a later attempt actually ran on cookies reset after a
    # "Verifying..." page: a client without the hook never gets fresh ones.
    reset_pending = False
    retried_with_fresh_cookies = False
    error_code = None
    for attempt in range(PAGE_FETCH_ATTEMPTS):
        retried_with_fresh_cookies = retried_with_fresh_cookies or reset_pending
        governor = _pacing.governor
        try:
            governor.acquire()
        except _pacing.PagesRefusedError as paused:
            raise SearchRejectedError(
                13,
                hint=(
                    "Google has refused several searches from this machine in a row, so "
                    f"fli has paused searches for {paused.retry_in:.0f}s rather than "
                    "prolong it. Try again after that."
                ),
                retryable=True,
            ) from paused
        try:
            response = client.get(url, impersonate="chrome", allow_redirects=True)
        except SearchHTTPError as exc:
            if exc.status_code == 429:
                governor.record_refusal()
            raise
        finally:
            governor.release()
        response.raise_for_status()
        text = _payload_text(response.text)
        payload = _parse_payload(text)
        if payload is not None:
            governor.record_success()
            _pacing.cache.put(url, text)
            if attempt:
                logger.info("Search page carried ds:1 on attempt %d", attempt + 1)
            return payload
        reason = _blocked_page_reason(response)
        reasons.append(reason)
        error_code = extract_page_error(response.text)
        # Both shapes are Google pushing back on this client: they slow the
        # governor down like an HTTP 429.
        if error_code is not None or reason == _VERIFICATION:
            governor.record_refusal()
        if reason == _UNSUPPORTED_REDIRECT:
            break
        if reason == _VERIFICATION:
            reset_cookies = getattr(client, "_reset_cookies", None)
            if callable(reset_cookies):
                reset_cookies()
                reset_pending = True
        # The shape goes here too, for every attempt including the last: a
        # mixed run is not named at WARNING below, so this is the only record
        # of what each attempt hit.
        if attempt + 1 < PAGE_FETCH_ATTEMPTS:
            # An ErrorResponse page clears with time, not fast retries.
            schedule = PAGE_ERROR_BACKOFF if error_code is not None else PAGE_RETRY_BACKOFF
            delay = schedule[min(attempt, len(schedule) - 1)]
            logger.debug(
                "Search page carried no ds:1 payload (attempt %d/%d, %s); retrying in %.1fs",
                attempt + 1,
                PAGE_FETCH_ATTEMPTS,
                reason or "unrecognised page",
                delay,
            )
            _sleep(delay)
        else:
            logger.debug(
                "Search page carried no ds:1 payload (attempt %d/%d, %s); giving up",
                attempt + 1,
                PAGE_FETCH_ATTEMPTS,
                reason or "unrecognised page",
            )
    if error_code is not None:
        # The last attempt was refused outright: a retryable rejection says
        # so, where None would read as a consent page or a dead route.
        raise SearchRejectedError(
            error_code,
            hint=(
                "Google's search page answered with an error instead of results. "
                "This comes in clusters, often after many searches in a short time; "
                "wait a minute and retry."
            ),
            retryable=True,
        )
    # The messages say "on every attempt", so name a shape only when every
    # attempt hit it; ``/unsupported`` ends the loop, so it stands on its own.
    last = reasons[-1] if reasons else None
    if last is not None and (last == _UNSUPPORTED_REDIRECT or set(reasons) == {last}):
        message = _NO_PAYLOAD_MESSAGES[last]
        if last == _VERIFICATION and retried_with_fresh_cookies:
            message += ", even with fresh cookies"
        logger.warning("No ds:1 payload: %s", message)
    return None


def unsupported_filters(filters: Any) -> list[str]:
    """Name the set filters this transport can neither encode nor emulate."""
    named = []
    for attr in _UNSUPPORTED:
        value = getattr(filters, attr, None)
        if value in (None, False, []):
            continue
        # Enum defaults (EmissionsFilter.ALL) are "unset" for our purposes.
        if getattr(value, "name", None) == "ALL":
            continue
        named.append(attr)
    return named


def has_client_side_filters(filters: Any) -> bool:
    """Whether ``filters`` include ones Google never sees.

    Price cap, maximum duration and departure windows are applied only by
    :func:`apply_client_side_filters`, so anything Google reports about the
    whole search — its "Price insights" panel, say — covers flights fli then
    hides. Airlines and alliances ride in the request and are excluded here.
    """
    price_limit = getattr(filters, "price_limit", None)
    return bool(
        getattr(filters, "max_duration", None)
        or getattr(price_limit, "max_price", None)
        or any(
            getattr(segment, "time_restrictions", None) is not None
            for segment in getattr(filters, "flight_segments", None) or []
        )
    )


def apply_client_side_filters(flights: list[Any], filters: Any) -> list[Any]:
    """Apply the filters ``tfs`` has no field for, to already-decoded rows.

    Google would have applied these server-side and back-filled the result
    list, so a filtered search returns fewer options here than the old RPC
    did — but every option it does return honours the filter.
    """
    airlines = {_iata(a) for a in (getattr(filters, "airlines", None) or [])}
    excluded = {_iata(a) for a in (getattr(filters, "airlines_exclude", None) or [])}
    max_duration = getattr(filters, "max_duration", None)
    price_limit = getattr(filters, "price_limit", None)
    max_price = getattr(price_limit, "max_price", None)

    # These rows describe whichever segment the caller is still choosing, not
    # necessarily the outbound one. `_expand_multi_leg` pins a segment by
    # setting its `selected_flight` and re-fetches, so the flights coming back
    # belong to the first segment that is still unpinned. Filtering a return
    # leg against the outbound window drops valid evening returns and keeps
    # invalid ones, silently and in the caller's favour-looking direction.
    active = next(
        (
            index
            for index, segment in enumerate(filters.flight_segments)
            if getattr(segment, "selected_flight", None) is None
        ),
        max(0, len(filters.flight_segments) - 1),
    )
    segments = filters.flight_segments
    window = getattr(segments[active], "time_restrictions", None) if segments else None

    out = []
    for flight in flights:
        carriers = {_iata(leg.airline) for leg in flight.legs}
        if airlines and not carriers & airlines:
            continue
        if excluded and carriers & excluded:
            continue
        if max_duration is not None and flight.duration and flight.duration > max_duration:
            continue
        if max_price is not None and flight.price and flight.price > max_price:
            continue
        if not _within_window(flight, window):
            continue
        out.append(flight)
    return out


def _within_window(flight: Any, restrictions: Any) -> bool:
    """Check a flight's departure/arrival hours against a segment's window.

    ``FlightResult.legs`` has no minimum length and ``parse_flight_row``
    happily returns a row whose ``detail[2]`` was empty, so an unguarded
    ``legs[0]`` here raises ``IndexError`` out of the whole search on one odd
    row. A flight with no legs has no departure time to judge, so it cannot
    satisfy a time window — drop it rather than crash.
    """
    if restrictions is None:
        return True
    if not flight.legs:
        return False
    departure = flight.legs[0].departure_datetime.hour
    arrival = flight.legs[-1].arrival_datetime.hour
    checks = (
        (getattr(restrictions, "earliest_departure", None), departure, "min"),
        (getattr(restrictions, "latest_departure", None), departure, "max"),
        (getattr(restrictions, "earliest_arrival", None), arrival, "min"),
        (getattr(restrictions, "latest_arrival", None), arrival, "max"),
    )
    for bound, actual, kind in checks:
        if bound is None:
            continue
        if kind == "min" and actual < bound:
            return False
        if kind == "max" and actual > bound:
            return False
    return True
