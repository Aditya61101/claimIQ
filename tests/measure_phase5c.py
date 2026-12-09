"""Run the modest Stage 5C performance smoke on the patched project runtime."""

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.core.migrations import MigrationManager
from claimiq.services.common import ServiceContext
from claimiq.storage.local import DocumentCategory

from test_policy_retrieval import (
    PublishedScope,
    manifest,
    register,
    request,
    selection,
    source,
)


def milliseconds(seconds):
    return round(seconds * 1_000, 2)


def main():
    fixtures = Path(__file__).parent / "fixtures" / "phase5b"
    wording = "\n".join(
        json.loads((fixtures / "wording-source.json").read_text(encoding="utf-8"))[
            "pages"
        ]
    )
    original = ServiceContext.operation
    hold = []

    @contextmanager
    def timed(context, **options):
        entered = None
        with original(context, **options) as session:
            if options.get("write"):
                entered = perf_counter()
            yield session
        if entered is not None:
            hold.append(perf_counter() - entered)

    with TemporaryDirectory(prefix="c5") as tmp:
        root = Path(tmp)
        settings = Settings(data_dir=root / "workspace")
        MigrationManager(settings).upgrade_to_head()
        with create_application(settings) as app:
            svc = app.services
            retrieval = svc.policy_retrieval
            policy = register(app, "Synthetic benchmark")
            selected = [
                source(app, root, "wording", wording),
                source(
                    app,
                    root,
                    "schedule",
                    (fixtures / "schedule.txt").read_text(encoding="utf-8"),
                ),
                source(
                    app,
                    root,
                    "endorsement",
                    (fixtures / "endorsement.txt").read_text(encoding="utf-8"),
                ),
            ]
            for document, _ in selected:
                svc.documents.associate(
                    document.revision.id, DocumentCategory.POLICY, policy.version.id
                )
            svc.policies.publish(policy.version.id)
            sealed = manifest(
                retrieval, policy.version.id, *(selection(gen) for _, gen in selected)
            )
            query = request(
                PublishedScope(
                    policy_version_id=policy.version.id, manifest_id=sealed.id
                )
            )
            distractors = [
                source(
                    app,
                    root,
                    f"distractor-{doc}",
                    "\n".join(
                        f"{number}.1 Room rent and co-payment\n"
                        f"Room rent is INR {4_000 + doc * 100 + number}"
                        " for a synthetic plan."
                        for number in range(1, 31)
                    ),
                )
                for doc in range(12)
            ]
            builds = []
            with patch.object(ServiceContext, "operation", timed):
                for _, gen in (*selected, *distractors):
                    started = perf_counter()
                    retrieval.build_index(gen.id)
                    builds.append(perf_counter() - started)
            retrieval.search(query)
            warm = []
            for _ in range(25):
                started = perf_counter()
                response = retrieval.search(query)
                warm.append(perf_counter() - started)
            with app.database.engine.connect() as db:
                rows = db.exec_driver_sql(
                    "SELECT count(*) FROM policy_fts"
                ).scalar_one()
                storage = db.exec_driver_sql(
                    "SELECT sum(pgsize) FROM dbstat WHERE name GLOB 'policy_fts_*'"
                ).scalar_one()
        cold = []
        for _ in range(5):
            with create_application(settings) as app:
                started = perf_counter()
                app.services.policy_retrieval.search(query)
                cold.append(perf_counter() - started)
        print(
            json.dumps(
                {
                    "sqlite": sqlite3.sqlite_version,
                    "generations": len(builds),
                    "selected_documents": len(selected),
                    "projection_rows": rows,
                    "build_median_ms": milliseconds(median(builds)),
                    "build_max_ms": milliseconds(max(builds)),
                    "write_body_commit_median_ms": milliseconds(median(hold)),
                    "write_body_commit_max_ms": milliseconds(max(hold)),
                    "warm_median_ms": milliseconds(median(warm)),
                    "warm_p95_ms": milliseconds(sorted(warm)[23]),
                    "fresh_connection_median_ms": milliseconds(median(cold)),
                    "fts_pages_bytes": storage,
                    "response_bytes": len(response.model_dump_json().encode("utf-8")),
                    "hits": len(response.hits),
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
