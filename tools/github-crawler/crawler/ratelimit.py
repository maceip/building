#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Adaptive, budget-aware pacing for GitHub API traffic.

Three independent things keep the crawler polite:

1. **Pacing** - a minimum wall-clock gap between any two outbound calls.
2. **Budgets** - per-bucket hourly ceilings (core / graphql / search) that
   we enforce locally, *before* spending a request.
3. **Back-pressure from GitHub** - every response carries
   ``x-ratelimit-remaining`` and ``x-ratelimit-reset``; we mirror them and
   additionally stop entirely when the remaining quota drops under a
   reserve, so we never spend the last few requests of an hour.

A local counter is necessary in addition to the header mirror because the
headers only appear after a call has already been paid for.
"""
from __future__ import annotations

import random
import time
from dataclasses import dataclass, field
from typing import Callable

# GitHub buckets we care about. ``core`` covers most REST endpoints,
# ``graphql`` the GraphQL API, ``search`` the search endpoints (which have
# their own much smaller per-minute quota).
BUCKETS = ("core", "graphql", "search")

# Stop making API calls once this fraction of the bucket is consumed.
RESERVE_FRACTION = 0.15


class BudgetExhausted(RuntimeError):
    """Raised when the local budget for a bucket is spent for this window."""


@dataclass
class BucketState:
    """Local mirror of one GitHub rate-limit bucket."""

    name: str
    limit: int = 0
    remaining: int = 0
    reset_at: float = 0.0
    window_seconds: float = 3600.0
    window_started: float = field(default_factory=time.monotonic)
    window_calls: int = 0
    budget: int = 0

    def roll_window_if_needed(self, now: float) -> None:
        if now - self.window_started >= self.window_seconds:
            self.window_started = now
            self.window_calls = 0

    def seconds_until_reset(self, now: float) -> float:
        if self.reset_at <= 0:
            return 0.0
        # ``reset_at`` is a Unix epoch timestamp from GitHub, so it must be
        # compared against wall-clock time, not the monotonic clock.
        return max(0.0, self.reset_at - time.time())

    def local_remaining(self) -> int:
        return max(0, self.budget - self.window_calls)


class RateLimiter:
    """Paces and budgets outbound GitHub traffic."""

    def __init__(
        self,
        config,
        sleeper: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        random_source: Callable[[], float] = random.random,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self._config = config
        self._sleep = sleeper
        self._clock = clock
        self._wall_clock = wall_clock
        self._random = random_source
        self._log = log or (lambda _m: None)
        self._last_call_at = 0.0
        self._blocked_until = 0.0
        self._buckets = {
            "core": BucketState("core", budget=config.core_budget_per_hour, window_seconds=3600.0),
            "graphql": BucketState("graphql", budget=config.graphql_budget_per_hour, window_seconds=3600.0),
            "search": BucketState("search", budget=config.search_budget_per_minute, window_seconds=60.0),
            "search_hour": BucketState("search_hour", budget=config.search_budget_per_hour, window_seconds=3600.0),
        }
        self.total_api_calls = 0
        self.total_web_calls = 0
        self.rate_limited_hits = 0
        self.backoff_until = 0.0
        # Consecutive requests since the last pause - the "read a few pages,
        # then look away" pattern.
        self._burst_count = 0
        # Requests made today, against the hard daily ceiling.
        self._day = ""
        self._day_calls = 0
        # How long to stay quiet after a secondary rate limit, doubling on
        # every repeat.
        self._quarantine_seconds = 0.0

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------
    def snapshot(self) -> dict:
        now = self._clock()
        out = {}
        for name, bucket in self._buckets.items():
            bucket.roll_window_if_needed(now)
            out[name] = {
                "budget": bucket.budget,
                "used_in_window": bucket.window_calls,
                "local_remaining": bucket.local_remaining(),
                "remote_limit": bucket.limit,
                "remote_remaining": bucket.remaining,
                "reset_in_s": round(bucket.seconds_until_reset(now), 1),
            }
        out["total_api_calls"] = self.total_api_calls
        out["total_web_calls"] = self.total_web_calls
        out["rate_limited_hits"] = self.rate_limited_hits
        return out

    # ------------------------------------------------------------------
    # Traffic shaping
    # ------------------------------------------------------------------
    def _roll_day(self) -> None:
        today = time.strftime("%Y-%m-%d", time.localtime(self._wall_clock()))
        if today != self._day:
            self._day = today
            self._day_calls = 0

    def _night_scale(self) -> float:
        """How much LONGER to wait during the small hours.

        A machine that crawls at exactly the same rate at 3am as at 3pm is
        the thing that gets noticed, so the gap is stretched overnight.
        """
        config = self._config
        hour = time.localtime(self._wall_clock()).tm_hour
        start = getattr(config, "night_start_hour", 1)
        end = getattr(config, "night_end_hour", 7)
        if start <= end:
            in_night = start <= hour < end
        else:  # the window wraps around midnight
            in_night = hour >= start or hour < end
        if not in_night:
            return 1.0
        factor = getattr(config, "night_factor", 0.35) or 1.0
        return 1.0 / max(0.05, factor)

    def daily_calls(self) -> int:
        self._roll_day()
        return self._day_calls

    def seed_daily_count(self, count: int) -> None:
        """Carry the day's count across a restart.

        The daily ceiling has to survive the daemon being restarted, or a
        crash loop would reset it and the crawler could spend a whole day in
        an hour. The count comes from the audit trail, which is on disk.
        """
        self._roll_day()
        self._day_calls = max(0, count)

    # ------------------------------------------------------------------
    # Budget accounting
    # ------------------------------------------------------------------
    def _budget_for(self, resource: str) -> BucketState:
        # Everything REST that is not search counts against ``core``.
        if resource in ("core", "graphql", "search"):
            return self._buckets[resource]
        return self._buckets["core"]

    def _budget_ceiling(self, resource: str) -> int:
        if resource == "search":
            return self._config.search_budget_per_minute
        if resource == "graphql":
            return self._config.graphql_budget_per_hour
        return self._config.core_budget_per_hour

    def can_spend(self, resource: str) -> bool:
        now = self._clock()
        self._roll_day()
        bucket = self._budget_for(resource)
        bucket.roll_window_if_needed(now)
        ceiling = self._budget_ceiling(resource)
        if bucket.window_calls >= ceiling:
            return False
        # The hard daily ceiling sits above every hourly budget: whatever
        # the hourly numbers are tuned to, the day cannot run away.
        daily_cap = getattr(self._config, "daily_request_cap", 0)
        if daily_cap and self._day_calls >= daily_cap:
            return False
        if resource == "search":
            hour_bucket = self._buckets["search_hour"]
            hour_bucket.roll_window_if_needed(now)
            if hour_bucket.window_calls >= hour_bucket.budget:
                return False
        if bucket.limit and bucket.remaining <= max(1, int(bucket.limit * RESERVE_FRACTION)):
            # GitHub tells us the bucket is nearly empty - stop before the
            # reserve is gone rather than after.
            return False
        return True

    # ------------------------------------------------------------------
    # Pacing
    # ------------------------------------------------------------------
    def wait_for_slot(self, resource: str = "core", web: bool = False) -> None:
        """Block until it is acceptable to make the next call."""
        now = self._clock()
        interval = self._config.web_min_interval if web else self._config.api_min_interval

        if now < self.backoff_until:
            wait = self.backoff_until - now
            if wait > 30.0 and self._log:
                self._log(f"backing off for {wait:.0f}s")
            self._sleep(wait)
            now = self._clock()
        if now < self._blocked_until:
            wait = self._blocked_until - now
            if wait > 30.0 and self._log:
                self._log(f"rate limited - waiting {wait:.0f}s")
            self._sleep(wait)
            now = self._clock()

        if not web:
            # The gap is drawn afresh every time. A fixed interval is the
            # clearest possible signature of a scraper, and GitHub's
            # secondary rate limits are explicitly about burstiness, not
            # just volume. People click at irregular intervals, so this
            # does too.
            low = getattr(self._config, "api_min_interval", interval)
            high = max(low, getattr(self._config, "api_max_interval", interval))
            interval = low + (high - low) * self._random()
            # And it stretches overnight, because a machine that crawls at
            # 3am exactly as fast as at 3pm is the thing that gets noticed.
            interval *= self._night_scale()

        # The gap is measured from the END of the previous call, not from
        # its start. Otherwise a slow response eats into the gap and two
        # requests can end up a second apart, which is not the pattern a
        # person produces.
        elapsed = now - self._last_call_at
        if elapsed < interval:
            self._sleep(interval - elapsed)
            now = self._clock()

    # ------------------------------------------------------------------
    # Accounting after a call
    # ------------------------------------------------------------------
    def record_api_call(self, resource: str) -> None:
        now = self._clock()
        self._roll_day()
        bucket = self._budget_for(resource)
        bucket.roll_window_if_needed(now)
        bucket.window_calls += 1
        if resource == "search":
            hour_bucket = self._buckets["search_hour"]
            hour_bucket.roll_window_if_needed(now)
            hour_bucket.window_calls += 1
        self.total_api_calls += 1
        self._day_calls += 1
        # The clock for the next gap starts when this call finished.
        self._last_call_at = self._clock()

        # After a few requests in a row, pause. Reading several pages in a
        # row and then stopping for a while is how people actually browse;
        # a machine that never pauses does not.
        self._burst_count += 1
        burst_size = getattr(self._config, "burst_size", 0)
        if burst_size and self._burst_count >= burst_size:
            self._burst_count = 0
            pause = getattr(self._config, "burst_pause", 0.0) * self._night_scale()
            if pause > 0:
                self._sleep(pause)

    def record_web_call(self) -> None:
        self.total_web_calls += 1
        self._last_call_at = self._clock()

    def observe_headers(self, headers) -> None:
        """Mirror GitHub's rate-limit headers into our local state."""
        resource = _header(headers, "x-ratelimit-resource")
        if not resource:
            return
        bucket = self._budget_for(resource)
        try:
            bucket.limit = int(_header(headers, "x-ratelimit-limit") or 0)
            bucket.remaining = int(_header(headers, "x-ratelimit-remaining") or 0)
            reset = int(_header(headers, "x-ratelimit-reset") or 0)
        except ValueError:
            return
        if reset:
            bucket.reset_at = reset

    def note_rate_limited(
        self,
        headers,
        retry_after: float | None = None,
        resource: str = "core",
    ) -> float:
        """Record a 403/429 and compute how long to back off. Returns seconds.

        A PRIMARY limit (the hourly bucket is empty) resets on GitHub's own
        schedule, so we wait it out. A SECONDARY limit - the one that means
        "this looks like an abusive client" - is treated far more seriously:
        the crawler goes completely quiet for half an hour, and doubles that
        every time it happens again. Being blocked is much worse than being
        slow.
        """
        self.rate_limited_hits += 1
        now = self._clock()
        remaining = _header(headers, "x-ratelimit-remaining")
        reset = _header(headers, "x-ratelimit-reset")

        wait = 0.0
        if retry_after and retry_after > 0:
            wait = retry_after
        elif remaining is not None and remaining.strip() == "0" and reset:
            try:
                wait = max(0.0, float(int(reset)) - time.time())
            except ValueError:
                wait = 0.0

        if wait <= 0:
            # Secondary rate limit / abuse detection: start at 30 minutes and
            # double on every repeat.
            self._quarantine_seconds = max(
                1800.0,
                self._quarantine_seconds * 2 if self._quarantine_seconds else 1800.0,
            )
            wait = self._quarantine_seconds
        else:
            self._quarantine_seconds = 0.0

        wait = min(max(wait, 1.0), 86400.0)
        self.backoff_until = now + wait
        self._blocked_until = now + wait
        return wait

    def note_transient_failure(self, attempt: int) -> float:
        """Exponential backoff with jitter for 5xx / network errors."""
        base = min(2.0 ** max(0, attempt), 300.0)
        wait = base * (0.5 + 0.5 * ((attempt * 2654435761) % 1000) / 1000.0)
        self.backoff_until = self._clock() + wait
        return wait


def _header(headers, name: str) -> str | None:
    if headers is None:
        return None
    try:
        return headers.get(name)
    except AttributeError:
        return None
