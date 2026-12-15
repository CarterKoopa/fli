"""Page pacing, back-off on refusals, cooldowns, and the short-lived page cache."""

from __future__ import annotations

from typing import Any

import pytest

from fli.search import _pacing
from fli.search import _tfs as tfs_module
from fli.search._pacing import (
    ADJUST_EVERY,
    BLOCK_AFTER,
    BLOCK_FOR,
    MIN_PAGE_RATE,
    PageCache,
    PageGovernor,
    PagesRefusedError,
)
from fli.search._tfs import fetch_payload
from fli.search.exceptions import SearchHTTPError, SearchRejectedError


class FakeClock:
    def __init__(self):
        """Start at an arbitrary monotonic time; sleeping advances it."""
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(round(seconds, 3))
        self.now += seconds


@pytest.fixture
def clock():
    return FakeClock()


def _governor(clock, rate=2.0, burst=3):
    return PageGovernor(rate, burst, clock=clock, sleep=clock.sleep)


def _fetch(governor):
    governor.acquire()
    governor.release()


class TestGovernor:
    def test_a_burst_goes_out_at_once_then_the_rate_applies(self, clock):
        governor = _governor(clock, rate=2.0, burst=3)
        for _ in range(5):
            _fetch(governor)
        # Three from the bucket, then one every 0.5 s.
        assert clock.slept == [0.5, 0.5]

    def test_the_bucket_refills_while_idle(self, clock):
        governor = _governor(clock, rate=2.0, burst=3)
        for _ in range(3):
            _fetch(governor)
        clock.now += 10
        for _ in range(3):
            _fetch(governor)
        assert clock.slept == []

    def test_rate_zero_never_waits(self, clock):
        governor = _governor(clock, rate=0)
        for _ in range(50):
            _fetch(governor)
        assert clock.slept == []

    def test_a_lone_refusal_is_noise_and_changes_nothing(self, clock):
        governor = _governor(clock, rate=2.0, burst=10)
        for _ in range(9):
            governor.record_success()
        governor.record_refusal()
        assert governor.rate == 2.0
        _fetch(governor)
        assert clock.slept == []

    def test_a_high_refusal_share_empties_the_bucket_and_halves_the_rate(self, clock):
        governor = _governor(clock, rate=2.0, burst=10)
        for _ in range(2):
            governor.record_success()
        for _ in range(3):
            governor.record_refusal()  # 3 of 5 = 60%
        assert governor.rate == 1.0
        _fetch(governor)
        assert clock.slept == [1.0]  # no burst left

    def test_the_rate_is_cut_at_most_once_per_adjustment_window(self, clock):
        governor = _governor(clock, rate=2.0)
        for _ in range(4):
            governor.record_refusal()
            governor.record_success()
            governor.record_refusal()
        assert governor.rate == 1.0  # many refusals, but within one window

    def test_the_rate_never_drops_below_the_floor(self, clock):
        governor = _governor(clock, rate=2.0)
        for _ in range(30):
            governor.record_refusal()
            governor.record_refusal()
            governor.record_success()  # keeps the run short of a pause
            clock.now += ADJUST_EVERY
        assert governor.rate == MIN_PAGE_RATE

    def test_successes_restore_the_rate_once_refusals_are_rare(self, clock):
        governor = _governor(clock, rate=2.0)
        for _ in range(5):
            governor.record_refusal()
        assert governor.rate < 2.0
        for _ in range(10):
            governor.record_success()
        assert governor.rate < 2.0  # still 5 refusals (33%) in the last 15 pages
        for _ in range(30):
            governor.record_success()
        assert governor.rate == 2.0

    def test_a_run_of_refusals_pauses_then_resumes(self, clock):
        governor = _governor(clock)
        for _ in range(BLOCK_AFTER):
            governor.record_refusal()
        with pytest.raises(PagesRefusedError) as paused:
            governor.acquire()
        assert paused.value.retry_in == pytest.approx(BLOCK_FOR)
        clock.now += BLOCK_FOR + 1
        _fetch(governor)  # no longer paused

    def test_a_persisting_refusal_lengthens_the_next_pause(self, clock):
        governor = _governor(clock)
        for _ in range(BLOCK_AFTER):
            governor.record_refusal()
        clock.now += BLOCK_FOR + 1
        for _ in range(BLOCK_AFTER):
            governor.record_refusal()
        with pytest.raises(PagesRefusedError) as paused:
            governor.acquire()
        assert paused.value.retry_in == pytest.approx(2 * BLOCK_FOR)

    def test_a_success_resets_the_refusal_run(self, clock):
        governor = _governor(clock)
        for _ in range(BLOCK_AFTER - 1):
            governor.record_refusal()
        governor.record_success()
        governor.record_refusal()
        clock.now += 60
        _fetch(governor)  # one refusal after a success is not a run

    def test_pausing_also_works_with_pacing_off(self, clock):
        governor = _governor(clock, rate=0)
        for _ in range(BLOCK_AFTER):
            governor.record_refusal()
        with pytest.raises(PagesRefusedError):
            governor.acquire()


