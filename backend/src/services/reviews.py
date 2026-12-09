from src.database import pool
from src.enums import RunState, Verdict
from src.errors import Problem
from src.models import audit, reviews, runs
from src.services import exports


def read(run_id):
    with pool.connection() as conn:
        review = reviews.retrieve(conn, run_id)
    if review is None:
        raise Problem(404, "review_missing", "The run has no final review.")
    return review


def decide(run_id, actor_id, data):
    with pool.connection() as conn:
        run = runs.retrieve(conn, run_id, lock=True)
        if run is None:
            raise Problem(404, "run_missing", "Run was not found.")
        existing = reviews.retrieve(conn, run_id)
        if existing is not None:
            if existing["verdict"] == data.verdict and existing["note"] == data.note:
                return existing
            raise Problem(409, "review_finalized", "This run already has a final review.")
        if run["state"] != RunState.SUCCEEDED:
            raise Problem(409, "run_not_complete", "Review requires a successful run.")
        if data.verdict == Verdict.APPROVE and not run["report"]["handoff"]["eligible"]:
            raise Problem(409, "gate_not_met", "The reported value did not meet the handoff rule.")
        review = reviews.create(conn, run_id, actor_id, data)
        handoff = run["report"].get("handoff") or {}
        audit.record(conn, actor_id, "review.finalized", run_id, {
            "verdict": data.verdict.value,
            "resolution_policy": handoff.get("resolution_policy"),
            "action": handoff.get("action"),
            "qc_hold_ids": handoff.get("qc_hold_ids", []),
            "review_ids": handoff.get("review_ids", []),
            "admission_mode": (handoff.get("admission") or {}).get("mode"),
            "admitted_count": (handoff.get("admission") or {}).get("admitted_count"),
            "held_count": (handoff.get("admission") or {}).get("held_count"),
        })
    # The approval changes the release visibility; drop any cached publication.
    exports.invalidate_publication(run_id)
    return review
