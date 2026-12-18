"""Response details: ticketing labels, compact form, notes, date-grid gaps, booking fallback."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta

import pytest

from fli.mcp.server import (
    DateSearchParams,
    FlightSearchParams,
    _execute_booking_options,
    _execute_date_search,
    _execute_flight_search,
)
from fli.models import Airline, Airport, FlightLeg, FlightResult, PriceInsights, PriceLevel
from fli.search.dates import DatePrice, SkippedDate
from fli.search.exceptions import SearchRejectedError


def _flight(airline, number, price, *, day=28, origin=Airport.JFK, dest=Airport.LAX):
    leg = FlightLeg(
        airline=airline,
        flight_number=number,
        departure_airport=origin,
        arrival_airport=dest,
        departure_datetime=datetime(2027, 1, day, 9, 5),
        arrival_datetime=datetime(2027, 1, day, 12, 20),
        duration=375,
    )
    return FlightResult(
        legs=[leg],
        price=price,
        currency="USD",
        duration=375,
        stops=0,
        checked_bags_included=0,
        carry_on_bags_included=1,
    )


def _back(airline, number, price):
    return _flight(airline, number, price, day=4, origin=Airport.LAX, dest=Airport.JFK)


INSIGHTS = PriceInsights(current_price=357, price_level=PriceLevel.TYPICAL, currency="USD")


def _fake(monkeypatch, results, *, unexpanded=0, rejected=False, wider=None):
    calls = {"search": [], "pages": 0}

    class Fake:
        price_insights = INSIGHTS
        sparse_passenger_mix = False
        unexpanded_outbounds = unexpanded
        baggage_policies = {
            "DL": "https://www.delta.com/bags",
            "WN": "https://www.southwest.com/bags",
            "UA": "https://www.united.com/bags",
        }

        def search(self, filters, top_n=5, **kwargs):
            calls["search"].append(top_n)
            if wider is not None and top_n == 10:
                return wider
            return results

        def fetch_page(self, filters, **kwargs):
            calls["pages"] += 1
            return None

        def build_flight_booking_url(self, *args, **kwargs):
            return "https://www.google.com/travel/flights/booking?tfs=x"

        def get_booking_options(self, *args, **kwargs):
            if rejected:
                raise SearchRejectedError(13)
            return []

    monkeypatch.setattr("fli.mcp.server.SearchFlights", Fake)
    return calls


def _rt(**kwargs):
    return FlightSearchParams(
        origin="JFK",
        destination="LAX",
        departure_date="2027-01-28",
        return_date="2027-02-04",
        fare_details=False,
        **kwargs,
    )


class TestTicketing:
    def test_a_no_interline_carrier_pairing_is_separate_tickets(self, monkeypatch):
        _fake(monkeypatch, [(_flight(Airline.WN, "394", 300), _back(Airline.DL, "499", 358))])
        result = _execute_flight_search(_rt())
        (flight,) = result["flights"]
        assert flight["mixed_airlines"] is True
        assert flight["separate_tickets"] is True
        assert any("two one-way tickets" in note for note in result["notes"])

    def test_allied_airlines_are_mixed_but_not_claimed_separate(self, monkeypatch):
        _fake(monkeypatch, [(_flight(Airline.AA, "1", 300), _back(Airline.AS, "2", 400))])
        (flight,) = _execute_flight_search(_rt())["flights"]
        assert flight["mixed_airlines"] is True
        assert "separate_tickets" not in flight

    def test_one_airline_both_ways_carries_no_labels(self, monkeypatch):
        _fake(monkeypatch, [(_flight(Airline.DL, "1", 300), _back(Airline.DL, "2", 357))])
        result = _execute_flight_search(_rt())
        assert "mixed_airlines" not in result["flights"][0]
        assert "notes" not in result


class TestResponseExtras:
    def test_baggage_policies_cover_only_airlines_in_the_results(self, monkeypatch):
        _fake(monkeypatch, [(_flight(Airline.DL, "1", 300), _back(Airline.DL, "2", 357))])
        assert _execute_flight_search(_rt())["baggage_policies"] == {
            "DL": "https://www.delta.com/bags"
        }

    def test_days_until_departure_is_filled_when_google_omits_it(self, monkeypatch):
        _fake(monkeypatch, [(_flight(Airline.DL, "1", 300), _back(Airline.DL, "2", 357))])
        departure = (datetime.now().date() + timedelta(days=40)).isoformat()
        params = _rt()
        params.departure_date = departure
        params.return_date = (datetime.now().date() + timedelta(days=47)).isoformat()
        assert _execute_flight_search(params)["price_insights"]["days_until_departure"] == 40

    def test_missing_pairings_are_reported(self, monkeypatch):
        _fake(
            monkeypatch,
            [(_flight(Airline.DL, "1", 300), _back(Airline.DL, "2", 357))],
            unexpanded=2,
        )
        notes = _execute_flight_search(_rt())["notes"]
        assert any("2 outbound option(s) failed to load" in note for note in notes)


def _many(n):
    return [
        (_flight(Airline.DL, str(i), 300 + i), _back(Airline.DL, str(1000 + i), 357 + i))
        for i in range(n)
    ]


class TestCompact:
    def test_large_responses_switch_to_compact_automatically(self, monkeypatch):
        _fake(monkeypatch, _many(150))
        result = _execute_flight_search(_rt())
        assert result["compact"] is True
        assert len(json.dumps(result, default=str)) < 60_000
        first = result["flights"][0]
        assert first["outbound"].startswith("DL0 JFK Thu Jan 28 09:05 -> LAX 12:20")
        assert first["return"].startswith("DL1000 LAX")
        assert "legs" not in first
        assert any("compact form" in note for note in result["notes"])

    def test_small_responses_stay_full(self, monkeypatch):
        _fake(monkeypatch, _many(3))
        result = _execute_flight_search(_rt())
        assert "compact" not in result
        assert "legs" in result["flights"][0]

    def test_compact_can_be_forced_either_way(self, monkeypatch):
        _fake(monkeypatch, _many(150))
        assert "legs" in _execute_flight_search(_rt(compact=False))["flights"][0]
        _fake(monkeypatch, _many(2))
        assert _execute_flight_search(_rt(compact=True))["compact"] is True

    def test_max_results_truncates_before_fare_details(self, monkeypatch):
        calls = _fake(monkeypatch, _many(30))
        params = _rt(max_results=4)
        params.fare_details = True
        result = _execute_flight_search(params)
        assert result["count"] == 4
        # Two checks x four distinct outbounds, not thirty.
        assert calls["pages"] == 8


class TestDateGrid:
    def test_skipped_dates_levels_and_insights_are_reported(self, monkeypatch):
        priced = DatePrice(
            date=(datetime(2027, 2, 24),),
            price=210,
            currency="USD",
            price_level=PriceLevel.HIGH,
            typical_low=85,
            typical_high=200,
        )

        class FakeDates:
            skipped_dates = [
                SkippedDate(date(2027, 2, 25), "failed", "SearchRejectedError: error 13"),
                SkippedDate(date(2027, 2, 26), "no_flights"),
            ]
            price_insights = INSIGHTS

            def search(self, filters, **kwargs):
                return [priced]

        monkeypatch.setattr("fli.mcp.server.SearchDates", FakeDates)
        result = _execute_date_search(
            DateSearchParams(
                origin="JFK", destination="LAX", start_date="2027-02-24", end_date="2027-02-26"
            )
        )
        (only,) = result["dates"]
        assert only["price_level"] == "high"
        assert only["typical_range"] == {"low": 85, "high": 200}
        assert [d["reason"] for d in result["skipped_dates"]] == ["failed", "no_flights"]
        assert "1 date(s) failed to load" in result["note"]
        assert result["price_insights"]["date"] == "2027-02-24"


class TestBookingOptionsFallback:
    def _params(self):
        return _rt()

    def test_rejection_still_returns_the_flight_link_and_fare(self, monkeypatch):
        _fake(
            monkeypatch,
            [(_flight(Airline.DL, "1", 300), _back(Airline.DL, "2", 357))],
            rejected=True,
        )
        result = _execute_booking_options(self._params(), ["DL1", "DL2"])
        assert result["success"] is False
        assert result["error_type"] == "rejected_error"
        assert result["selected_flight"]["booking_url"].startswith("https://")
        assert result["selected_flight"]["price"] == 357
        assert "booking_url" in result["note"]

    def test_unmatched_flight_triggers_one_wider_search(self, monkeypatch):
        wider = [
            (_flight(Airline.DL, "1", 300), _back(Airline.DL, "2", 357)),
            (_flight(Airline.UA, "7", 310), _back(Airline.UA, "8", 380)),
        ]
        calls = _fake(monkeypatch, wider[:1], wider=wider, rejected=True)
        result = _execute_booking_options(self._params(), ["UA7", "UA8"])
        assert calls["search"] == [5, 10]
        assert result["selected_flight"]["price"] == 380


@pytest.mark.parametrize("compact", [None, True])
def test_one_way_compact_line_has_no_return(monkeypatch, compact):
    _fake(monkeypatch, [_flight(Airline.DL, "771", 179)])
    params = FlightSearchParams(
        origin="JFK", destination="LAX", departure_date="2027-01-28", fare_details=False
    )
    params.compact = compact
    flight = _execute_flight_search(params)["flights"][0]
    if compact:
        assert flight["outbound"].endswith("| 6h15 | nonstop")
        assert "return" not in flight


class TestSeparateTickets:
    def _fake_with_one_ways(self, monkeypatch, round_trips, outbound, back):
        calls = {"one_way": 0}

        class Fake:
            price_insights = INSIGHTS
            sparse_passenger_mix = False
            unexpanded_outbounds = 0
            baggage_policies = {}

            def search(self, filters, top_n=5, **kwargs):
                if len(filters.flight_segments) == 2:
                    return round_trips
                calls["one_way"] += 1
                origin = filters.flight_segments[0].departure_airport[0][0]
                return outbound if origin == Airport.JFK else back

            def fetch_page(self, filters, **kwargs):
                return None

            def build_flight_booking_url(self, flight, **kwargs):
                first = flight[0] if isinstance(flight, tuple) else flight
                number = first.legs[0].flight_number
                return f"https://www.google.com/travel/flights/booking?tfs={number}"

        monkeypatch.setattr("fli.mcp.server.SearchFlights", Fake)
        return calls

    def test_cheapest_one_way_pairings_are_added_and_labeled(self, monkeypatch):
        calls = self._fake_with_one_ways(
            monkeypatch,
            [(_flight(Airline.DL, "1", 300), _back(Airline.DL, "2", 420))],
            [_flight(Airline.WN, "394", 150), _flight(Airline.DL, "5", 190)],
            [_back(Airline.DL, "499", 180), _back(Airline.UA, "7", 260)],
        )
        result = _execute_flight_search(_rt(separate_tickets=True))
        assert calls["one_way"] == 2
        first = result["flights"][0]
        assert first["price"] == 330  # WN394 + DL499, cheaper than the $420 ticket
        assert first["separate_tickets"] is True and first["mixed_airlines"] is True
        assert [t["flights"] for t in first["tickets"]] == [["WN394"], ["DL499"]]
        assert [t["price"] for t in first["tickets"]] == [150, 180]
        assert first["tickets"][0]["booking_url"].endswith("tfs=394")
        prices = [f["price"] for f in result["flights"]]
        assert prices == sorted(prices)
        assert any("two one-way tickets" in note for note in result["notes"])

    def test_pairs_span_airlines_and_skip_what_a_round_trip_already_beats(self, monkeypatch):
        self._fake_with_one_ways(
            monkeypatch,
            # Frontier both ways as one ticket: $150.
            [(_flight(Airline.F9, "1", 150), _back(Airline.F9, "2", 150))],
            # Frontier dominates each direction; only its cheapest counts.
            [
                _flight(Airline.F9, "1", 78),
                _flight(Airline.F9, "3", 80),
                _flight(Airline.WN, "9", 99),
            ],
            [_back(Airline.F9, "2", 78), _back(Airline.F9, "4", 79), _back(Airline.DL, "8", 120)],
        )
        result = _execute_flight_search(_rt(separate_tickets=True))
        separate = [f for f in result["flights"] if f.get("separate_tickets")]
        pairs = [tuple(t["flights"][0] for t in f["tickets"]) for f in separate]
        # F9+F9 one-ways ($156) lose to the $150 round-trip ticket and are dropped;
        # every airline mix is kept, one flight per airline each way.
        assert ("F91", "F92") not in pairs
        assert set(pairs) == {("F91", "DL8"), ("WN9", "F92"), ("WN9", "DL8")}

    def test_off_by_default(self, monkeypatch):
        calls = self._fake_with_one_ways(
            monkeypatch,
            [(_flight(Airline.DL, "1", 300), _back(Airline.DL, "2", 420))],
            [_flight(Airline.WN, "394", 150)],
            [_back(Airline.DL, "499", 180)],
        )
        result = _execute_flight_search(_rt())
        assert calls["one_way"] == 0
        assert len(result["flights"]) == 1

    def test_a_failed_direction_just_adds_nothing(self, monkeypatch):
        self._fake_with_one_ways(
            monkeypatch,
            [(_flight(Airline.DL, "1", 300), _back(Airline.DL, "2", 420))],
            [_flight(Airline.WN, "394", 150)],
            None,
        )
        result = _execute_flight_search(_rt(separate_tickets=True))
        assert [f["price"] for f in result["flights"]] == [420]


class TestInsightsScope:
    def test_scope_names_route_trip_airlines_and_cabin(self, monkeypatch):
        _fake(monkeypatch, [(_flight(Airline.DL, "1", 300), _back(Airline.DL, "2", 357))])
        scope = _execute_flight_search(_rt(airlines=["DL"]))["price_insights"]["scope"]
        assert scope == {
            "route": "JFK->LAX",
            "trip": "round_trip",
            "departure_date": "2027-01-28",
            "return_date": "2027-02-04",
            "airlines": ["DL"],
            "cabin": "ECONOMY",
        }

    def test_scope_reports_travellers_and_stops_when_set(self, monkeypatch):
        _fake(monkeypatch, [(_flight(Airline.DL, "1", 300), _back(Airline.DL, "2", 357))])
        scope = _execute_flight_search(_rt(passengers=2, max_stops="NON_STOP"))["price_insights"][
            "scope"
        ]
        assert scope["travellers"] == 2
        assert scope["max_stops"] == "NON_STOP"
