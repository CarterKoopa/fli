"""Models for what Google Flights says about a fare beyond its price.

Two sources, both read from the public search page (no gated RPC):

* :class:`PriceInsights` — the "Price insights" panel: whether today's price
  is low, typical or high, the usual range, 60 days of price history, and the
  cheapest time to book. Inlined in every search page's ``ds:1[5]``.
* :class:`FareDetails` — what a flight's cheapest price buys: whether it is a
  basic-economy fare, what the next fare up costs, and what a bag adds. Google
  shows these only after a flight is picked, through the gated
  ``GetBookingResults`` call, so they are derived instead by re-running the
  search with the page's "exclude basic economy" and "bags" filters on and
  comparing each flight's price.
"""

from __future__ import annotations

from datetime import date
from enum import Enum

from pydantic import BaseModel, NonNegativeFloat, NonNegativeInt


class PriceLevel(Enum):
    """Where the current price sits against Google's usual range for the trip.

    Google encodes five buckets (``ds:1[5][0]``): 1 below the range, 2-4 the
    lower, middle and upper part of it, and 5 above it. Its panel words them
    as "low", "typical" and "high" (checked against the page 2026-11-24).
    """

    LOW = "low"
    TYPICAL = "typical"
    HIGH = "high"


class PricePoint(BaseModel):
    """The cheapest price Google recorded for this search on one day."""

    date: date
    price: NonNegativeFloat


class BookingWindow(BaseModel):
    """When fares for similar trips are usually cheapest to book.

    ``start_date`` / ``end_date`` are the dates the panel phrases as "the
    cheapest time to book is usually ... until <end_date>";
    ``days_before_departure_*`` are the same window counted back from the
    departure date.
    """

    start_date: date
    end_date: date
    days_before_departure_start: NonNegativeInt | None = None
    days_before_departure_end: NonNegativeInt | None = None
    average_savings: NonNegativeFloat | None = None


class PriceInsights(BaseModel):
    """Google Flights' "Price insights" panel for one search."""

    current_price: NonNegativeFloat | None = None
    price_level: PriceLevel | None = None
    typical_low: NonNegativeFloat | None = None
    typical_high: NonNegativeFloat | None = None
    history: list[PricePoint] = []
    booking_window: BookingWindow | None = None
    days_until_departure: NonNegativeInt | None = None
    currency: str | None = None


class FareDetails(BaseModel):
    """What one itinerary's cheapest price buys, derived from re-priced searches.

    Every field is ``None`` when it could not be determined — most often
    because the re-priced search did not list this itinerary, or the check
    does not apply (there is no basic economy outside economy cabins).

    Attributes:
        basic_economy: Whether the cheapest price is a basic-economy fare,
            i.e. the same flight costs more once basic fares are excluded.
        price_without_basic: The cheapest non-basic fare for the itinerary.
        upgrade_cost: ``price_without_basic - price``; 0 when the cheapest
            fare is not basic.
        checked_bag_fee: What one checked bag per traveller adds to the
            trip's price on these dates, as Google prices it (0 when the fare
            already includes one). For a round trip it covers both
            directions; it can differ by a few dollars from twice the
            airline's flat fee when the bag also changes which fares combine
            cheapest.
        carry_on_fee: What a carry-on adds when the fare does not include one
            but sells it separately.
        carry_on_requires_upgrade: ``True`` when the fare does not allow a
            carry-on at all, so bringing one means buying the next fare up
            (``upgrade_cost``), as on United basic economy.

    """

    basic_economy: bool | None = None
    price_without_basic: NonNegativeFloat | None = None
    upgrade_cost: NonNegativeFloat | None = None
    checked_bag_fee: NonNegativeFloat | None = None
    carry_on_fee: NonNegativeFloat | None = None
    carry_on_requires_upgrade: bool | None = None
