#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The slow background crawler daemon.

The daemon runs a continuous, budget-paced loop rather than a batch of
cycles separated by long sleeps:

1. **Trending sweep** - one GitHub trending board
   (``/trending/<lang>?since=<period>``), rotating through the configured
   languages and periods. Costs no API quota. Runs every
   ``trending_interval``.
2. **Graph expansion** - takes the next unexpanded developers from the
   local frontier and traverses their follow graph up to two hops. Many
   developers are fetched in ONE GraphQL request, which is what makes the
   crawl fast enough to be worth running.
3. **Relation linking** - derive repo-to-repo similarity edges purely from
   the local index. Costs nothing.

The rate is governed by the hourly budgets in the limiter, not by the loop
structure: the loop asks for work, the limiter says how much is affordable.
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import random
import signal
import sys
import time
from pathlib import Path

from .graph import GraphCrawler
from .heartbeat import Heartbeat, HeartbeatStore, utc_now
from .trending import normalise_language_key, parse_trending_html, trending_url

# The file the menu bar app (or anything else) drops to ask for an
# immediate cycle. The daemon deletes it once it has been honoured.
RUN_NOW_FILE = "run-now"


def build_logger(config) -> logging.Logger:
    logger = logging.getLogger("crawler")
    logger.setLevel(logging.DEBUG if config.verbose else logging.INFO)
    logger.propagate = False
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")

    if config.log_path:
        config.log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            str(config.log_path), maxBytes=5_000_000, backupCount=5
        )
        handler.setFormatter(fmt)
        logger.addHandler(handler)

    stream = logging.StreamHandler(sys.stderr)
    stream.setFormatter(fmt)
    logger.addHandler(stream)
    return logger


