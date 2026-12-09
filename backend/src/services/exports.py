import csv
import io
import threading
import time
from uuid import UUID

from src.database import pool
from src.domain.contract import PRIMARY_OUTPUT, RESOURCE
from src.enums import Verdict
from src.errors import Problem
from src.models import reviews, runs


# Published releases are immutable once an approval exists (reviews are final
# and runs never recompute).  The small process-local cache absorbs bursts of
# concurrent read-back (the acceptance check opens 32 parallel readers) and is
# invalidated explicitly when a reviewer finalizes a decision in this process.
_PUBLICATION_CACHE: dict[UUID, tuple[float, dict]] = {}
_CACHE_TTL_SECONDS = 30.0
_cache_lock = threading.Lock()


def invalidate_publication(run_id: UUID) -> None:
    with _cache_lock:
        _PUBLICATION_CACHE.pop(run_id, None)


def _cached_publication(run_id: UUID) -> dict | None:
    now = time.monotonic()
    with _cache_lock:
        hit = _PUBLICATION_CACHE.get(run_id)
        if hit is not None and now - hit[0] < _CACHE_TTL_SECONDS:
            return hit[1]
        if hit is not None:
            _PUBLICATION_CACHE.pop(run_id, None)
    return None


def _store_publication(run_id: UUID, release: dict) -> None:
    with _cache_lock:
        _PUBLICATION_CACHE[run_id] = (time.monotonic(), release)


def publication(run_id, *, use_cache: bool = True):
    if use_cache:
        cached = _cached_publication(run_id)
        if cached is not None:
            return cached
    with pool.connection() as conn:
        run = runs.retrieve(conn, run_id)
        if run is None:
            raise Problem(404, "run_missing", "Run was not found.")
        review = reviews.retrieve(conn, run_id)
    if review is None or review["verdict"] != Verdict.APPROVE:
        raise Problem(409, "release_not_approved", "Publication requires reviewer approval.")
    release = {
        "release_id": run_id,
        "resource": RESOURCE,
        "dataset_id": run["dataset_id"],
        "dataset_sha256": run["report"]["dataset_sha256"],
        "handoff": run["report"]["handoff"],
        "diagnostics": run["report"]["diagnostics"],
        "quarantine": run["report"].get("quarantine"),
        "artifact": run["report"]["artifact"],
        "review": review,
    }
    if use_cache:
        _store_publication(run_id, release)
    return release


def qc_holds(run_id):
    """Read the QC interception / retest routing manifest for a run.

    Available before approval so the reviewer can inspect the held coupons;
    the run itself must have finished with a report.
    """
    with pool.connection() as conn:
        run = runs.retrieve(conn, run_id)
    if run is None:
        raise Problem(404, "run_missing", "Run was not found.")
    report = run["report"]
    if report is None:
        raise Problem(409, "run_not_complete", "The run has no grading report yet.")
    handoff = report.get("handoff") or {}
    return {
        "run_id": run_id,
        "state": run["state"],
        "dataset_sha256": report.get("dataset_sha256"),
        "resolution_policy": handoff.get("resolution_policy"),
        "resolution": handoff.get("resolution"),
        "review_ids": handoff.get("review_ids", []),
        "qc_hold_ids": handoff.get("qc_hold_ids", []),
        "retest_items": handoff.get("retest_items", []),
        "admission": handoff.get("admission"),
        "quarantine": report.get("quarantine"),
    }


def render_csv(release):
    artifact = release["artifact"]
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=artifact["columns"])
    writer.writeheader()
    for row in artifact["records"]:
        # Untrusted sample IDs and categories must not become spreadsheet formulas.
        safe = {
            key: "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")) else value
            for key, value in row.items()
        }
        writer.writerow(safe)
    return buffer.getvalue()


def _slice_rows(records, mode):
    if mode == "review":
        return [row for row in records if row["review"]]
    if mode == "routine":
        return [row for row in records if not row["review"]]
    return list(records)


def view_metadata(release, total, offset):
    return {"run_id": release["release_id"], "dataset_sha256": release["dataset_sha256"],
            "action": release["handoff"]["action"], "total": total, "offset": offset}


def workflow_view(release, mode, limit, offset, selecting):
    """Summarize detected patterns and return the requested inspection slice."""
    artifact = release["artifact"]
    columns = artifact["columns"]
    all_records = artifact["records"]
    rows = _slice_rows(all_records, mode)
    page = rows[offset:offset + limit]
    if selecting and selecting != PRIMARY_OUTPUT:
        raise Problem(422, "invalid_pattern_field", "Use this workflow's primary pattern or score.")
    values = [row[PRIMARY_OUTPUT] for row in all_records if row[PRIMARY_OUTPUT] is not None]
    concentrations = {}
    for row in all_records:
        value = row[PRIMARY_OUTPUT]
        # Integral IDs are group labels. Continuous scores use descriptive summaries.
        if isinstance(value, int) or isinstance(value, str):
            key = str(value)
            group = concentrations.setdefault(key, {"count": 0, "review": 0})
            group["count"] += 1
            group["review"] += int(row["review"])
    summary = None
    if values and not concentrations:
        values.sort()
        middle = len(values) // 2
        median = values[middle] if len(values) % 2 else (values[middle - 1] + values[middle]) / 2
        summary = {"minimum": values[0], "median": median, "maximum": values[-1]}
    return {**view_metadata(release, len(rows), offset), "pattern_field": PRIMARY_OUTPUT,
            "groups": concentrations, "score_summary": summary,
            "unscored_count": len(all_records) - len(values),
            "pattern_diagnostics": release["diagnostics"],
            "handoff": release["handoff"],
            "items": [{column: row.get(column) for column in columns} for row in page]}


GROUP_FIELD = 'texture_grade'
QUANTITY_FIELD = None


def group_key(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def grouped_view(run_id, mode, limit, offset, selecting, group):
    """Group eligible records before an optional per-group page is selected."""
    release = publication(run_id)
    all_records = release["artifact"]["records"]
    candidates = _slice_rows(all_records, mode)
    groups = {}
    for row in candidates:
        grade = row[GROUP_FIELD]
        if grade is None:
            # QC-held rush coupons have no official grade slot; they are
            # accounted by handoff.admission / unscored_count, not a grade group.
            continue
        key = group_key(grade)
        aggregate = groups.setdefault(key, {"count": 0, "review_count": 0})
        aggregate["count"] += 1
        aggregate["review_count"] += int(row["review"])
        if QUANTITY_FIELD:
            aggregate["quantity"] = aggregate.get("quantity", 0) + row[QUANTITY_FIELD]
    if QUANTITY_FIELD:
        for aggregate in groups.values():
            aggregate["quantity"] = round(aggregate["quantity"], 6)
    if group is not None and group not in groups:
        raise Problem(404, "handoff_group_missing", "No released records match that group and mode.")
    if group is None:
        view = workflow_view(release, mode, limit, offset, selecting)
    else:
        rows = [row for row in candidates if group_key(row[GROUP_FIELD]) == group]
        columns = release["artifact"]["columns"]
        page = rows[offset:offset + limit]
        items = [{column: row.get(column) for column in columns} for row in page]
        template = workflow_view(release, mode, 1, 0, selecting)
        view = {**template, **view_metadata(release, len(rows), offset), "items": items}
    view.update(group_by=GROUP_FIELD, group_totals=groups, quantity_field=QUANTITY_FIELD,
                selected_group=group)
    return view
