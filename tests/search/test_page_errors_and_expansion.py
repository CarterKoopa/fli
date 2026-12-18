"""Error-13 search pages, server-side airline filters, and partial round trips."""

from __future__ import annotations

import base64
from datetime import datetime
from typing import Any

import pytest

from fli.models import (
    Airline,
    Airport,
    FlightLeg,
    FlightResult,
    FlightSearchFilters,
    FlightSegment,
    PassengerInfo,
    TripType,
)
from fli.search import _tfs as tfs_module
from fli.search._tfs import build_tfs, extract_page_error, extract_payload, fetch_payload
from fli.search.exceptions import SearchParseError, SearchRejectedError
from fli.search.flights import SearchFlights

# The shape Google served on 2026-11-24 when its server-side search was refused:
# ds:1 holds an ErrorResponse and no sideChannel.
ERROR_PAGE = (
    "<script>AF_initDataCallback({key: 'ds:0', hash: '1', data:[1], sideChannel: {}});</script>"
    "<script>AF_initDataCallback({key: 'ds:1',  data:[13,null,"
    '[["type.googleapis.com/travel.frontend.flights.ErrorResponse",'
    '[[null,[[1,2,3],null,null,null,null,[[0]]],0,"x","y"],0]]]],'
    "errorHasStatus: true,});</script>"
)
GOOD_PAGE = (
    "<script>AF_initDataCallback({key: 'ds:1', hash: '9', data:[null,null,null,null],"
    " sideChannel: {}});</script>"
)


class _Response:
    def __init__(self, text: str):
        self.text = text

    def raise_for_status(self) -> None:
        return None


class _Pages:
    def __init__(self, *pages: str):
        self.pages = list(pages)
        self.calls = 0

    def get(self, url: str, **kwargs: Any) -> _Response:
        self.calls += 1
        return _Response(self.pages[min(self.calls - 1, len(self.pages) - 1)])


@pytest.fixture
def slept(monkeypatch):
    delays: list[float] = []
    monkeypatch.setattr(tfs_module, "_sleep", delays.append)
    return delays


class TestErrorPages:
    def test_error_code_is_read_from_an_error_page(self):
        assert extract_payload(ERROR_PAGE) is None
        assert extract_page_error(ERROR_PAGE) == 13

    def test_a_good_page_has_no_error(self):
        assert extract_page_error(GOOD_PAGE) is None

    def test_error_pages_get_the_longer_schedule_then_a_retryable_rejection(self, slept):
        client = _Pages(ERROR_PAGE)
        with pytest.raises(SearchRejectedError) as excinfo:
            fetch_payload(client, "https://example.invalid")
        assert excinfo.value.retryable is True
        assert excinfo.value.code == 13
        assert "consent" not in str(excinfo.value).lower()
        assert client.calls == tfs_module.PAGE_FETCH_ATTEMPTS
        assert slept == list(tfs_module.PAGE_ERROR_BACKOFF)

    def test_an_error_page_then_a_good_one_recovers(self, slept):
        client = _Pages(ERROR_PAGE, GOOD_PAGE)
        assert fetch_payload(client, "https://example.invalid") is not None
        assert client.calls == 2

    def test_a_blob_less_page_still_returns_none_for_the_consent_path(self, slept):
        client = _Pages("<html>consent</html>")
        assert fetch_payload(client, "https://example.invalid") is None
        assert slept == list(tfs_module.PAGE_RETRY_BACKOFF)


def _filters(**kwargs) -> FlightSearchFilters:
    return FlightSearchFilters(
        passenger_info=PassengerInfo(adults=1),
        flight_segments=[
            FlightSegment(
                departure_airport=[[Airport.JFK, 0]],
                arrival_airport=[[Airport.LAX, 0]],
                travel_date="2027-01-28",
            )
        ],
        **kwargs,
    )


def _decode(tfs: str) -> bytes:
    return base64.urlsafe_b64decode(tfs + "=" * (-len(tfs) % 4))