class CrawlerDaemon:
    """Owns the crawl loop."""

    def __init__(self, config, client, store, graph: GraphCrawler, logger=None) -> None:
        self.config = config
        self.client = client
        self.store = store
        self.graph = graph
        self.log = logger or logging.getLogger("crawler")
        self._stop = False
        self._rotation = self._build_rotation()
        self._rotation_index = 0
        self._last_sweep = 0.0
        self._last_link = 0.0
        self._ticks = 0
        self._network_failures = 0
        # The heartbeat is how the watchdog tells "alive and working" apart
        # from "alive and wedged".
        self.heartbeat_store = HeartbeatStore(config.data_dir)
        self.heartbeat = Heartbeat(
            status="starting",
            pid=os.getpid(),
            started_at=utc_now(),
        )
        self._publish_heartbeat()

    def _build_rotation(self) -> list[tuple[str, str]]:
        combos = []
        for period in self.config.trending_periods:
            for language in self.config.trending_languages:
                combos.append((normalise_language_key(language), period))
        return combos or [("all", "daily")]

    def _next_combo(self) -> tuple[str, str]:
        combo = self._rotation[self._rotation_index % len(self._rotation)]
        self._rotation_index += 1
        return combo

    def _publish_heartbeat(self) -> None:
        try:
            stats = self.store.graph_stats()
            self.heartbeat.repos = stats["repos"]
            self.heartbeat.developers = stats["developers"]
            self.heartbeat.edges = stats["edges"]
            self.heartbeat.api_calls = self.client.limiter.total_api_calls
            self.heartbeat_store.write(self.heartbeat)
        except Exception as exc:  # a heartbeat failure must never stop a crawl
            self.log.warning("could not write the heartbeat: %s", exc)

    # ------------------------------------------------------------------
    def sweep_trending(self) -> int:
        """One trending board plus enrichment of its top entries."""
        language, period = self._next_combo()
        url = trending_url(self.config.web_base, language, period)
        self.log.info("trending sweep: %s (%s)", language, period)

        html = self.client.fetch_trending_html(language, period)
        if not html:
            self.log.warning("trending fetch failed for %s/%s", language, period)
            self.store.record_trending_run(language, period, 0, "failed", "empty response")
            return 0

        records = parse_trending_html(html, period=period, default_language=language)
        self.log.info("trending %s/%s -> %d repos", language, period, len(records))
        self.store.record_trending_run(language, period, len(records), "ok")

        count = 0
        for record in records[: max(1, self.config.enrich_top_n)]:
            if not self.client.limiter.can_spend("core"):
                self.log.info("core budget reached, deferring enrichment")
                break
            try:
                self.graph.expand_trending_repo(record, depth=0)
                count += 1
            except Exception as exc:
                self.log.warning("enrich failed for %s: %s", record.get("slug"), exc)
        self._last_sweep = time.time()
        return count

    # ------------------------------------------------------------------
    def expand_graph(self, max_calls: int | None = None) -> int:
        """Expand developers from the frontier until the budget runs out.

        One GraphQL request covers a whole batch of developers, so this
        returns the number of developers expanded, not requests made.
        """
        budget = max_calls if max_calls is not None else self.config.max_calls_per_tick
        calls_before = self.client.limiter.total_api_calls
        expanded = 0

        while (self.client.limiter.total_api_calls - calls_before) < budget:
            if not self.client.limiter.can_spend("graphql"):
                self.log.info("graphql budget reached, pausing expansion")
                break
            if not self.client.limiter.can_spend("core"):
                self.log.info("core budget reached, pausing expansion")
                break

            frontier = self.store.unexpanded_developers(self.config.graph_batch_size)
            if not frontier:
                self.log.info("graph frontier is empty")
                break

            try:
                result = self.graph.expand_developers(
                    frontier, depth=self.config.graph_max_depth
                )
                expanded += result["developers"]
                self._network_failures = 0
            except Exception as exc:
                self._network_failures += 1
                self.log.warning(
                    "expansion failed for %s (%d in a row): %s",
                    ", ".join(frontier[:3]), self._network_failures, exc,
                )
                if self._network_failures >= self.config.network_failure_limit:
                    self.log.error(
                        "giving up on this tick: %d consecutive network failures",
                        self._network_failures,
                    )
                    break
                time.sleep(min(60, 5 * self._network_failures))

        return expanded

    # ------------------------------------------------------------------
    def link_related(self) -> int:
        added = self.graph.compute_related_edges()
        if added:
            self.log.info("linked %d related repo pairs", added)
        self._last_link = time.time()
        return added

    # ------------------------------------------------------------------
    def _run_now_requested(self) -> bool:
        """Honour a `run-now` file dropped by the menu bar app."""
        flag = Path(self.config.data_dir) / RUN_NOW_FILE
        if not flag.exists():
            return False
        try:
            flag.unlink()
        except OSError:
            pass
        self.log.info("a cycle was requested")
        return True

    def run_cycle(self) -> dict:
        """One full pass: trending sweep, graph expansion, relation linking."""
        run_id = self.store.start_run("cycle")
        started = time.time()
        self.heartbeat.status = "running"
        self.heartbeat.last_cycle_started_at = utc_now()
        self._publish_heartbeat()

        api_before = self.client.limiter.total_api_calls
        web_before = self.client.limiter.total_web_calls
        trending = 0
        expanded = 0
        related = 0
        status = "ok"
        detail = ""
        try:
            trending = self.sweep_trending()
            expanded = self.expand_graph()
            related = self.link_related()
            detail = "expanded=%d elapsed=%ds" % (expanded, int(time.time() - started))
        except Exception as exc:
            status = "failed"
            detail = str(exc)
            self.log.exception("cycle failed")
            self.store.finish_run(run_id, "failed", detail=detail)
            self.heartbeat.status = "error"
            self.heartbeat.consecutive_errors += 1
            self.heartbeat.last_error = str(exc)
            self._publish_heartbeat()
            raise

        self.store.finish_run(
            run_id, status,
            api_calls=self.client.limiter.total_api_calls - api_before,
            web_calls=self.client.limiter.total_web_calls - web_before,
            repos_seen=trending,
            edges_added=related,
            detail=detail,
        )
        self.heartbeat.status = "running"
        self.heartbeat.cycles += 1
        self.heartbeat.consecutive_errors = 0
        self.heartbeat.last_error = None
        self.heartbeat.last_cycle_finished_at = utc_now()
        self._publish_heartbeat()
        return {
            "trending": trending,
            "expanded": expanded,
            "related": related,
            "api_calls": self.client.limiter.total_api_calls - api_before,
            "web_calls": self.client.limiter.total_web_calls - web_before,
            "detail": detail,
        }

    # ------------------------------------------------------------------
    def run_forever(self) -> None:
        self.log.info(
            "crawler daemon starting: data=%s tick=%ss batch=%d budgets=core:%d/graphql:%d per hour",
            self.config.data_dir,
            self.config.tick_interval,
            self.config.graph_batch_size,
            self.config.core_budget_per_hour,
            self.config.graphql_budget_per_hour,
        )
        self._install_signals()
        self.heartbeat.status = "running"
        self._publish_heartbeat()

        while not self._stop:
            self._ticks += 1
            try:
                forced = self._run_now_requested()
                now = time.time()
                sweep_due = (now - self._last_sweep) >= self.config.trending_interval

                trending = 0
                expanded = 0
                related = 0
                if forced or sweep_due:
                    trending = self.sweep_trending()
                expanded = self.expand_graph()
                # Linking is pure local work; every 10th tick is plenty.
                if self._ticks % 10 == 0:
                    related = self.link_related()

                self.heartbeat.status = "running"
                self.heartbeat.consecutive_errors = 0
                self.heartbeat.last_error = None
                self.heartbeat.cycles += 1
                self.heartbeat.last_cycle_finished_at = utc_now()
                self._publish_heartbeat()

                self.log.info(
                    "tick %d: trending=%d expanded=%d related=%d api_total=%d",
                    self._ticks, trending, expanded, related,
                    self.client.limiter.total_api_calls,
                )
            except Exception as exc:
                # Never let one bad tick kill the daemon.
                self.log.exception("tick failed")
                self.heartbeat.status = "error"
                self.heartbeat.consecutive_errors += 1
                self.heartbeat.last_error = str(exc)
                self._publish_heartbeat()
                time.sleep(60)
                continue

            if self._stop:
                break
            # Sleep in slices so a stop signal is honoured promptly. The
            # interval is drawn from a RANGE, not a fixed value, so the
            # daemon never settles into a metronomic rhythm over days -
            # a machine that does the same thing every 180 seconds for a
            # month is a machine.
            low = self.config.tick_interval
            high = max(low, self.config.tick_interval_max)
            deadline = time.time() + low + (high - low) * random.random()
            while not self._stop and time.time() < deadline:
                time.sleep(min(5.0, max(0.0, deadline - time.time())))

        self.log.info("crawler daemon stopped")
        self.heartbeat.status = "stopped"
        self._publish_heartbeat()

    def stop(self, *_args) -> None:
        self._stop = True

    def _install_signals(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, self.stop)
            except (ValueError, OSError):
                pass


def jitter(seconds: float, spread: float = 0.2) -> float:
    """Add a little jitter so restarts do not align perfectly."""
    return seconds * (1.0 + random.uniform(-spread, spread))
