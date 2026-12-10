#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Scoped Bearer-token HTTP API server for the cloud GitHub crawler index.

Pure Python standard library (http.server.ThreadingHTTPServer + sqlite3 + hmac).
Allows external services (such as SuperUI) to query the 215k+ repo index using
permissioned least-privilege tokens, while serializing crawl ticks, merges, and
GCS backups behind a single write lock.
"""
from __future__ import annotations

import gzip
import hmac
import json
import logging
import os
import sqlite3
import tempfile
import threading
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from .config import Config
from .gcs_sync import upload_db_to_gcs
from .store import CrawlerStore

MAX_MERGE_BYTES = 64 * 1024 * 1024


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class TokenEntry:
    name: str
    token: str
    scopes: frozenset[str]


class TokenAuthorizer:
    """Constant-time Bearer token validator with per-route scope enforcement."""

    def __init__(self, entries: list[TokenEntry]) -> None:
        self._entries = list(entries)

    @classmethod
    def from_json(cls, raw: str | None) -> "TokenAuthorizer":
        if not raw or not raw.strip():
            return cls([])
        parsed = json.loads(raw)
        entries: list[TokenEntry] = []
        if isinstance(parsed, list):
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                tok = str(item.get("token", "")).strip()
                name = str(item.get("name", "unnamed")).strip() or "unnamed"
                scopes = frozenset(str(s).strip() for s in item.get("scopes", []) if str(s).strip())
                if tok:
                    entries.append(TokenEntry(name=name, token=tok, scopes=scopes))
        return cls(entries)

    def authenticate(self, auth_header: str | None) -> TokenEntry | None:
        if not auth_header:
            return None
        parts = auth_header.strip().split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        candidate = parts[1].strip()
        if not candidate:
            return None
        matched: TokenEntry | None = None
        for entry in self._entries:
            if hmac.compare_digest(candidate, entry.token):
                matched = entry
        return matched

    def authorize(self, auth_header: str | None, required_scope: str) -> tuple[TokenEntry | None, int, str]:
        entry = self.authenticate(auth_header)
        if entry is None:
            return None, 401, "Unauthorized: valid Bearer token required"
        if required_scope not in entry.scopes and "*" not in entry.scopes:
            return entry, 403, f"Forbidden: token '{entry.name}' lacks scope '{required_scope}'"
        return entry, 200, "ok"


class CrawlerServiceState:
    """Shared server state coordinating readiness, SQLite queries, ticks, and GCS backups."""

    def __init__(
        self,
        config: Config,
        authorizer: TokenAuthorizer,
        gcs_bucket: str | None = None,
        gcs_object: str = "index.db.gz",
        tick_fn: Callable[[Config], dict[str, Any]] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self.authorizer = authorizer
        self.gcs_bucket = (gcs_bucket or "").strip() or None
        self.gcs_object = gcs_object
        self.tick_fn = tick_fn
        self.log = logger or logging.getLogger("crawler.api")
        self.write_lock = threading.Lock()
        self.ready = False
        self.dirty = False
        self.last_backup_at: str | None = None
        self.last_tick_at: str | None = None
        self.restore_info: dict[str, Any] = {}

    def _open_ro(self) -> sqlite3.Connection:
        db_path = self.config.db_path
        if not db_path.exists():
            # Initialize schema if starting on an empty DB
            store = CrawlerStore(db_path)
            store.close()
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15.0)
        conn.row_factory = sqlite3.Row
        return conn

    def status_snapshot(self) -> dict[str, Any]:
        conn = self._open_ro()
        try:
            repos = conn.execute("SELECT COUNT(*) FROM repos").fetchone()[0]
            developers = conn.execute("SELECT COUNT(*) FROM developers").fetchone()[0]
            edges = conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
            snapshots = conn.execute("SELECT COUNT(*) FROM repo_snapshots").fetchone()[0]
            cycles = conn.execute("SELECT COUNT(*) FROM runs WHERE status = 'ok'").fetchone()[0]
            latest_run = conn.execute(
                "SELECT MAX(COALESCE(finished_at, started_at)) FROM runs"
            ).fetchone()[0]
            latest_seen = conn.execute("SELECT MAX(last_seen_at) FROM repos").fetchone()[0]
        finally:
            conn.close()

        return {
            "connected": True,
            "status": "running",
            "source": "cloud_api",
            "repos": int(repos),
            "developers": int(developers),
            "edges": int(edges),
            "snapshots": int(snapshots),
            "cycles": int(cycles),
            "updated_at": self.last_tick_at or latest_run or latest_seen,
            "last_backup_at": self.last_backup_at,
            "gcs_bucket": self.gcs_bucket,
            "gcs_object": self.gcs_object if self.gcs_bucket else None,
        }

    def query_repo_stats(self, slugs: list[str]) -> dict[str, dict[str, Any]]:
        clean = [s.strip().lower() for s in slugs if isinstance(s, str) and s.strip()][:200]
        if not clean:
            return {}
        placeholders = ",".join("?" for _ in clean)
        conn = self._open_ro()
        try:
            rows = conn.execute(
                f"""
                SELECT r.slug, r.stars, r.forks, COALESCE(r.pushed_at, '') AS pushed_at,
                       COALESCE(s.stars_in_period, 0) AS stars_in_period,
                       MAX(COALESCE(s.star_delta, 0), 0) AS star_delta,
                       s.trending_rank
                FROM repos r
                LEFT JOIN (
                    SELECT slug,
                           MAX(COALESCE(stars_in_period, 0)) AS stars_in_period,
                           MAX(stars) - MIN(stars) AS star_delta,
                           MIN(CASE WHEN trending_rank > 0 THEN trending_rank END) AS trending_rank
                    FROM repo_snapshots
                    GROUP BY slug
                ) s ON s.slug = r.slug
                WHERE lower(r.slug) IN ({placeholders})
                """,
                clean,
            ).fetchall()
        finally:
            conn.close()

        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            out[str(r["slug"]).lower()] = {
                "slug": r["slug"],
                "stars": int(r["stars"] or 0),
                "forks": int(r["forks"] or 0),
                "pushed_at": r["pushed_at"] or "",
                "stars_in_period": int(r["stars_in_period"] or 0),
                "star_delta": int(r["star_delta"] or 0),
                "trending_rank": r["trending_rank"],
            }
        return out

    def query_rising_security_repos(
        self,
        min_stars: int = 50,
        created_after: str | None = None,
        limit: int = 80,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 100))
        min_stars = max(0, int(min_stars))
        params: list[Any] = [min_stars]
        created_clause = ""
        if created_after:
            created_clause = "AND (r.created_at IS NULL OR r.created_at = '' OR r.created_at >= ?)"
            params.append(created_after)
        params.append(limit)

        conn = self._open_ro()
        try:
            rows = conn.execute(
                f"""
                SELECT
                    r.slug, r.owner, r.name, r.description, r.html_url, r.homepage,
                    r.language, r.topics, r.stars, r.forks, r.created_at, r.pushed_at,
                    COALESCE(s.stars_in_period, 0) AS stars_in_period,
                    MAX(COALESCE(s.star_delta, 0), 0) AS star_delta,
                    s.trending_rank,
                    s.crawler_observed_at
                FROM repos r
                LEFT JOIN (
                    SELECT slug,
                           MAX(COALESCE(stars_in_period, 0)) AS stars_in_period,
                           MAX(stars) - MIN(stars) AS star_delta,
                           MIN(CASE WHEN trending_rank > 0 THEN trending_rank END) AS trending_rank,
                           MAX(observed_at) AS crawler_observed_at
                    FROM repo_snapshots
                    GROUP BY slug
                ) s ON s.slug = r.slug
                WHERE r.archived = 0
                  AND r.is_fork = 0
                  AND r.stars >= ?
                  {created_clause}
                  AND lower(r.name) NOT LIKE 'awesome%'
                  AND lower(COALESCE(r.description, '')) NOT LIKE '%curated list%'
                  AND lower(COALESCE(r.description, '')) NOT LIKE '%cheatsheet%'
                  AND lower(COALESCE(r.description, '')) NOT LIKE '%awesome list%'
                  AND (
                    lower(COALESCE(r.description, '') || ' ' || COALESCE(r.topics, '') || ' ' || r.name) LIKE '%security%'
                    OR lower(COALESCE(r.description, '') || ' ' || COALESCE(r.topics, '') || ' ' || r.name) LIKE '%cyber%'
                    OR lower(COALESCE(r.description, '') || ' ' || COALESCE(r.topics, '') || ' ' || r.name) LIKE '%threat%'
                    OR lower(COALESCE(r.description, '') || ' ' || COALESCE(r.topics, '') || ' ' || r.name) LIKE '%pentest%'
                    OR lower(COALESCE(r.description, '') || ' ' || COALESCE(r.topics, '') || ' ' || r.name) LIKE '%vuln%'
                    OR lower(COALESCE(r.description, '') || ' ' || COALESCE(r.topics, '') || ' ' || r.name) LIKE '%siem%'
                    OR (' ' || replace(replace(lower(COALESCE(r.description, '') || ' ' || COALESCE(r.topics, '')), ',', ' '), '-', ' ') || ' ') LIKE '% soc %'
                    OR lower(COALESCE(r.description, '') || ' ' || COALESCE(r.topics, '') || ' ' || r.name) LIKE '%osint%'
                    OR lower(COALESCE(r.description, '') || ' ' || COALESCE(r.topics, '') || ' ' || r.name) LIKE '%red team%'
                    OR lower(COALESCE(r.description, '') || ' ' || COALESCE(r.topics, '') || ' ' || r.name) LIKE '%red-team%'
                    OR lower(COALESCE(r.description, '') || ' ' || COALESCE(r.topics, '') || ' ' || r.name) LIKE '%ebpf%'
                    OR lower(COALESCE(r.description, '') || ' ' || COALESCE(r.topics, '') || ' ' || r.name) LIKE '%malware%'
                    OR lower(COALESCE(r.description, '') || ' ' || COALESCE(r.topics, '') || ' ' || r.name) LIKE '%appsec%'
                    OR lower(COALESCE(r.description, '') || ' ' || COALESCE(r.topics, '') || ' ' || r.name) LIKE '%secops%'
                  )
                  AND (
                    r.language IN ('TypeScript', 'JavaScript', 'Vue', 'Svelte', 'Go', 'Python', 'Rust')
                    OR lower(COALESCE(r.description, '') || ' ' || COALESCE(r.topics, '')) LIKE '%dashboard%'
                    OR lower(COALESCE(r.description, '') || ' ' || COALESCE(r.topics, '')) LIKE '%ui%'
                    OR lower(COALESCE(r.description, '') || ' ' || COALESCE(r.topics, '')) LIKE '%platform%'
                    OR lower(COALESCE(r.description, '') || ' ' || COALESCE(r.topics, '')) LIKE '%web%'
                  )
                  AND (
                    COALESCE(s.stars_in_period, 0) > 0
                    OR COALESCE(s.star_delta, 0) > 0
                    OR r.created_at >= '2025-06-01'
                  )
                ORDER BY
                  (COALESCE(s.stars_in_period, 0) + MAX(COALESCE(s.star_delta, 0), 0)) DESC,
                  r.stars DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        finally:
            conn.close()

        return [dict(r) for r in rows]

    def query_discover_security_ui_repos(
        self,
        min_stars: int = 400,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 100))
        min_stars = max(0, int(min_stars))
        conn = self._open_ro()
        try:
            rows = conn.execute(
                """
                SELECT r.slug, r.owner, r.name, COALESCE(r.description, '') AS description,
                       r.html_url, COALESCE(r.homepage, '') AS homepage,
                       COALESCE(r.language, '') AS language,
                       COALESCE(r.topics, '[]') AS topics, r.stars, r.forks,
                       COALESCE(r.created_at, '') AS created_at,
                       COALESCE(r.pushed_at, '') AS pushed_at,
                       COALESCE(s.stars_in_period, 0) AS stars_in_period,
                       MAX(COALESCE(s.star_delta, 0), 0) AS star_delta
                FROM repos r
                LEFT JOIN (
                    SELECT slug,
                           MAX(COALESCE(stars_in_period, 0)) AS stars_in_period,
                           MAX(stars) - MIN(stars) AS star_delta
                    FROM repo_snapshots
                    GROUP BY slug
                ) s ON s.slug = r.slug
                WHERE r.archived = 0
                  AND r.is_fork = 0
                  AND r.stars >= ?
                  AND lower(r.name) NOT LIKE 'awesome%'
                  AND (
                    lower(COALESCE(r.description,'') || ' ' || COALESCE(r.topics,'')) LIKE '%siem%'
                    OR lower(COALESCE(r.description,'') || ' ' || COALESCE(r.topics,'')) LIKE '%threat intelligence%'
                    OR lower(COALESCE(r.description,'') || ' ' || COALESCE(r.topics,'')) LIKE '%incident response%'
                    OR lower(COALESCE(r.description,'') || ' ' || COALESCE(r.topics,'')) LIKE '%vulnerability management%'
                    OR lower(COALESCE(r.description,'') || ' ' || COALESCE(r.topics,'')) LIKE '%security dashboard%'
                    OR lower(COALESCE(r.description,'') || ' ' || COALESCE(r.topics,'')) LIKE '%ai pentest%'
                    OR lower(COALESCE(r.description,'') || ' ' || COALESCE(r.topics,'')) LIKE '%ai%security%'
                    OR lower(COALESCE(r.description,'') || ' ' || COALESCE(r.topics,'')) LIKE '%attack path%'
                    OR lower(COALESCE(r.description,'') || ' ' || COALESCE(r.topics,'')) LIKE '%soar%'
                  )
                  AND r.language IN ('TypeScript', 'JavaScript', 'Vue', 'Svelte', 'Python', 'Go', 'Rust')
                ORDER BY (COALESCE(s.stars_in_period, 0) + MAX(COALESCE(s.star_delta, 0), 0)) DESC, r.stars DESC
                LIMIT ?
                """,
                (min_stars, limit),
            ).fetchall()
        finally:
            conn.close()
        return [dict(r) for r in rows]

    def search_repos(
        self,
        q: str = "",
        language: str = "",
        min_stars: int = 0,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 100))
        clauses = ["archived = 0", "is_fork = 0", "stars >= ?"]
        params: list[Any] = [max(0, int(min_stars))]
        if q.strip():
            like = f"%{q.strip().lower()}%"
            clauses.append("(lower(slug) LIKE ? OR lower(COALESCE(description, '')) LIKE ? OR lower(COALESCE(topics, '')) LIKE ?)")
            params.extend([like, like, like])
        if language.strip():
            clauses.append("lower(COALESCE(language, '')) = ?")
            params.append(language.strip().lower())
        params.append(limit)
        conn = self._open_ro()
        try:
            rows = conn.execute(
                f"""
                SELECT slug, owner, name, description, html_url, homepage, language, topics,
                       stars, forks, created_at, pushed_at, last_seen_at
                FROM repos
                WHERE {' AND '.join(clauses)}
                ORDER BY stars DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        finally:
            conn.close()
        return [dict(r) for r in rows]

    def backup_to_gcs(self) -> dict[str, Any]:
        if not self.gcs_bucket:
            return {"uploaded": False, "reason": "no_gcs_bucket"}
        res = upload_db_to_gcs(self.config.db_path, self.gcs_bucket, self.gcs_object)
        self.last_backup_at = res.get("updated_at") or _utc_now()
        self.dirty = False
        return res

    def run_tick(self) -> dict[str, Any]:
        with self.write_lock:
            if self.tick_fn is not None:
                cycle = self.tick_fn(self.config)
            else:
                from .cli import _build_stack
                from .daemon import CrawlerDaemon

                token, _source, store, _limiter, client, graph = _build_stack(self.config, self.log)
                _ = token
                try:
                    daemon = CrawlerDaemon(self.config, client, store, graph, self.log)
                    cycle = daemon.run_cycle()
                finally:
                    store.close()
            self.last_tick_at = _utc_now()
            self.dirty = True
            backup = self.backup_to_gcs()
            status = self.status_snapshot()
            return {"ok": True, "cycle": cycle, "backup": backup, "repos": status["repos"]}

    def merge_gzipped_db(self, gz_payload: bytes) -> dict[str, Any]:
        if len(gz_payload) > MAX_MERGE_BYTES:
            raise ValueError(f"Payload exceeds {MAX_MERGE_BYTES} bytes")
        with self.write_lock:
            tmp_path = Path(tempfile.mkstemp(prefix="crawler-merge-", suffix=".db")[1])
            try:
                raw_db = gzip.decompress(gz_payload)
                tmp_path.write_bytes(raw_db)
                store = CrawlerStore(self.config.db_path)
                try:
                    merge_stats = store.merge_index(tmp_path)
                finally:
                    store.close()
                self.dirty = True
                backup = self.backup_to_gcs()
                return {"ok": True, "merge": merge_stats, "backup": backup}
            finally:
                tmp_path.unlink(missing_ok=True)


def create_server(host: str, port: int, state: CrawlerServiceState) -> ThreadingHTTPServer:
    class CrawlerRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            state.log.info("%s - %s", self.address_string(), fmt % args)

        def _send_json(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _require_scope(self, scope: str) -> TokenEntry | None:
            if not state.ready:
                self._send_json(503, {"error": "Service restoring index from GCS, retry shortly"})
                return None
            entry, status, msg = state.authorizer.authorize(self.headers.get("Authorization"), scope)
            if status != 200:
                self._send_json(status, {"error": msg})
                return None
            return entry

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            if length > 2 * 1024 * 1024:
                raise ValueError("JSON body too large")
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)

            if parsed.path == "/health":
                repos = 0
                if state.ready and state.config.db_path.exists():
                    try:
                        repos = state.status_snapshot()["repos"]
                    except Exception:
                        repos = 0
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "ready": state.ready,
                        "repos": repos,
                        "last_backup_at": state.last_backup_at,
                    },
                )
                return

            if parsed.path == "/v1/status":
                if not self._require_scope("read:status"):
                    return
                self._send_json(200, state.status_snapshot())
                return

            if parsed.path == "/v1/repos/rising":
                if not self._require_scope("read:rising"):
                    return
                min_stars = int(qs.get("min_stars", ["50"])[0])
                created_after = qs.get("created_after", [""])[0] or None
                limit = int(qs.get("limit", ["80"])[0])
                items = state.query_rising_security_repos(
                    min_stars=min_stars, created_after=created_after, limit=limit
                )
                self._send_json(200, {"crawler_status": state.status_snapshot(), "items": items})
                return

            if parsed.path == "/v1/repos/discover":
                if not self._require_scope("read:discover"):
                    return
                min_stars = int(qs.get("min_stars", ["400"])[0])
                limit = int(qs.get("limit", ["50"])[0])
                items = state.query_discover_security_ui_repos(min_stars=min_stars, limit=limit)
                self._send_json(200, {"crawler_status": state.status_snapshot(), "items": items})
                return

            if parsed.path == "/v1/repos/search":
                if not self._require_scope("read:repos"):
                    return
                q = qs.get("q", [""])[0]
                language = qs.get("language", [""])[0]
                min_stars = int(qs.get("min_stars", ["0"])[0])
                limit = int(qs.get("limit", ["30"])[0])
                items = state.search_repos(q=q, language=language, min_stars=min_stars, limit=limit)
                self._send_json(200, {"items": items})
                return

            self._send_json(404, {"error": f"Not found: {parsed.path}"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            try:
                if parsed.path == "/v1/repos/stats":
                    if not self._require_scope("read:repos"):
                        return
                    body = self._read_json_body()
                    slugs = body.get("slugs", [])
                    if not isinstance(slugs, list):
                        self._send_json(400, {"error": "slugs must be a JSON array"})
                        return
                    stats = state.query_repo_stats([str(s) for s in slugs])
                    self._send_json(200, {"stats": stats})
                    return

                if parsed.path == "/v1/tick":
                    entry = self._require_scope("admin:tick")
                    if not entry:
                        return
                    state.log.info("tick triggered by token=%s", entry.name)
                    result = state.run_tick()
                    self._send_json(200, result)
                    return

                if parsed.path == "/v1/backup":
                    entry = self._require_scope("admin:backup")
                    if not entry:
                        return
                    state.log.info("backup triggered by token=%s", entry.name)
                    with state.write_lock:
                        result = state.backup_to_gcs()
                    self._send_json(200, {"ok": True, "backup": result})
                    return

                if parsed.path == "/v1/merge":
                    entry = self._require_scope("write:merge")
                    if not entry:
                        return
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    if length <= 0 or length > MAX_MERGE_BYTES:
                        self._send_json(400, {"error": "Invalid merge payload size"})
                        return
                    raw = self.rfile.read(length)
                    state.log.info("merge triggered by token=%s bytes=%d", entry.name, len(raw))
                    result = state.merge_gzipped_db(raw)
                    self._send_json(200, result)
                    return

                self._send_json(404, {"error": f"Not found: {parsed.path}"})
            except ValueError as err:
                self._send_json(400, {"error": str(err)})
            except Exception as err:
                state.log.exception("request failed on %s", parsed.path)
                self._send_json(500, {"error": str(err)})

    server = ThreadingHTTPServer((host, port), CrawlerRequestHandler)
    server.daemon_threads = True
    return server
