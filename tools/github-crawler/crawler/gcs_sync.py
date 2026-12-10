#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Zero-dependency Google Cloud Storage atomic SQLite backup & restore helper.

Uses the GCP Metadata Server OAuth2 token on Cloud Run / GCE (or GCS_ACCESS_TOKEN
for local testing) and the standard GCS JSON API over urllib.request.
"""
from __future__ import annotations

import gzip
import json
import os
import shutil
import sqlite3
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

METADATA_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/"
    "instance/service-accounts/default/token"
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_gcp_access_token(timeout: float = 5.0) -> str:
    """Return an OAuth2 access token from GCS_ACCESS_TOKEN or GCP Metadata Server."""
    override = os.environ.get("GCS_ACCESS_TOKEN", "").strip()
    if override:
        return override
    req = urllib.request.Request(
        METADATA_TOKEN_URL,
        headers={"Metadata-Flavor": "Google"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        token = str(data.get("access_token", "")).strip()
        if not token:
            raise RuntimeError("Metadata server returned empty access_token")
        return token


def download_db_from_gcs(
    bucket: str,
    obj_name: str,
    dest_db_path: Path,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Download a gzipped SQLite DB from GCS and atomically replace dest_db_path."""
    token = fetch_gcp_access_token()
    encoded = urllib.parse.quote(obj_name, safe="")
    url = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{encoded}?alt=media"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {token}"},
        method="GET",
    )

    dest_db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_gz = dest_db_path.with_suffix(".db.download.gz")
    tmp_db = dest_db_path.with_suffix(".db.restore.tmp")

    try:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                with open(tmp_gz, "wb") as f_out:
                    shutil.copyfileobj(resp, f_out, length=1024 * 1024)
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return {"restored": False, "reason": "not_found", "bucket": bucket, "object": obj_name}
            raise

        gz_bytes = tmp_gz.stat().st_size
        with gzip.open(tmp_gz, "rb") as f_in, open(tmp_db, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out, length=1024 * 1024)
        tmp_gz.unlink(missing_ok=True)

        # Remove stale WAL/SHM files before atomically swapping restored DB in place
        for suffix in ("-wal", "-shm"):
            Path(str(dest_db_path) + suffix).unlink(missing_ok=True)
        os.replace(tmp_db, dest_db_path)
        db_bytes = dest_db_path.stat().st_size
        return {
            "restored": True,
            "bucket": bucket,
            "object": obj_name,
            "gz_bytes": gz_bytes,
            "db_bytes": db_bytes,
            "restored_at": _utc_now(),
        }
    finally:
        tmp_gz.unlink(missing_ok=True)
        tmp_db.unlink(missing_ok=True)


def upload_db_to_gcs(
    db_path: Path,
    bucket: str,
    obj_name: str,
    timeout: float = 180.0,
) -> dict[str, Any]:
    """Take a consistent SQLite online backup, gzip it, and upload atomically to GCS."""
    if not db_path.exists():
        raise FileNotFoundError(f"SQLite DB not found: {db_path}")

    token = fetch_gcp_access_token()
    encoded = urllib.parse.quote(obj_name, safe="")
    url = f"https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o?uploadType=media&name={encoded}"

    tmp_dir = Path(tempfile.mkdtemp(prefix="crawler-gcs-"))
    snap_path = tmp_dir / "snapshot.db"
    gz_path = tmp_dir / "snapshot.db.gz"
    try:
        src = sqlite3.connect(str(db_path), timeout=30.0)
        dst = sqlite3.connect(str(snap_path))
        try:
            with dst:
                src.backup(dst)
        finally:
            dst.close()
            src.close()

        with open(snap_path, "rb") as f_in, gzip.open(gz_path, "wb", compresslevel=3) as f_out:
            shutil.copyfileobj(f_in, f_out, length=1024 * 1024)
        snap_path.unlink(missing_ok=True)

        gz_bytes = gz_path.stat().st_size
        with open(gz_path, "rb") as f_body:
            body_bytes = f_body.read()
        gz_path.unlink(missing_ok=True)

        req = urllib.request.Request(
            url,
            data=body_bytes,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/gzip",
                "Content-Length": str(len(body_bytes)),
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
        return {
            "uploaded": True,
            "bucket": bucket,
            "object": obj_name,
            "uploaded_bytes": gz_bytes,
            "generation": meta.get("generation"),
            "updated_at": _utc_now(),
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
