"""Regression tests for the ceiling-rush (冲顶片) handoff repair.

These are pure domain tests: they exercise the deterministic grading,
quarantine screening and handoff policy without PostgreSQL/Redis.  The
end-to-end API/concurrency checks live in the task verification scripts.
"""
from collections import Counter

import pytest

from src.domain import algorithm, decision, quarantine
from src.domain.contract import Parameters
from src.domain.fixture import sample_rows


RUSH_ID = "mat-rush-ceiling-001"
RUSH_ROW = {
    "id": RUSH_ID,
    "dry_grip": 2.0,
    "wet_grip": 1.6,
    "relief_mm": 5.0,
    "recovery_pct": 100.0,
}


@pytest.fixture(scope="module")
def clean_rows():
    return sample_rows()


@pytest.fixture(scope="module")
def clean_result(clean_rows):
    return algorithm.evaluate(clean_rows, Parameters())


def test_clean_lot_is_not_quarantined_and_keeps_55_65_60(clean_result):
    assert clean_result["quarantine"]["screened_count"] == 0
    counts = Counter(r["texture_grade"] for r in clean_result["records"])
    assert counts == {1: 55, 2: 65, 3: 60}
    handoff = decision.handoff(clean_result)
    assert handoff["eligible"] is True
    assert handoff["action"] == "release_texture_grade_guide"
    assert handoff["resolution_policy"] == "standard_grade_gate"
    # The nine fuzzy transition coupons remain the review set.
    assert len(handoff["review_ids"]) == 9


def test_ceiling_rush_does_not_change_normal_grades(clean_rows, clean_result):
    baseline = {r["id"]: r["texture_grade"] for r in clean_result["records"]}
    result = algorithm.evaluate(clean_rows + [RUSH_ROW], Parameters())
    records = result["records"]

    assert len(records) == 181  # the rush record is retained, never dropped

    by_id = {r["id"]: r for r in records}
    # Every normal coupon keeps exactly its clean-lot grade.
    for row_id, grade in baseline.items():
        assert by_id[row_id]["texture_grade"] == grade, row_id

    rush = by_id[RUSH_ID]
    # The rush no longer occupies an official grade slot.
    assert rush["texture_grade"] is None
    assert rush["admitted_grade"] is None
    assert rush["provisional_texture_grade"] == 3
    assert rush["quarantined"] is True
    assert rush["qc_intercept"] is True
    assert rush["review"] is True
    assert rush["disposition"] == quarantine.DISPOSITION_QC_RETEST_HOLD
    assert rush["retest_destination"] == quarantine.RETEST_DESTINATION
    assert "复测" in rush["retest_destination_name"]


def test_ceiling_rush_keeps_top_grade_count_at_sixty(clean_rows):
    result = algorithm.evaluate(clean_rows + [RUSH_ROW], Parameters())
    admitted = Counter(r["admitted_grade"] for r in result["records"])
    assert admitted == {1: 55, 2: 65, 3: 60, None: 1}
    top_ids = [r["id"] for r in result["records"] if r["admitted_grade"] == 3]
    assert len(top_ids) == 60
    assert RUSH_ID not in top_ids


def test_handoff_resolves_conflict_by_targeted_quarantine(clean_rows):
    result = algorithm.evaluate(clean_rows + [RUSH_ROW], Parameters())
    handoff = decision.handoff(result)

    assert handoff["eligible"] is True  # gate measured on the normal population
    assert handoff["action"] == decision.RULE["quarantine_action"]
    assert handoff["resolution_policy"] == "quarantine_single_coupon_continue_lot"
    assert handoff["qc_hold_ids"] == [RUSH_ID]
    assert RUSH_ID in handoff["review_ids"]

    admission = handoff["admission"]
    assert admission["mode"] == "partial_quarantine"
    assert admission["total_rows"] == 181
    assert admission["admitted_count"] == 180
    assert admission["held_count"] == 1
    assert admission["admitted_grade_counts"] == {"1": 55, "2": 65, "3": 60}
    assert admission["held_coupons"][0]["id"] == RUSH_ID
    assert admission["held_coupons"][0]["retest_destination"] == "qc-retest-bench"

    resolution = handoff["resolution"]
    assert resolution["chosen_side"] == "targeted_qc_interception_with_lot_continuation"
    assert resolution["whole_lot_stop_required"] is False
    assert "整批陪停" in resolution["statement_zh"] or "不整批" in resolution["statement_zh"]

    # The wording block must name the review coupons and the admission change.
    assert len(handoff["review_coupons"]) == len(handoff["review_ids"])
    assert any(RUSH_ID in change for change in admission["changes"])


