"""Keep search-page traffic under what Google tolerates from one machine.

Every search is now a full ~2-3.5 MB server-rendered page, not a small RPC
answer, and fare details and round trips multiply the pages per search. When
one IP sends a burst of them Google starts answering pages with error 13
instead of results, and keeps doing so for minutes (measured 2026-11-24:
after bursts of 20-30 pages on top of a day of testing, 10 of 12 spaced
fetches were refused for ~15 minutes). Retrying through that only extends it.

Two things here, both used by :func:`fli.search._tfs.fetch_payload`:

* :class:`PageCache` — recently fetched pages are reused for a few minutes.
  Agents repeat searches (a follow-up question, ``get_booking_options``
  re-running the search it prices), and every repeat is a page not sent.
* :class:`PageGovernor` — a token bucket over page fetches: a burst of up to
  :data:`DEFAULT_PAGE_BURST` pages goes out at once, then pages flow at
  :data:`DEFAULT_PAGE_RATE` per second, at most :data:`MAX_CONCURRENT_PAGES`
  in flight. A single search — even a round trip with fare details, ~20
  pages — fits in the burst and runs at full speed; only long date sweeps
  and back-to-back heavy use are slowed, which is the traffic that drew
  Google's refusals. Some refusals are background noise (measured
  2026-11-24: 1 in 20 pages spaced 3 s apart, 3 in 20 sent ten at a time)
  and a retry usually gets through, so the governor reacts to the refusal
  *rate* over the last :data:`REFUSAL_WINDOW` pages: above
  :data:`SLOW_DOWN_ABOVE` it empties the bucket and halves the rate (down to
  :data:`MIN_PAGE_RATE`), below :data:`RECOVER_BELOW` it restores it. After
  :data:`BLOCK_AFTER` refusals in a row it stops sending for a cooldown
  (30 s, doubling to 5 min while it persists) and fails fast with a
  retryable error that says when to try again, instead of feeding the
  refusal.

Both are per process, which suits the MCP server (one long-lived process).
``FLI_PAGE_RATE`` (pages per second, 0 disables pacing), ``FLI_PAGE_BURST``
and ``FLI_PAGE_CACHE_TTL`` (seconds, 0 disables) override the defaults.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable

logger = logging.getLogger(__name__)

DEFAULT_PAGE_RATE = 1.5
DEFAULT_PAGE_BURST = 30
MIN_PAGE_RATE = 0.5
# Ten pages at once drew three times the refusals of spaced ones.
MAX_CONCURRENT_PAGES = 4
REFUSAL_WINDOW = 20
# Refusals cluster, so a share of 10-25% over 20 pages is ordinary noise that
# page retries absorb (slowing down for it measured 147 s instead of ~50 s
# for a 61-date sweep, with no fewer refusals). Only a majority-ish share is
# treated as throttling, and the rate is cut at most once per window of time.
SLOW_DOWN_ABOVE = 0.40
RECOVER_BELOW = 0.20
ADJUST_EVERY = 10.0
BLOCK_AFTER = 6
BLOCK_FOR = 30.0
MAX_BLOCK_FOR = 300.0

DEFAULT_CACHE_TTL = 600.0
CACHE_ENTRIES = 128


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("Ignoring %s=%r: not a number", name, raw)
        return default
    return max(value, 0.0)


class PagesRefusedError(Exception):
    """Raised by :meth:`PageGovernor.acquire` during a cooldown."""

    def __init__(self, retry_in: float):
        """Record how many seconds remain before pages are sent again."""
        self.retry_in = retry_in
        super().__init__(f"page fetches paused for {retry_in:.0f}s")


class PageGovernor:
    """Token-bucket pacing for page fetches, backing off when Google refuses them.

    Args:
        rate: Sustained pages per second while Google answers normally
            (0 disables pacing entirely).
        burst: Pages that may go out back to back before the rate applies.
        clock: Monotonic clock, injectable for tests.
        sleep: Sleep function, injectable for tests.

    """

    def __init__(
        self,
        rate: float = DEFAULT_PAGE_RATE,
        burst: float = DEFAULT_PAGE_BURST,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        """Start with a full bucket of ``burst`` pages refilling at ``rate``."""
        self._lock = threading.Lock()
        self._clock = clock
        self._sleep = sleep
        self._base_rate = rate
        self._rate = rate
        self._burst = max(burst, 1.0)
        self._tokens = self._burst
        self._refilled_at = clock()
        self._consecutive_refusals = 0
        self._blocked_until = 0.0
        self._block_for = BLOCK_FOR
        self._slots = threading.BoundedSemaphore(MAX_CONCURRENT_PAGES)
        self._recent: deque[bool] = deque(maxlen=REFUSAL_WINDOW)
        self._last_cut = float("-inf")

    def _refusal_share(self) -> float:
        return sum(self._recent) / len(self._recent) if self._recent else 0.0

    @property
    def rate(self) -> float:
        """Current sustained rate, in pages per second."""
        return self._rate

    def _refill(self, now: float) -> None:
        self._tokens = min(self._burst, self._tokens + (now - self._refilled_at) * self._rate)
        self._refilled_at = now

    def acquire(self) -> None:
        """Wait for this fetch's turn, or raise :class:`PagesRefusedError`."""
        wait = 0.0
        with self._lock:
            now = self._clock()
            if now < self._blocked_until:
                raise PagesRefusedError(self._blocked_until - now)
            if self._base_rate > 0:
                self._refill(now)
                # Reserve a token now, even into debt: concurrent callers each
                # get their own place in the queue instead of racing for one.
                self._tokens -= 1
                if self._tokens < 0:
                    wait = -self._tokens / self._rate
        if wait > 0:
            self._sleep(wait)
        self._slots.acquire()

    def release(self) -> None:
        """Free this fetch's concurrency slot."""
        self._slots.release()

    def record_success(self) -> None:
        """Google answered with results: restore the rate once refusals are rare."""
        with self._lock:
            self._recent.append(False)
            self._consecutive_refusals = 0
            self._block_for = BLOCK_FOR
            if self._base_rate > 0 and self._refusal_share() < RECOVER_BELOW:
                self._refill(self._clock())
                self._rate = min(self._base_rate, self._rate * 1.25)

    def record_refusal(self) -> None:
        """Google answered with an error page: slow down, maybe pause."""
        with self._lock:
            now = self._clock()
            self._recent.append(True)
            self._consecutive_refusals += 1
            # A lone refusal is noise the page retry absorbs; slow down only
            # when they make up a real share of recent pages.
            if (
                self._base_rate > 0
                and len(self._recent) >= 5
                and self._refusal_share() > SLOW_DOWN_ABOVE
                and now - self._last_cut >= ADJUST_EVERY
            ):
                self._last_cut = now
                self._refill(now)
                self._tokens = min(self._tokens, 0.0)
                self._rate = max(MIN_PAGE_RATE, self._rate / 2)
            if self._consecutive_refusals >= BLOCK_AFTER:
                self._blocked_until = now + self._block_for
                logger.warning(
                    "Google refused %d search pages in a row; pausing searches for %.0fs",
                    self._consecutive_refusals,
                    self._block_for,
                )
                self._block_for = min(self._block_for * 2, MAX_BLOCK_FOR)
                self._consecutive_refusals = 0


