"""search_flights surfaces included bags, fare details, price insights, pairing prices."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from fli.mcp.server import FlightSearchParams, _execute_flight_search
from fli.models import (
    Airline,
    Airport,
    BookingWindow,
    FlightLeg,
    FlightResult,
    PriceInsights,
    PriceLevel,
    PricePoint,
)


def _flight(number, price, *, day=20, origin=Airport.JFK, dest=Airport.LAX, carry_on=1, checked=0):
    leg = FlightLeg(
        airline=Airline.B6,
        flight_number=number,
        departure_airport=origin,
        arrival_airport=dest,
        departure_datetime=datetime(2027, 1, day, 9),
        arrival_datetime=datetime(2027, 1, day, 12),
        duration=360,
    )
    return FlightResult(
        legs=[leg],
        price=price,
        currency="USD",
        duration=360,
        stops=0,
        checked_bags_included=checked,
        carry_on_bags_included=carry_on,
    )


INSIGHTS = PriceInsights(
    current_price=179,
    price_level=PriceLevel.TYPICAL,
    typical_low=70,
    typical_high=210,
    history=[
        PricePoint(date=date(2026, 11, 20), price=144),
        PricePoint(date=date(2026, 11, 24), price=179),
    ],
    booking_window=BookingWindow(
        start_date=date(2026, 10, 2),
        end_date=date(2026, 12, 31),
        days_before_departure_start=110,
        days_before_departure_end=20,
        average_savings=26,
    ),
    days_until_departure=57,
    currency="USD",
)


@pytest.fixture
def fake_search(monkeypatch):
    """Patch the MCP's SearchFlights; base search vs. fare/bag re-prices by filter."""
    calls = []

    class Fake:
        price_insights = INSIGHTS
        sparse_passenger_mix = False

        def search(self, filters, **kwargs):
            calls.append(filters)
            round_trip = len(filters.flight_segments) == 2
            bump, checked = 0, 0
            if filters.exclude_basic_economy:
                bump = 50
            elif filters.bags is not None and filters.bags.checked_bags:
                # Google reports a bag it priced in as included on the row.
                bump, checked = 35, 1
            if round_trip:
                return [
                    (
                        _flight("1", 238 + bump, checked=checked),
                        _flight(
                            "2",
                            344 + bump,
                            day=27,
                            origin=Airport.LAX,
                            dest=Airport.JFK,
                            checked=checked,
                        ),
                    )
                ]
            return [_flight("123", 179 + bump, checked=checked)]

        def fetch_page(self, filters, **kwargs):
            rows = self.search(filters, **kwargs)
            if filters.flight_segments[0].selected_flight is None:
                return rows
            return [ret for _, ret in rows]

        baggage_policies = {"B6": "https://www.jetblue.com/bags"}
        unexpanded_outbounds = 0

        def build_flight_booking_url(self, *args, **kwargs):
            return "https://example.invalid/booking"

    monkeypatch.setattr("fli.mcp.server.SearchFlights", Fake)
    return calls


def _params(**kwargs):
    return FlightSearchParams(
        origin="JFK", destination="LAX", departure_date="2027-01-20", **kwargs
    )


def test_one_way_response_carries_bags_fare_and_insights(fake_search):
    result = _execute_flight_search(_params())

    assert result["success"] is True
    (flight,) = result["flights"]
    assert flight["bags_included"] == {"carry_on": 1, "checked": 0}
    assert flight["fare"] == {
        "basic_economy": True,
        "price_without_basic": 229.0,
        "upgrade_cost": 50.0,
        "checked_bag_fee": 35.0,
    }

    insights = result["price_insights"]
    assert insights["price_level"] == "typical"
    assert insights["typical_range"] == {"low": 70, "high": 210}
    assert insights["history"][0] == {"date": "2026-11-20", "price": 144}
    assert insights["cheapest_time_to_book"]["end_date"] == "2026-12-31"
    assert insights["cheapest_time_to_book"]["days_before_departure"] == [110, 20]
    assert "USD 179 is typical" in insights["summary"]
    assert "USD 144 on 2026-11-20" in insights["summary"]
    assert "2026-12-31" in insights["summary"]
    # Base search + no-basic + checked-bag (every fare includes a carry-on).
    assert len(fake_search) == 3


def test_fare_details_off_runs_a_single_search(fake_search):
    result = _execute_flight_search(_params(fare_details=False))
    assert "fare" not in result["flights"][0]
    assert "bags_included" in result["flights"][0]
    assert len(fake_search) == 1


def test_round_trip_price_is_the_pairing_total(fake_search):
    result = _execute_flight_search(_params(return_date="2027-01-27"))
    (flight,) = result["flights"]
    assert flight["price"] == 344
    assert flight["fare"]["upgrade_cost"] == 50


def test_insights_note_when_fli_filters_rows_google_never_saw(fake_search):
    plain = _execute_flight_search(_params(fare_details=False))
    assert "note" not in plain["price_insights"]

    # Airlines ride in the request, so Google's panel already reflects them.
    by_airline = _execute_flight_search(_params(fare_details=False, airlines=["B6"]))
    assert "note" not in by_airline["price_insights"]

    by_time = _execute_flight_search(_params(fare_details=False, departure_window="6-12"))
    assert "applied afterwards" in by_time["price_insights"]["note"]