@pytest.mark.parametrize("rush_values", [
    (2.0, 1.6, 5.0, 100.0),       # all channels at contract ceiling
    (1.9, 1.5, 4.5, 99.0),        # near ceiling on every channel
    (2.0, 0.7, 1.4, 90.0),        # single-channel dry-grip ceiling
    (1.0, 0.7, 5.0, 90.0),        # single-channel relief ceiling
    (1.8, 1.4, 4.0, 98.0),        # multi-channel high envelope
    (0.95, 0.67, 1.39, 100.0),    # recovery at ceiling only
])
@pytest.mark.parametrize("rush_id", [
    "mat-rush-ceiling-001", "mat-aaa-rush-001", "mat-zzz-rush-001",
    "mat-lot-fu-040x", "RUSH-01",
])
def test_rush_detection_is_stable_across_values_and_ids(clean_rows, clean_result, rush_values, rush_id):
    rush = {"id": rush_id,
            "dry_grip": rush_values[0], "wet_grip": rush_values[1],
            "relief_mm": rush_values[2], "recovery_pct": rush_values[3]}
    screens = quarantine.envelope_screen(clean_rows + [rush])
    assert rush_id in screens
    result = algorithm.evaluate(clean_rows + [rush], Parameters())
    assert result["quarantine"]["screened_ids"] == [rush_id]
    normal = {r["id"]: r for r in result["records"] if not r["quarantined"]}
    baseline = {r["id"]: r["texture_grade"] for r in clean_result["records"]}
    for row_id, grade in baseline.items():
        assert normal[row_id]["texture_grade"] == grade


def test_normal_edge_coupons_are_not_quarantined(clean_rows):
    # The nine fuzzy transition coupons from the demo seed are normal edge
    # pieces: they must keep their grades and must not enter the hold screen.
    result = algorithm.evaluate(clean_rows, Parameters())
    review_edge_ids = [r["id"] for r in result["records"] if r["review"]]
    assert result["quarantine"]["screened_count"] == 0
    envelope = quarantine.envelope_screen(clean_rows)
    assert envelope == {}
    for row in result["records"]:
        assert row["quarantined"] is False
        assert row["retest_destination"] is None
        assert row["admitted_grade"] == row["texture_grade"]
    assert set(review_edge_ids) == {
        "mat-lot-fu-005", "mat-lot-fu-033", "mat-lot-fu-059", "mat-lot-fu-060",
        "mat-lot-fu-086", "mat-lot-fu-113", "mat-lot-fu-114", "mat-lot-fu-167",
        "mat-lot-fu-168",
    }


def _synthetic_result(observed_distance, held=None):
    held = held or []
    records = [
        {"id": "a", "texture_grade": 1, "review": False, "quarantined": False,
         "grade_membership": 0.9, "retest_destination": None, "retest_destination_name": None,
         "quarantine_reason": ""},
        {"id": "b", "texture_grade": 3, "review": False, "quarantined": False,
         "grade_membership": 0.9, "retest_destination": None, "retest_destination_name": None,
         "quarantine_reason": ""},
    ] + held
    return {
        "metrics": {"holdout_mean_distance": observed_distance},
        "records": records,
        "quarantine": {"screened_count": len(held), "screened_ids": [h["id"] for h in held],
                       "screens": {}, "destination": "qc-retest-bench",
                       "destination_name": "质检复测台"},
    }


def test_whole_lot_fallback_still_works_when_gate_fails_without_rush():
    result = _synthetic_result(0.99)
    handoff = decision.handoff(result)
    assert handoff["eligible"] is False
    assert handoff["action"] == "repeat_mixed_texture_coupons"
    assert handoff["resolution_policy"] == "repeat_mixed_texture_coupons"
    assert handoff["resolution"]["whole_lot_stop_required"] is True
    assert handoff["qc_hold_ids"] == []


def test_gate_failure_with_held_rush_still_selects_whole_lot_side():
    rush_record = {
        "id": RUSH_ID, "texture_grade": None, "review": True, "quarantined": True,
        "grade_membership": 0.45, "retest_destination": "qc-retest-bench",
        "retest_destination_name": "质检复测台", "quarantine_reason": "contract_ceiling_limit",
        "disposition": "qc_retest_hold", "retest_route": "qc-retest-route", "next_action": "send_to_qc_retest",
        "provisional_texture_grade": 3,
    }
    result = _synthetic_result(0.71, held=[rush_record])
    handoff = decision.handoff(result)
    # A failing admissible-population gate overrides the quarantine continuation:
    # QC quality gate wins and the whole lot goes back (rush record is retained).
    assert handoff["eligible"] is False
    assert handoff["action"] == "repeat_mixed_texture_coupons"
    assert handoff["qc_hold_ids"] == [RUSH_ID]
    assert RUSH_ID in handoff["review_ids"]
    assert handoff["admission"]["held_count"] == 1
