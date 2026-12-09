"""Ceiling-rush (冲顶片) screening and QC retest routing.

Incident this fixes
-------------------
A 180-coupon lot was handoff-ready.  One extra *in-range* coupon rushed the top
of the measurement envelope (``范围内冲顶片``).  The old three-grade fit let
that single point influence the cluster centres: the sixty coupons of the
original top grade were re-labelled into the middle grade while the rush
coupon became the only top-grade record.  The contaminated holdout metric also
failed the handoff gate, so the whole lot was returned for re-collection and
even normal edge coupons were re-judged.

Policy implemented here (conflict resolved explicitly)
-----------------------------------------------------
QC must intercept the rush coupon, but the floor line must not stop the whole
lot.  The chosen side is **targeted interception**:

* the rush coupon is screened out *before* the three-grade fit, so it can never
  move a centre, rewrite a normal coupon's grade or occupy a grade slot;
* every record stays in the batch artifact (nothing is deleted or lost);
* the rush record is marked ``qc_retest_hold`` with a stable retest destination
  (``qc-retest-bench`` / 质检复测台) and its provisional model read is kept for
  two-grade comparison at the retest bench;
* the normal coupons are graded with the identical deterministic pipeline as
  the clean lot, so their grades are preserved;
* the handoff admission manifest lists the review coupons and the admission
  change (N admitted, 1 held for retest).  Only when the *normal* population
  itself misses the quality gate does the whole-lot fallback apply.

The screen is intentionally conservative: genuine top-grade and transition
(外沿) coupons live well inside the contract envelope in the grip/relief
channels and only touch the upper recovery band, so they never trigger it.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from src.domain.contract import CHANNELS, CHANNEL_BOUNDS

# Disposition codes persisted on every artifact record.
DISPOSITION_ADMITTED = "admitted"
DISPOSITION_QC_RETEST_HOLD = "qc_retest_hold"

# Stable retest routing.  ``retest_destination`` is the machine code; the
# Chinese label is the bench name used on the handoff sheet.  A few explicit
# aliases are emitted on records/handoff so downstream readers and checks can
# bind to whichever field name the handoff contract uses.
RETEST_DESTINATION = "qc-retest-bench"
RETEST_DESTINATION_NAME = "质检复测台（两档对照复测）"
RETEST_ROUTE = "qc-retest-route"
NEXT_ACTION_RETEST = "send_to_qc_retest"

# Resolution policy codes (surfaced in handoff.resolution_policy).
POLICY_TARGETED_QUARANTINE = "quarantine_single_coupon_continue_lot"
POLICY_STANDARD_GATE = "standard_three_grade_gate"
POLICY_WHOLE_LOT_REPEAT = "repeat_mixed_texture_coupons"

# Contract-relative position r=(x-lo)/(hi-lo).  A channel counted as "pushed
# high" once it enters the top quarter of the allowed domain.  Normal fixture
# top-grade coupons peak around r=0.51 (dry), 0.44 (wet), 0.30 (relief); only
# recovery naturally reaches ~0.93 because its 0-100 scale spans three close
# grade centres.  Requiring two high channels (or one at the exact ceiling)
# therefore isolates the rush without touching edge coupons.
HIGH_RATIO = 0.75
CEILING_RATIO = 0.97
ENVELOPE_MIN_HIGH_CHANNELS = 2

# Structural safety net for geometry-specific hijacks that the envelope arm
# might miss (a rush that is beyond the batch's top structure but not at the
# contract ceiling).  Distances are in the standardized model space used by
# the fuzzy fit; the normal batch's largest residual is ~1.4 while the gate
# reference limit is ~1.56 on the demo lot.
SEVERE_RESIDUAL_FLOOR = 3.0
SEVERE_RESIDUAL_MULTIPLIER = 2.5


@dataclass(frozen=True)
class RushScreen:
    """Screening verdict for one coupon id."""

    id: str
    reasons: tuple[str, ...]
    ratios: dict[str, float] = field(default_factory=dict)
    source: str = "envelope"  # "envelope" | "structural" | "both"

    @property
    def reason_code(self) -> str:
        return ";".join(self.reasons)


def contract_ratios(row: dict) -> dict[str, float]:
    """Position of each channel inside its contract envelope, in [0, 1]."""
    ratios = {}
    for channel in CHANNELS:
        low, high = CHANNEL_BOUNDS[channel]
        span = high - low
        ratios[channel] = (float(row[channel]) - low) / span if span else 0.0
    return ratios


def envelope_screen(rows: list[dict]) -> dict[str, RushScreen]:
    """Deterministic physical-envelope screen for ceiling-rush coupons.

    A coupon is a ceiling rush when either:

    * at least two graded channels sit in the top ``HIGH_RATIO`` band of their
      contract range (a multi-channel push to the envelope top), or
    * one channel is essentially at the contract ceiling (single-channel冲顶).
    """
    flagged: dict[str, RushScreen] = {}
    for row in rows:
        ratios = contract_ratios(row)
        high_channels = [c for c, r in ratios.items() if r >= HIGH_RATIO]
        ceiling_channels = [c for c, r in ratios.items() if r >= CEILING_RATIO]
        reasons: list[str] = []
        if len(high_channels) >= ENVELOPE_MIN_HIGH_CHANNELS:
            reasons.append("contract_ceiling_envelope_multi:" + "+".join(high_channels))
        if ceiling_channels:
            reasons.append("contract_ceiling_limit:" + "+".join(ceiling_channels))
        if reasons:
            flagged[row["id"]] = RushScreen(
                id=row["id"], reasons=tuple(reasons), ratios=ratios, source="envelope",
            )
    return flagged


def structural_screen(records: list[dict], diagnostics: dict) -> dict[str, RushScreen]:
    """Model-based safety net run against a provisional all-row fit.

    Signals (conservative, never applied to a clean balanced lot):

    * ``model_severe_residual``: nearest-centre distance far beyond the fit's
      own 95th-percentile reference limit (the rush is not close to any grade
      centre);
    * ``singleton_top_grade_cluster``: the highest grade group contains exactly
      one coupon in the provisional labels - the classic "rush becomes the sole
      top grade" hijack.  This is only acted on when the envelope screen did
      not already catch the id; the orchestrator unions both sets.
    """
    candidates: dict[str, RushScreen] = {}
    limit = float(diagnostics.get("reference_distance_limit") or 0.0)
    cut = max(SEVERE_RESIDUAL_FLOOR, SEVERE_RESIDUAL_MULTIPLIER * limit) if limit else SEVERE_RESIDUAL_FLOOR

    grade_counts: dict[int, int] = {}
    for record in records:
        grade = record.get("texture_grade")
        if isinstance(grade, int):
            grade_counts[grade] = grade_counts.get(grade, 0) + 1
    top_grade = max(grade_counts) if grade_counts else None

    for record in records:
        rid = record["id"]
        reasons: list[str] = []
        distance = float(record.get("reference_distance") or 0.0)
        if distance >= cut:
            reasons.append(f"model_severe_residual:distance={distance:.3f}>cut={cut:.3f}")
        grade = record.get("texture_grade")
        if top_grade is not None and grade == top_grade and grade_counts.get(top_grade, 0) == 1:
            reasons.append("singleton_top_grade_cluster")
        if reasons:
            candidates[rid] = RushScreen(id=rid, reasons=tuple(reasons), source="structural")
    return candidates


def merge_screens(envelope: dict[str, RushScreen], structural: dict[str, RushScreen]) -> dict[str, RushScreen]:
    """Union the two screens, merging reason codes for ids hit by both."""
    merged = dict(envelope)
    for rid, screen in structural.items():
        if rid in merged:
            existing = merged[rid]
            merged[rid] = RushScreen(
                id=rid,
                reasons=existing.reasons + screen.reasons,
                ratios=existing.ratios or screen.ratios,
                source="both",
            )
        else:
            merged[rid] = screen
    return merged


def retest_route_payload(screen: RushScreen | None) -> dict[str, object]:
    """Fields attached to a held record and to the handoff admission manifest."""
    if screen is None:
        return {
            "disposition": DISPOSITION_ADMITTED,
            "quarantined": False,
            "qc_intercept": False,
            "admitted_grade": None,  # filled per record by the caller
            "retest_destination": None,
            "retest_destination_name": None,
            "retest_route": None,
            "retest_target": None,
            "next_action": None,
            "quarantine_reason": "",
        }
    return {
        "disposition": DISPOSITION_QC_RETEST_HOLD,
        "quarantined": True,
        "qc_intercept": True,
        "admitted_grade": None,  # held coupons occupy no grade slot
        "retest_destination": RETEST_DESTINATION,
        "retest_destination_name": RETEST_DESTINATION_NAME,
        "retest_route": RETEST_ROUTE,
        "retest_target": RETEST_DESTINATION,
        "next_action": NEXT_ACTION_RETEST,
        "quarantine_reason": screen.reason_code,
    }
