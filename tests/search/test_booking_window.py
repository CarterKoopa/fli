"""Google Flights' booking window (~330 days ahead) is enforced before any request.

Past the window Google serves a search page with no ``ds:1`` payload (and
Explore answers error 3), which used to surface as a misleading "consent page /
check FLI_SOCS_COOKIE" error and, in a date sweep, counted towards the circuit
breaker as if the client were blocked.
"""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest
from pydantic import ValidationError

from fli.models import (
    Airport,
    DateSearchFilters,
    FlightSegment,
    PassengerInfo,
    TripType,
)
from fli.models.google_flights.base import (
    MAX_DAYS_AHEAD,
    latest_searchable_date,
    utc_today,
)
from fli.models.google_flights.explore import ExploreSearchFilters
from tests.search.test_date_sweep import StubClient, _page, _row, _search_with


def _day(offset: int) -> str:
    return (utc_today() + timedelta(days=offset)).strftime("%Y-%m-%d")


def _segment(travel_date: str, *, reverse: bool = False) -> FlightSegment:
    a, b = (Airport.LAX, Airport.JFK) if reverse else (Airport.JFK, Airport.LAX)
    return FlightSegment(
        departure_airport=[[a, 0]], arrival_airport=[[b, 0]], travel_date=travel_date
    )


class TestModels:
    def test_last_day_of_the_window_is_accepted(self):
        assert _segment(_day(MAX_DAYS_AHEAD)).travel_date == _day(MAX_DAYS_AHEAD)

    def test_one_day_of_timezone_slack_is_accepted(self):
        assert latest_searchable_date() == utc_today() + timedelta(days=MAX_DAYS_AHEAD + 1)
        _segment(_day(MAX_DAYS_AHEAD + 1))

    def test_beyond_the_window_is_rejected_with_the_reason(self):
        with pytest.raises(ValidationError, match="booking window"):
            _segment(_day(MAX_DAYS_AHEAD + 2))

    def test_explore_rejects_beyond_the_window(self):
        with pytest.raises(ValidationError, match="booking window"):
            ExploreSearchFilters(origin=Airport.JFK, departure_date=_day(MAX_DAYS_AHEAD + 30))


def _one_way(first: int, last: int) -> DateSearchFilters:
    return DateSearchFilters(
        trip_type=TripType.ONE_WAY,
        passenger_info=PassengerInfo(adults=1),
        flight_segments=[_segment(_day(first))],
        from_date=_day(first),
        to_date=_day(last),
    )


class TestDateSweep:
    def test_dates_past_the_window_are_skipped_without_a_request(self, caplog):
        client = StubClient(_page([_row(150.0)]))
        first, last = MAX_DAYS_AHEAD - 2, MAX_DAYS_AHEAD + 5  # 8 dates, 4 inside
        with caplog.at_level(logging.WARNING, logger="fli.search.dates"):
            results = _search_with(client).search(_one_way(first, last))

        assert client.calls == 4
        assert results is not None and len(results) == 4
        warnings = [r.getMessage() for r in caplog.records if "booking window" in r.getMessage()]
        assert warnings == [
            f"Skipped 4 of 8 dates beyond Google Flights' booking window "
            f"(tickets are only sold about {MAX_DAYS_AHEAD} days ahead)"
        ]

    def test_skipped_dates_never_trip_the_breaker(self):
        """A mostly-out-of-window range is not a blocked client: no consent error."""
        client = StubClient(_page([_row(150.0)]))
        results = _search_with(client).search(_one_way(MAX_DAYS_AHEAD + 1, MAX_DAYS_AHEAD + 40))
        assert client.calls == 1
        assert results is not None and len(results) == 1

    def test_round_trip_return_past_the_window_is_skipped(self):
        client = StubClient(_page([_row(300.0)]))
        first, duration = MAX_DAYS_AHEAD - 5, 5
        filters = DateSearchFilters(
            trip_type=TripType.ROUND_TRIP,
            passenger_info=PassengerInfo(adults=1),
            flight_segments=[
                _segment(_day(first)),
                _segment(_day(first + duration), reverse=True),
            ],
            duration=duration,
            from_date=_day(first),
            to_date=_day(MAX_DAYS_AHEAD),
        )
        # Departures first..first+5; returns land at +5 days, so only the two
        # whose return is still on or before latest_searchable_date() price.
        results = _search_with(client).search(filters)
        assert client.calls == 2
        assert results is not None and len(results) == 2
