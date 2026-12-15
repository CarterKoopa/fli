"""Price insights, included bags, fare details, and round-trip pairing prices.

Fixtures ``price_insights_jfk_lax_2027_01_20_*.json`` are ``ds:1[5]`` exactly
as Google served it on 2026-11-24, when the rendered panel read "The cheapest
time to book is usually now, until Dec 31 ... about 1-4 months before
takeoff ... $26 cheaper on average", "$179 is typical", "$70-$210".
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import pytest

from fli.models import (
    Airline,
    Airport,
    BagsFilter,
    FlightLeg,
    FlightResult,
    FlightSearchFilters,
    FlightSegment,
    PassengerInfo,
    PriceLevel,
    SeatType,
    SortBy,
    TripType,
)
from fli.search import fares as fares_module
from fli.search._decoders import parse_flight_row, parse_price_insights
from fli.search.fares import fetch_fare_details, itinerary_key, itinerary_price
from tests.search.test_parse_flights_data import _leg, _row

FIXTURES = Path(__file__).parent / "fixtures"


def _insights_payload(name: str) -> list:
    block = json.loads((FIXTURES / f"price_insights_jfk_lax_2027_01_20_{name}.json").read_text())
    return [None, None, None, None, None, block]


# ---------------------------------------------------------------------------
# Price insights
# ---------------------------------------------------------------------------


class TestPriceInsights:
    def test_one_way_panel_matches_what_the_page_rendered(self):
        insights = parse_price_insights(_insights_payload("oneway"), "USD")

        assert insights.current_price == 179
        assert insights.price_level == PriceLevel.TYPICAL
        assert (insights.typical_low, insights.typical_high) == (70, 210)
        assert insights.currency == "USD"
        assert insights.days_until_departure == 57

        window = insights.booking_window
        assert window.start_date == date(2026, 10, 2)
        assert window.end_date == date(2026, 12, 31)
        assert (window.days_before_departure_start, window.days_before_departure_end) == (110, 20)
        assert window.average_savings == 26

    def test_history_is_one_point_per_day_ending_on_the_capture_date(self):
        history = parse_price_insights(_insights_payload("oneway")).history
        assert len(history) == 61
        assert history[0].date == date(2026, 9, 25)
        assert history[-1].date == date(2026, 11, 24)
        assert history[-1].price == 179
        days = [point.date for point in history]
        assert all((b - a).days == 1 for a, b in zip(days, days[1:], strict=False))

    def test_round_trip_panel_has_no_booking_window(self):
        insights = parse_price_insights(_insights_payload("roundtrip"))
        assert insights.current_price == 357
        assert insights.price_level == PriceLevel.HIGH  # 357 sits above 140-355
        assert insights.booking_window is None
        assert len(insights.history) == 61

    @pytest.mark.parametrize(
        ("code", "level"),
        [
            (1, PriceLevel.LOW),
            (2, PriceLevel.TYPICAL),
            (4, PriceLevel.TYPICAL),
            (5, PriceLevel.HIGH),
        ],
    )
    def test_level_codes(self, code, level):
        payload = _insights_payload("oneway")
        payload[5][0] = code
        assert parse_price_insights(payload).price_level == level

    @pytest.mark.parametrize(
        "payload",
        [None, [], [None] * 5, [None] * 6, [None, None, None, None, None, "x"], [0] * 6],
    )
    def test_absent_or_odd_panels_decode_to_none(self, payload):
        assert parse_price_insights(payload) is None

    def test_odd_slots_inside_the_panel_are_skipped_not_raised(self):
        payload = _insights_payload("oneway")
        payload[5][10][0][3] = ["not", "a", "point"]
        payload[5][13][0] = "garbage"
        insights = parse_price_insights(payload)
        assert len(insights.history) == 60
        assert insights.booking_window is None
        assert insights.days_until_departure == 57


# ---------------------------------------------------------------------------
# Included bags on each row
# ---------------------------------------------------------------------------


class TestBagsIncluded:
    def _row_with(self, bags_slot):
        row = _row(legs=[_leg(dep_iata="JFK", arr_iata="LAX")])
        row[4] = bags_slot
        return parse_flight_row(row)

    def test_reads_checked_then_carry_on(self):
        # "1 carry-on bag included. 2 checked bags included." on the page.
        result = self._row_with([None, None, 1, None, 1, 1, [2, 1]])
        assert (result.checked_bags_included, result.carry_on_bags_included) == (2, 1)

    def test_basic_fare_without_a_carry_on(self):
        result = self._row_with([None, None, 3, None, 4, 0, [0, 0]])
        assert (result.checked_bags_included, result.carry_on_bags_included) == (0, 0)

    @pytest.mark.parametrize("slot", [None, [], [None] * 6, [None] * 6 + ["x"]])
    def test_missing_slot_is_unknown(self, slot):
        result = self._row_with(slot)
        assert (result.checked_bags_included, result.carry_on_bags_included) == (None, None)


# ---------------------------------------------------------------------------
# Fare details
# ---------------------------------------------------------------------------


def _flight(number: str, price: float | None, *, airline=Airline.B6, carry_on=1, day=20):
    leg = FlightLeg(
        airline=airline,
        flight_number=number,
        departure_airport=Airport.JFK,
        arrival_airport=Airport.LAX,
        departure_datetime=datetime(2027, 1, day, 9),
        arrival_datetime=datetime(2027, 1, day, 12),
        duration=360,
    )
    return FlightResult(
        legs=[leg], price=price, duration=360, stops=0, carry_on_bags_included=carry_on
    )


def _filters(**kwargs) -> FlightSearchFilters:
    return FlightSearchFilters(
        passenger_info=PassengerInfo(adults=1),
        flight_segments=[
            FlightSegment(
                departure_airport=[[Airport.JFK, 0]],
                arrival_airport=[[Airport.LAX, 0]],
                travel_date="2027-01-20",
            )
        ],
        **kwargs,
    )


class FakeSearch:
    """Stands in for SearchFlights: prices each variant from a lookup table."""

    calls: list[FlightSearchFilters]

    def __init__(self, table, *, fail=(), unpriced=()):
        """Serve ``table[variant]`` per search; raise for variants in ``fail``.

        Bag variants named in ``unpriced`` keep their rows' included-bag
        counts, as Google does for an airline whose fee it does not know.
        """
        self.table = table
        self.fail = fail
        self.unpriced = unpriced
        self.calls = []

    def __call__(self):
        return self

    def fetch_page(self, filters, **kwargs):
        """Serve one page: the variant's rows, or one outbound's return rows."""
        rows = self.search(filters, **kwargs)
        selected = filters.flight_segments[0].selected_flight
        if selected is None or rows is None:
            return rows
        key = itinerary_key(selected)
        return [ret for out, ret in rows if itinerary_key(out) == key]

    def search(self, filters, **kwargs):
        self.calls.append(filters)
        # Bag variants keep the caller's own exclude_basic_economy, so they
        # are recognised by their bags first.
        if filters.bags is not None and filters.bags.checked_bags:
            name = "checked_bag"
        elif filters.bags is not None and filters.bags.carry_on:
            name = "carry_on"
        elif filters.exclude_basic_economy:
            name = "no_basic"
        else:
            name = "base"
        if name in self.fail:
            raise RuntimeError(f"{name} blew up")
        found = self.table.get(name)
        if name in ("checked_bag", "carry_on") and found and name not in self.unpriced:
            # A real bag re-price reports the bag as included on every row.
            field = "checked_bags_included" if name == "checked_bag" else "carry_on_bags_included"
            found = [_with_bag(itinerary, field) for itinerary in found]
        return found


def _with_bag(itinerary, field):
    segments = (itinerary,) if isinstance(itinerary, FlightResult) else itinerary
    bagged = tuple(s.model_copy(update={field: 1}) for s in segments)
    return bagged[0] if isinstance(itinerary, FlightResult) else bagged


class TestFetchFareDetails:
    def test_basic_fare_upgrade_and_bag_fee(self):
        base = [_flight("123", 179), _flight("771", 199, airline=Airline.DL)]
        fake = FakeSearch(
            {
                "no_basic": [_flight("123", 229), _flight("771", 199, airline=Airline.DL)],
                "checked_bag": [_flight("123", 229), _flight("771", 234, airline=Airline.DL)],
            }
        )
        jetblue, delta = fetch_fare_details(_filters(), base, search_factory=fake)

        assert jetblue.basic_economy is True
        assert (jetblue.price_without_basic, jetblue.upgrade_cost) == (229, 50)
        assert jetblue.checked_bag_fee == 50
        # The fare includes a carry-on (bags_included says so); no fee to report.
        assert jetblue.carry_on_fee is None
        assert jetblue.carry_on_requires_upgrade is None

        assert delta.basic_economy is False
        assert delta.upgrade_cost == 0
        assert delta.checked_bag_fee == 35
        # Every fare includes a carry-on, so no carry-on search was needed.
        assert len(fake.calls) == 2

    def test_a_fare_without_a_carry_on_reports_the_upgrade_not_a_fee(self):
        """United basic: bringing a carry-on means buying the next fare up."""
        base = [_flight("1227", 173, airline=Airline.UA, carry_on=0)]
        fake = FakeSearch(
            {
                "no_basic": [_flight("1227", 233, airline=Airline.UA)],
                "carry_on": [_flight("1227", 233, airline=Airline.UA, carry_on=1)],
            }
        )
        (united,) = fetch_fare_details(_filters(), base, search_factory=fake)
        assert united.upgrade_cost == 60
        assert united.carry_on_requires_upgrade is True
        assert united.carry_on_fee is None

    def test_carry_on_search_only_runs_when_a_fare_lacks_one(self):
        base = [_flight("1227", 173, airline=Airline.UA, carry_on=0)]
        fake = FakeSearch({"carry_on": [_flight("1227", 238, airline=Airline.UA, carry_on=1)]})
        (united,) = fetch_fare_details(_filters(), base, search_factory=fake)
        # No non-basic price to compare against: a carry-on price alone cannot
        # say whether it bought a bag or a better fare, so neither is claimed.
        assert united.carry_on_fee is None
        assert united.carry_on_requires_upgrade is None
        assert len(fake.calls) == 3

    def test_a_carry_on_priced_near_the_upgrade_is_the_upgrade(self):
        """Live: a United pairing's carry-on re-price came out $120, its upgrade $110."""
        base = [_flight("2348", 300, airline=Airline.UA, carry_on=0)]
        fake = FakeSearch(
            {
                "no_basic": [_flight("2348", 410, airline=Airline.UA)],
                "carry_on": [_flight("2348", 420, airline=Airline.UA, carry_on=1)],
            }
        )
        (united,) = fetch_fare_details(_filters(), base, search_factory=fake)
        assert united.carry_on_requires_upgrade is True
        assert united.carry_on_fee is None

    def test_a_carry_on_clearly_cheaper_than_the_upgrade_is_a_fee(self):
        base = [_flight("1", 100, airline=Airline.NK, carry_on=0)]
        fake = FakeSearch(
            {
                "no_basic": [_flight("1", 190, airline=Airline.NK)],
                "carry_on": [_flight("1", 145, airline=Airline.NK, carry_on=1)],
            }
        )
        (spirit,) = fetch_fare_details(_filters(), base, search_factory=fake)
        assert spirit.carry_on_requires_upgrade is False
        assert spirit.carry_on_fee == 45

    def test_a_bag_google_could_not_price_is_unknown_not_free(self):
        """Frontier: the bag re-price keeps the price and still shows 0 checked bags."""
        base = [_flight("3347", 161, airline=Airline.F9, carry_on=0)]
        fake = FakeSearch(
            {
                "checked_bag": [_flight("3347", 161, airline=Airline.F9, carry_on=0)],
                "carry_on": [_flight("3347", 201, airline=Airline.F9, carry_on=0)],
            },
            unpriced=("checked_bag",),
        )
        (detail,) = fetch_fare_details(_filters(), base, search_factory=fake)
        assert detail.checked_bag_fee is None

    def test_flight_missing_from_a_variant_is_unknown_not_zero(self):
        fake = FakeSearch({"no_basic": [], "checked_bag": [_flight("999", 300)]})
        (detail,) = fetch_fare_details(_filters(), [_flight("123", 179)], search_factory=fake)
        assert detail.basic_economy is None
        assert detail.upgrade_cost is None
        assert detail.checked_bag_fee is None

    @pytest.fixture(autouse=True)
    def _no_retry_delay(self, monkeypatch):
        self.slept = []
        monkeypatch.setattr(fares_module, "_sleep", self.slept.append)

    def test_a_variant_that_fails_once_is_retried(self):
        class Flaky(FakeSearch):
            def search(self, filters, **kwargs):
                if filters.exclude_basic_economy and not getattr(self, "failed", False):
                    self.failed = True
                    raise RuntimeError("payload-less page")
                return super().search(filters, **kwargs)

        fake = Flaky({"no_basic": [_flight("123", 229)], "checked_bag": [_flight("123", 229)]})
        (detail,) = fetch_fare_details(_filters(), [_flight("123", 179)], search_factory=fake)
        assert detail.upgrade_cost == 50
        assert self.slept == [fares_module.VARIANT_RETRY_DELAY]

    def test_a_failed_variant_costs_only_its_own_fields(self, caplog):
        fake = FakeSearch({"checked_bag": [_flight("123", 229)]}, fail=("no_basic",))
        (detail,) = fetch_fare_details(_filters(), [_flight("123", 179)], search_factory=fake)
        assert detail.basic_economy is None
        assert detail.checked_bag_fee == 50
        assert "no_basic" in caplog.text
        assert len(self.slept) == 1  # one retry, then it gave up

    def test_a_cheaper_variant_price_is_not_reported_as_a_negative_fee(self):
        fake = FakeSearch({"no_basic": [_flight("123", 150)], "checked_bag": [_flight("123", 170)]})
        (detail,) = fetch_fare_details(_filters(), [_flight("123", 179)], search_factory=fake)
        assert detail.upgrade_cost is None
        assert detail.checked_bag_fee is None

    def test_no_basic_check_outside_economy(self):
        fake = FakeSearch({"checked_bag": [_flight("123", 900)]})
        (detail,) = fetch_fare_details(
            _filters(seat_type=SeatType.BUSINESS), [_flight("123", 900)], search_factory=fake
        )
        assert detail.basic_economy is None
        assert detail.checked_bag_fee == 0
        assert all(not f.exclude_basic_economy for f in fake.calls)

    def test_already_excluding_basic_means_not_basic(self):
        fake = FakeSearch({"checked_bag": [_flight("123", 279)]})
        (detail,) = fetch_fare_details(
            _filters(exclude_basic_economy=True), [_flight("123", 229)], search_factory=fake
        )
        assert detail.basic_economy is False
        assert detail.checked_bag_fee == 50
        # Only the bag search ran, and it kept the caller's basic exclusion.
        assert len(fake.calls) == 1
        assert fake.calls[0].exclude_basic_economy is True

    def test_already_pricing_a_checked_bag_skips_the_bag_check(self):
        fake = FakeSearch({"no_basic": [_flight("123", 279)]})
        (detail,) = fetch_fare_details(
            _filters(bags=BagsFilter(checked_bags=1)), [_flight("123", 229)], search_factory=fake
        )
        assert detail.checked_bag_fee is None
        assert len(fake.calls) == 1

    def test_variants_do_not_mutate_the_callers_filters(self):
        filters = _filters()
        fetch_fare_details(filters, [_flight("123", 179)], search_factory=FakeSearch({}))
        assert filters.exclude_basic_economy is False
        assert filters.bags is None

    def test_round_trip_compares_pairing_totals(self):
        out, back = _flight("1", 238), _flight("2", 344, day=27)
        fake = FakeSearch(
            {
                "no_basic": [(_flight("1", 300), _flight("2", 444, day=27))],
                "checked_bag": [(_flight("1", 300), _flight("2", 444, day=27))],
            }
        )
        filters = _filters()
        filters.trip_type = TripType.ROUND_TRIP
        (detail,) = fetch_fare_details(filters, [(out, back)], search_factory=fake)
        assert detail.price_without_basic == 444
        assert detail.upgrade_cost == 100
        # The very return page behind the pairing was re-fetched, outbound selected.
        assert {itinerary_key(f.flight_segments[0].selected_flight) for f in fake.calls} == {
            itinerary_key(out)
        }

    def test_round_trip_bag_fee_counts_when_the_return_row_prices_the_bag(self):
        """The outbound comes from the original search and never shows the bag."""
        out = _flight("1", 238)  # checked_bags_included is None: not re-priced
        fake = FakeSearch(
            {"no_basic": [], "checked_bag": [(_flight("1", 238), _flight("2", 444, day=27))]}
        )
        filters = _filters()
        filters.trip_type = TripType.ROUND_TRIP
        (detail,) = fetch_fare_details(
            filters, [(out, _flight("2", 344, day=27))], search_factory=fake
        )
        assert detail.checked_bag_fee == 100

    def test_round_trip_refetches_one_return_page_per_outbound(self):
        out_a, out_b = _flight("1", 238), _flight("3", 247)
        back = _flight("2", 344, day=27)
        results = [(out_a, back), (out_a, _flight("4", 400, day=27)), (out_b, back)]
        fake = FakeSearch({"no_basic": [], "checked_bag": []})
        filters = _filters()
        filters.trip_type = TripType.ROUND_TRIP
        fetch_fare_details(filters, results, search_factory=fake)
        # Two variants x two distinct outbounds, and no outbound-listing pages.
        assert len(fake.calls) == 4
        assert all(f.flight_segments[0].selected_flight is not None for f in fake.calls)

    def test_empty_results_need_no_searches(self):
        fake = FakeSearch({})
        assert fetch_fare_details(_filters(), [], search_factory=fake) == []
        assert fake.calls == []


