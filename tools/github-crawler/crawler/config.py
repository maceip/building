#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Configuration for the local GitHub / Trending background crawler.

Everything is overridable through environment variables prefixed with
``CRAWLER_`` so the launchd agent and an interactive shell can share one
implementation. The defaults are deliberately gentle: the daemon is meant to
run for months on a laptop without ever being the reason an account gets
rate limited.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path

ENV_PREFIX = "CRAWLER_"

DEFAULT_DATA_DIR = Path.home() / "Library" / "Application Support" / "building-crawler"

# Languages whose trending pages we rotate through. ``all`` is GitHub's
# language-agnostic board and is the most valuable single feed.
DEFAULT_LANGUAGES = (
    "all",
    "kotlin",
    "swift",
    "python",
    "typescript",
    "javascript",
    "java",
    "rust",
    "c++",
)

# ``daily`` moves fastest, ``weekly`` is steadier, ``monthly`` barely moves.
DEFAULT_PERIODS = ("daily", "weekly")

# GitHub's own trending board accepts these ``since`` values.
SUPPORTED_PERIODS = ("daily", "weekly", "monthly")


def _env(name: str, default: str) -> str:
    return os.environ.get(ENV_PREFIX + name, default)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(ENV_PREFIX + name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(ENV_PREFIX + name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(ENV_PREFIX + name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Config:
    """Immutable runtime configuration."""

    data_dir: Path
    db_path: Path
    token_file: Path
    log_path: Path

    api_base: str = "https://api.github.com"
    web_base: str = "https://github.com"
    graphql_url: str = "https://api.github.com/graphql"

    # --- Pacing -----------------------------------------------------------
    # Minimum wall-clock gap between two outbound API calls, and the range
    # the actual gap is drawn from.
    #
    # The gap is RANDOM on purpose. A fixed interval is the clearest
    # possible signature of a scraper, and GitHub's secondary rate limits
    # are explicitly about burstiness, not just volume. Real people click at
    # irregular intervals, so this does too: the daemon waits between
    # `api_min_interval` and `api_max_interval`, drawn afresh each time.
    api_min_interval: float = 3.0
    api_max_interval: float = 9.0
    # Sleep between two HTTP calls that are *not* API calls (trending HTML).
    web_min_interval: float = 30.0
    # After this many consecutive requests, pause for `burst_pause` seconds
    # before carrying on - the "read a few pages, then look away" pattern.
    burst_size: int = 4
    burst_pause: float = 45.0

    # --- Budgets ----------------------------------------------------------
    # Fraction of each GitHub bucket we allow ourselves. The authenticated
    # core/graphql buckets are 5000/hour. The GraphQL bucket does almost all
    # the work now (one batched request covers many developers), so it gets
    # the larger share: 900/hour is 18% of the quota, which leaves the
    # account comfortably usable for everything else - the IDE app, CI and
    # git pushes all share the same token.
    core_budget_per_hour: int = 120
    graphql_budget_per_hour: int = 240
    search_budget_per_minute: int = 2
    search_budget_per_hour: int = 200
    # A hard ceiling for the whole calendar day, on top of the hourly ones.
    # This is the backstop that guarantees the account can never be pushed
    # anywhere near a secondary rate limit, no matter how the hourly
    # budgets are tuned. 2500 a day is about 100 an hour sustained, which
    # is 2% of the 5000/hour quota spread over a whole day.
    #
    # The count is read back from the audit trail on startup, so a restart
    # (or a crash loop) cannot reset it.
    daily_request_cap: int = 2500
    # Hard ceiling for a single tick, so one tick cannot spend an hour.
    max_calls_per_tick: int = 6
    # Seconds between ticks. The per-tick ceiling and this interval together
    # set the sustained rate: 6 requests every 180s is 120/hour.
    tick_interval: int = 180
    # The tick interval is drawn from a range, not a fixed value, so the
    # daemon does not keep a metronomic rhythm over days.
    tick_interval_max: int = 420
    # How much slower the crawler goes during the small hours. A machine
    # that never sleeps is the thing that gets noticed.
    night_factor: float = 0.35
    night_start_hour: int = 1
    night_end_hour: int = 7

    # --- Work selection ---------------------------------------------------
    # How many developers to fetch in ONE GraphQL request. GitHub prices
    # GraphQL by nodes requested, and an aliased query of this size rounds
    # down to zero points, where the same developers fetched one at a time
    # cost two to four points and sixteen times the round trips.
    #
    # Twelve was chosen by measuring the live API: it returned 116
    # repositories per request with no failures, where sixteen occasionally
    # drew a 502 and was measurably slower per request. A 502 splits the
    # batch and retries the halves, so the size is a floor, not a cliff.
    graph_batch_size: int = 12
    # Consecutive network failures before a tick gives up and waits. Without
    # this a DNS outage burns the whole tick budget on doomed requests.
    network_failure_limit: int = 3
    trending_interval: int = 2700  # seconds between trending sweeps (45 min)
    trending_languages: tuple[str, ...] = DEFAULT_LANGUAGES
    trending_periods: tuple[str, ...] = DEFAULT_PERIODS
    enrich_top_n: int = 5  # trending repos to enrich with REST metadata
    graph_expand_per_cycle: int = 2  # developers expanded per cycle
    graph_max_depth: int = 2  # follow-graph hops to follow
    peer_fetch_count: int = 6  # repos/stars pulled per developer
    per_page: int = 30

    # --- Graph scoring ----------------------------------------------------
    min_stars: int = 10  # mirrors DeveloperGraphEngine.filterAndRankPeerProjects
    exclude_forks: bool = True

    # --- Misc -------------------------------------------------------------
    user_agent: str = "building-crawler/1.0 (local background service; +https://github.com/maceip/building)"
    request_timeout: int = 30
    verbose: bool = False

    @classmethod
    def from_env(cls) -> "Config":
        data_dir = Path(_env("DATA_DIR", str(DEFAULT_DATA_DIR))).expanduser()
        languages = tuple(
            p.strip() for p in _env("LANGUAGES", ",".join(DEFAULT_LANGUAGES)).split(",") if p.strip()
        )
        periods = tuple(
            p.strip().lower()
            for p in _env("PERIODS", ",".join(DEFAULT_PERIODS)).split(",")
            if p.strip().lower() in SUPPORTED_PERIODS
        )
        return cls(
            data_dir=data_dir,
            db_path=Path(_env("DB_PATH", str(data_dir / "index.db"))).expanduser(),
            token_file=Path(_env("TOKEN_FILE", str(data_dir / "token"))).expanduser(),
            log_path=Path(_env("LOG_PATH", str(data_dir / "crawler.log"))).expanduser(),
            api_base=_env("API_BASE", "https://api.github.com").rstrip("/"),
            web_base=_env("WEB_BASE", "https://github.com").rstrip("/"),
            graphql_url=_env("GRAPHQL_URL", "https://api.github.com/graphql"),
            api_min_interval=_env_float("API_MIN_INTERVAL", 3.0),
            api_max_interval=_env_float("API_MAX_INTERVAL", 9.0),
            web_min_interval=_env_float("WEB_MIN_INTERVAL", 30.0),
            burst_size=_env_int("BURST_SIZE", 4),
            burst_pause=_env_float("BURST_PAUSE", 45.0),
            core_budget_per_hour=_env_int("CORE_BUDGET_PER_HOUR", 120),
            graphql_budget_per_hour=_env_int("GRAPHQL_BUDGET_PER_HOUR", 240),
            search_budget_per_minute=_env_int("SEARCH_BUDGET_PER_MINUTE", 2),
            search_budget_per_hour=_env_int("SEARCH_BUDGET_PER_HOUR", 200),
            daily_request_cap=_env_int("DAILY_REQUEST_CAP", 2500),

            trending_interval=_env_int("TRENDING_INTERVAL", 2700),
            trending_languages=languages or DEFAULT_LANGUAGES,
            trending_periods=periods or DEFAULT_PERIODS,
            enrich_top_n=_env_int("ENRICH_TOP_N", 5),
            graph_expand_per_cycle=_env_int("GRAPHQL_EXPAND_PER_CYCLE", 2),
            graph_max_depth=_env_int("GRAPH_MAX_DEPTH", 2),
            peer_fetch_count=_env_int("PEER_FETCH_COUNT", 6),
            graph_batch_size=_env_int("GRAPH_BATCH_SIZE", 12),
            max_calls_per_tick=_env_int("MAX_CALLS_PER_TICK", 6),
            tick_interval=_env_int("TICK_INTERVAL", 180),
            tick_interval_max=_env_int("TICK_INTERVAL_MAX", 420),
            network_failure_limit=_env_int("NETWORK_FAILURE_LIMIT", 3),
            per_page=_env_int("PER_PAGE", 30),
            min_stars=_env_int("MIN_STARS", 10),
            exclude_forks=_env_bool("EXCLUDE_FORKS", True),
            verbose=_env_bool("VERBOSE", False),
        )

    def with_overrides(self, **kwargs) -> "Config":
        clean = {k: v for k, v in kwargs.items() if v is not None}
        return replace(self, **clean)

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