class TestAirlinesRideInTheRequest:
    def test_included_airlines_use_the_carrier_include_field(self):
        raw = _decode(build_tfs(_filters(airlines=[Airline.DL])))
        assert b"\x32\x02DL" in raw  # segment field 6

    def test_excluded_airlines_use_the_carrier_exclude_field(self):
        raw = _decode(build_tfs(_filters(airlines_exclude=[Airline.DL, Airline.B6])))
        assert b"\x3a\x02DL" in raw and b"\x3a\x02B6" in raw  # segment field 7

    def test_only_price_duration_and_time_filters_count_as_client_side(self):
        from fli.models import TimeRestrictions

        assert not tfs_module.has_client_side_filters(_filters(airlines=[Airline.DL]))
        windowed = _filters()
        windowed.flight_segments[0].time_restrictions = TimeRestrictions(
            earliest_departure=6, latest_departure=12
        )
        assert tfs_module.has_client_side_filters(windowed)


def _flight(number: str, day: int = 28) -> FlightResult:
    leg = FlightLeg(
        airline=Airline.B6,
        flight_number=number,
        departure_airport=Airport.JFK,
        arrival_airport=Airport.LAX,
        departure_datetime=datetime(2027, 1, day, 9),
        arrival_datetime=datetime(2027, 1, day, 12),
        duration=360,
    )
    return FlightResult(legs=[leg], price=300, duration=360, stops=0)


class TestPartialRoundTrips:
    def _round_trip(self) -> FlightSearchFilters:
        filters = _filters()
        filters.trip_type = TripType.ROUND_TRIP
        filters.flight_segments.append(
            FlightSegment(
                departure_airport=[[Airport.LAX, 0]],
                arrival_airport=[[Airport.JFK, 0]],
                travel_date="2027-02-04",
            )
        )
        return filters

    def test_one_failed_return_page_drops_only_its_pairings(self, monkeypatch):
        outbounds = [_flight("1"), _flight("2"), _flight("3")]

        def fake_fetch(self, filters, **kwargs):
            selected = filters.flight_segments[0].selected_flight
            if selected is None:
                return outbounds
            if selected.legs[0].flight_number == "2":
                raise SearchRejectedError(13, retryable=True)
            return [_flight("9", day=4)]

        monkeypatch.setattr(SearchFlights, "_fetch_flights", fake_fetch)
        search = SearchFlights()
        combos = search.search(self._round_trip(), top_n=3)
        assert [c[0].legs[0].flight_number for c in combos] == ["1", "3"]
        assert search.unexpanded_outbounds == 1

    def test_every_return_page_failing_is_still_an_error(self, monkeypatch):
        def fake_fetch(self, filters, **kwargs):
            if filters.flight_segments[0].selected_flight is None:
                return [_flight("1"), _flight("2")]
            raise SearchParseError("no payload")

        monkeypatch.setattr(SearchFlights, "_fetch_flights", fake_fetch)
        with pytest.raises(SearchParseError):
            SearchFlights().search(self._round_trip(), top_n=2)


class TestRobustExtraction:
    """The ds:1 JSON is decoded in place, so its contents cannot cut it short."""

    def test_data_containing_a_callback_terminator_still_parses(self):
        page = (
            "<script>AF_initDataCallback({key: 'ds:1', hash: '9', "
            'data:[null,["fare note: see terms});", 1]], sideChannel: {}});</script>'
        )
        assert extract_payload(page) == [None, ["fare note: see terms});", 1]]
        assert extract_page_error(page) is None

    def test_an_error_page_mentioning_results_text_is_still_an_error(self):
        assert extract_payload(ERROR_PAGE) is None
        assert extract_page_error(ERROR_PAGE) == 13

    def test_other_callbacks_are_ignored(self):
        page = (
            "<script>AF_initDataCallback({key: 'ds:0', data:[1], sideChannel: {}});</script>"
            + GOOD_PAGE
        )
        assert extract_payload(page) == [None, None, None, None]