class TestItineraryHelpers:
    def test_round_trip_price_is_the_return_rows_pairing_total(self):
        assert itinerary_price((_flight("1", 238), _flight("2", 344, day=27))) == 344

    def test_falls_back_to_the_outbound_when_the_return_row_has_no_price(self):
        assert itinerary_price((_flight("1", 238), _flight("2", None, day=27))) == 238

    def test_key_distinguishes_carrier_number_and_date(self):
        assert itinerary_key(_flight("1", 1)) != itinerary_key(_flight("1", 1, day=21))
        assert itinerary_key(_flight("1", 1)) != itinerary_key(_flight("1", 1, airline=Airline.DL))


class TestRoundTripOrdering:
    def test_cheapest_sort_orders_pairings_by_their_total(self, monkeypatch):
        from fli.search.flights import SearchFlights

        cheap_out, pricier_out = _flight("1", 238), _flight("3", 247)
        pairings = {
            "1": [_flight("2", 238, day=27), _flight("4", 344, day=27)],
            "3": [_flight("2", 247, day=27)],
        }

        def fake_fetch(self, filters, **kwargs):
            selected = filters.flight_segments[0].selected_flight
            if selected is None:
                return [cheap_out, pricier_out]
            return pairings[selected.legs[0].flight_number]

        monkeypatch.setattr(SearchFlights, "_fetch_flights", fake_fetch)
        filters = _filters(sort_by=SortBy.CHEAPEST)
        filters.trip_type = TripType.ROUND_TRIP
        filters.flight_segments.append(
            FlightSegment(
                departure_airport=[[Airport.LAX, 0]],
                arrival_airport=[[Airport.JFK, 0]],
                travel_date="2027-01-27",
            )
        )
        combos = SearchFlights().search(filters, top_n=2)
        assert [itinerary_price(c) for c in combos] == [238, 247, 344]


def test_fares_module_never_uses_the_shared_pool_for_variants(monkeypatch):
    """Variant searches run their own expansions on the shared pool; nesting deadlocks."""
    used = []
    monkeypatch.setattr(
        fares_module, "ThreadPoolExecutor", lambda **kw: used.append(kw) or _Inline()
    )
    fetch_fare_details(_filters(), [_flight("1", 1)], search_factory=FakeSearch({}))
    assert used == [{"max_workers": 2}]  # two variants, one page each


class _Inline:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def map(self, fn, items):
        return [fn(item) for item in items]