class PageCache:
    """Reuse a fetched page's ``ds:1`` JSON text for ``ttl`` seconds.

    The raw JSON text is stored, not the parsed structure, so every hit hands
    out a fresh object (callers are free to mutate what they get) and an
    entry costs ~60 KB rather than the ~0.5 MB the parsed rows take.
    """

    def __init__(
        self,
        ttl: float = DEFAULT_CACHE_TTL,
        *,
        entries: int = CACHE_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
    ):
        """Keep up to ``entries`` pages for ``ttl`` seconds each (0 disables)."""
        self._ttl = ttl
        self._entries = entries
        self._clock = clock
        self._lock = threading.Lock()
        self._pages: OrderedDict[str, tuple[float, str]] = OrderedDict()

    def get(self, url: str) -> str | None:
        """Return the cached JSON text for ``url`` if it is still fresh."""
        if self._ttl <= 0:
            return None
        with self._lock:
            hit = self._pages.get(url)
            if hit is None:
                return None
            stored, text = hit
            if self._clock() - stored > self._ttl:
                del self._pages[url]
                return None
            self._pages.move_to_end(url)
            return text

    def put(self, url: str, text: str) -> None:
        """Remember ``url``'s JSON text, evicting the oldest past the cap."""
        if self._ttl <= 0:
            return
        with self._lock:
            self._pages[url] = (self._clock(), text)
            self._pages.move_to_end(url)
            while len(self._pages) > self._entries:
                self._pages.popitem(last=False)

    def clear(self) -> None:
        """Forget every cached page."""
        with self._lock:
            self._pages.clear()


governor = PageGovernor(
    _env_float("FLI_PAGE_RATE", DEFAULT_PAGE_RATE),
    _env_float("FLI_PAGE_BURST", DEFAULT_PAGE_BURST),
)
cache = PageCache(_env_float("FLI_PAGE_CACHE_TTL", DEFAULT_CACHE_TTL))


def reset(*, rate: float | None = None, cache_ttl: float | None = None) -> None:
    """Replace the process-wide governor and cache (tests, reconfiguration)."""
    global governor, cache
    governor = PageGovernor(DEFAULT_PAGE_RATE if rate is None else rate)
    cache = PageCache(DEFAULT_CACHE_TTL if cache_ttl is None else cache_ttl)