class TestCache:
    def test_fresh_entries_are_served_and_stale_ones_dropped(self, clock):
        cache = PageCache(ttl=600, clock=clock)
        cache.put("u", "[1]")
        clock.now += 599
        assert cache.get("u") == "[1]"
        clock.now += 2
        assert cache.get("u") is None

    def test_oldest_entries_are_evicted_past_the_cap(self, clock):
        cache = PageCache(ttl=600, entries=2, clock=clock)
        for url in ("a", "b", "c"):
            cache.put(url, url)
        assert (cache.get("a"), cache.get("b"), cache.get("c")) == (None, "b", "c")

    def test_ttl_zero_disables_it(self, clock):
        cache = PageCache(ttl=0, clock=clock)
        cache.put("u", "[1]")
        assert cache.get("u") is None


GOOD = (
    "<script>AF_initDataCallback({key: 'ds:1', hash: '9', data:[null,[\"x\"]],"
    " sideChannel: {}});</script>"
)
REFUSED = (
    "<script>AF_initDataCallback({key: 'ds:1',  data:[13,null,"
    '[["type.googleapis.com/travel.frontend.flights.ErrorResponse",[]]]],'
    "errorHasStatus: true,});</script>"
)


class _Response:
    def __init__(self, text: str):
        self.text = text

    def raise_for_status(self) -> None:
        return None


class _Client:
    def __init__(self, *pages: Any):
        self.pages = list(pages)
        self.calls = 0

    def get(self, url: str, **kwargs: Any) -> _Response:
        page = self.pages[min(self.calls, len(self.pages) - 1)]
        self.calls += 1
        if isinstance(page, BaseException):
            raise page
        return _Response(page)


@pytest.fixture
def paced(monkeypatch, clock):
    """Install a real governor and cache on the fake clock; skip page-retry sleeps."""
    monkeypatch.setattr(_pacing, "governor", _governor(clock, rate=2.0))
    monkeypatch.setattr(_pacing, "cache", PageCache(ttl=600, clock=clock))
    monkeypatch.setattr(tfs_module, "_sleep", lambda _: None)
    return clock


class TestFetchPayload:
    def test_a_repeated_page_is_served_from_the_cache(self, paced):
        client = _Client(GOOD)
        first = fetch_payload(client, "https://example.invalid/a")
        second = fetch_payload(client, "https://example.invalid/a")
        assert first == second == [None, ["x"]]
        assert first is not second  # each caller gets its own copy
        assert client.calls == 1

    def test_refused_pages_are_never_cached_and_slow_the_governor(self, paced):
        client = _Client(REFUSED)
        with pytest.raises(SearchRejectedError):
            fetch_payload(client, "https://example.invalid/b")
        assert _pacing.cache.get("https://example.invalid/b") is None
        assert sum(_pacing.governor._recent) == 3  # every attempt was recorded

    def test_a_paused_governor_fails_fast_with_a_retryable_error(self, paced):
        for _ in range(BLOCK_AFTER):
            _pacing.governor.record_refusal()
        client = _Client(GOOD)
        with pytest.raises(SearchRejectedError) as excinfo:
            fetch_payload(client, "https://example.invalid/c")
        assert excinfo.value.retryable is True
        assert "paused searches for 30s" in str(excinfo.value)
        assert client.calls == 0

    def test_http_429_counts_as_a_refusal(self, paced):
        client = _Client(SearchHTTPError("too many", status_code=429))
        with pytest.raises(SearchHTTPError):
            fetch_payload(client, "https://example.invalid/d")
        assert list(_pacing.governor._recent) == [True]

    def test_a_verifying_redirect_counts_as_a_refusal(self, paced):
        class _Verifying:
            text = "<html>Verifying...</html>"
            url = "https://www.google.com/sgsync?continue=x"

            def raise_for_status(self) -> None:
                return None

        class _Client:
            calls = 0

            def get(self, url, **kwargs):
                self.calls += 1
                return _Verifying()

        assert fetch_payload(_Client(), "https://example.invalid/v") is None
        assert list(_pacing.governor._recent) == [True, True, True]

    def test_other_http_errors_do_not(self, paced):
        client = _Client(SearchHTTPError("boom", status_code=500))
        with pytest.raises(SearchHTTPError):
            fetch_payload(client, "https://example.invalid/e")
        assert list(_pacing.governor._recent) == []


@pytest.mark.parametrize(("raw", "expected"), [("4", 4.0), ("x", 1.5), ("", 1.5), ("-1", 0.0)])
def test_env_overrides(monkeypatch, raw, expected):
    monkeypatch.setenv("FLI_PAGE_RATE", raw)
    assert _pacing._env_float("FLI_PAGE_RATE", 1.5) == expected
