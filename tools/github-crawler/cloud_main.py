#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Cloud Run entrypoint for the durable GitHub crawler & permissioned query API."""
from __future__ import annotations

import logging
import os
import signal
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from crawler.api_server import CrawlerServiceState, TokenAuthorizer, create_server  # noqa: E402
from crawler.config import Config  # noqa: E402
from crawler.gcs_sync import download_db_from_gcs  # noqa: E402
from crawler.store import CrawlerStore  # noqa: E402


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    log = logging.getLogger("crawler.cloud")

    config = Config.from_env()
    config.ensure_dirs()

    gcs_bucket = os.environ.get("GCS_BUCKET", "").strip() or None
    gcs_object = os.environ.get("GCS_OBJECT", "index.db.gz").strip() or "index.db.gz"
    authorizer = TokenAuthorizer.from_json(os.environ.get("CRAWLER_API_TOKENS_JSON"))

    state = CrawlerServiceState(
        config=config,
        authorizer=authorizer,
        gcs_bucket=gcs_bucket,
        gcs_object=gcs_object,
        logger=log,
    )

    def _restore_worker() -> None:
        try:
            if gcs_bucket and not config.db_path.exists():
                log.info("restoring index from gs://%s/%s -> %s", gcs_bucket, gcs_object, config.db_path)
                info = download_db_from_gcs(gcs_bucket, gcs_object, config.db_path)
                state.restore_info = info
                log.info("gcs restore result: %s", info)
            if not config.db_path.exists():
                store = CrawlerStore(config.db_path)
                store.close()
            state.ready = True
            snap = state.status_snapshot()
            log.info(
                "crawler API ready: repos=%d developers=%d edges=%d",
                snap["repos"],
                snap["developers"],
                snap["edges"],
            )
        except Exception:
            log.exception("failed to restore crawler index on boot")
            # Mark ready with empty schema only if DB exists, otherwise keep 503 so Cloud Run restarts cleanly
            if config.db_path.exists():
                state.ready = True

    threading.Thread(target=_restore_worker, daemon=True).start()

    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    server = create_server(host, port, state)

    def _shutdown(signum: int, _frame) -> None:
        log.info("received signal %d, flushing backup if dirty", signum)
        if state.dirty and state.gcs_bucket:
            try:
                with state.write_lock:
                    res = state.backup_to_gcs()
                    log.info("shutdown backup complete: %s", res)
            except Exception:
                log.exception("shutdown backup failed")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    log.info("github-crawler cloud API listening on http://%s:%d", host, port)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
