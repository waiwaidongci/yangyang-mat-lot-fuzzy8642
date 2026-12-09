"""Grade mat textures using fuzzy memberships and out-of-fit validation.

The grading core (standardization, fuzzy C-means refinement, memberships and
holdout metric) is unchanged.  :func:`evaluate` adds a ceiling-rush isolation
stage: coupons that would otherwise drag a grade centre or occupy a top grade
slot are screened before fitting, kept in the returned records with a QC
retest destination, and excluded from the three-grade population.
"""
import numpy as np
from scipy.spatial.distance import cdist
from sklearn.cluster import KMeans
from sklearn.preprocessing import StandardScaler

from src.domain.contract import CHANNELS
from src.domain.numeric import matrix, number
from src.domain import quarantine


GRADES = 3

# Uniform artifact record schema.  Every record (admitted or held) carries the
# same keys so the persisted artifact and release CSV have one stable header.
RECORD_KEYS = (
    "id", "texture_grade", "alternate_grade",
    "grade_membership", "alternate_membership", "reference_distance", "review",
    "disposition", "quarantined", "qc_intercept", "admitted_grade",
    "provisional_texture_grade",
    "retest_destination", "retest_destination_name", "retest_route", "retest_target",
    "next_action", "quarantine_reason",
)


def distances_and_memberships(points, centers, exponent):
    distances = cdist(points, centers, metric="sqeuclidean")
    # Flooring the distance avoids division by zero for samples at a center.
    closeness = np.maximum(distances, 1e-14) ** (-1 / (exponent - 1))
    return distances, closeness / closeness.sum(axis=1, keepdims=True)


def fit(points, exponent):
    if len(np.unique(points, axis=0)) < GRADES:
        raise ValueError("Fuzzy grading requires at least three distinct reference coupons.")
    centers = KMeans(n_clusters=GRADES, n_init=5, random_state=31).fit(points).cluster_centers_
    for iteration in range(1, 151):
        _, memberships = distances_and_memberships(points, centers, exponent)
        weights = memberships ** exponent
        updated = weights.T @ points / weights.sum(axis=0)[:, None]
        if np.max(np.abs(updated - centers)) < 1e-6:
            return updated[np.argsort(updated[:, 0])], iteration
        centers = updated
    raise ValueError("Fuzzy texture grades did not stabilize. Inspect reference coverage.")


def _fit_core(rows, params):
    """Run the legacy grading pipeline on exactly ``rows``.

    Returns the public result mapping and a small model context used to score
    quarantined coupons against the final (rush-free) centres.
    """
    measures = matrix(rows, CHANNELS)
    order = sorted(range(len(rows)), key=lambda i: rows[i]["id"])
    holdout, training = order[::5], [i for position, i in enumerate(order) if position % 5]
    scaler = StandardScaler().fit(measures[training])
    normalized = scaler.transform(measures)
    centers, iterations = fit(normalized[training], params.fuzziness)
    distances, memberships = distances_and_memberships(normalized, centers, params.fuzziness)
    ranked = np.argsort(-memberships, axis=1)
    best_distance = np.sqrt(distances.min(axis=1))
    ambiguity_at = 0.76
    reference_at = 1.6 * np.quantile(best_distance[training], 0.95)
    raw_centers = scaler.inverse_transform(centers)
    result = {
        "metrics": {
            "holdout_mean_distance": number(best_distance[holdout].mean()),
            "holdout_ambiguous_share": number(np.mean(memberships[holdout].max(axis=1) < ambiguity_at)),
            "eval_rows": len(holdout),
        },
        "diagnostics": {
            "grades": [dict(zip(CHANNELS, map(number, center))) for center in raw_centers],
            "fuzziness": params.fuzziness,
            "iterations": iterations,
            "membership_floor": ambiguity_at,
            "reference_distance_limit": number(reference_at),
            "reference_rows": len(training),
        },
        "records": [
            {"id": row["id"], "texture_grade": int(first + 1), "alternate_grade": int(second + 1),
             "grade_membership": number(membership[first]), "alternate_membership": number(membership[second]),
             "reference_distance": number(distance),
             "review": bool(membership[first] < ambiguity_at or distance > reference_at)}
            for row, (first, second, *_), membership, distance in zip(rows, ranked, memberships, best_distance)
        ],
    }
    context = {"scaler": scaler, "centers": centers, "fuzziness": params.fuzziness}
    return result, context


def _routing_fields(screen):
    fields = quarantine.retest_route_payload(screen)
    return fields


def _admitted_record(core_record):
    """Enrich a normally graded record with the uniform handoff routing keys."""
    grade = core_record["texture_grade"]
    routing = _routing_fields(None)
    routing["admitted_grade"] = grade
    record = {key: None for key in RECORD_KEYS}
    record.update(core_record)
    record.update(routing)
    record["provisional_texture_grade"] = grade
    return record


def _held_record(row, screen, context):
    """Build the retained quarantine record, scored against the clean model."""
    measures = matrix([row], CHANNELS)
    normalized = context["scaler"].transform(measures)
    distances, memberships = distances_and_memberships(
        normalized, context["centers"], context["fuzziness"],
    )
    ranking = np.argsort(-memberships[0])
    first = int(ranking[0])
    second = int(ranking[1])
    best_distance = float(np.sqrt(distances[0].min()))
    routing = _routing_fields(screen)
    record = {key: None for key in RECORD_KEYS}
    record.update({
        "id": row["id"],
        # No official grade slot is assigned while the coupon awaits retest.
        "texture_grade": None,
        # The provisional two-grade read is kept for the retest bench's
        # adjacent-grade comparison (same semantics as routine records).
        "alternate_grade": int(second + 1),
        "grade_membership": number(memberships[0, first]),
        "alternate_membership": number(memberships[0, second]),
        "reference_distance": number(best_distance),
        "review": True,
        "provisional_texture_grade": int(first + 1),
    })
    record.update(routing)
    return record


def _screening_report(screens, original_rows):
    ordered_ids = [row["id"] for row in original_rows if row["id"] in screens]
    return {
        "policy": quarantine.POLICY_TARGETED_QUARANTINE if screens else quarantine.POLICY_STANDARD_GATE,
        "screened_count": len(screens),
        "screened_ids": ordered_ids,
        "destination": quarantine.RETEST_DESTINATION,
        "destination_name": quarantine.RETEST_DESTINATION_NAME,
        "route": quarantine.RETEST_ROUTE,
        "rules": {
            "high_ratio": quarantine.HIGH_RATIO,
            "ceiling_ratio": quarantine.CEILING_RATIO,
            "envelope_min_high_channels": quarantine.ENVELOPE_MIN_HIGH_CHANNELS,
            "severe_residual_floor": quarantine.SEVERE_RESIDUAL_FLOOR,
            "severe_residual_multiplier": quarantine.SEVERE_RESIDUAL_MULTIPLIER,
        },
        "screens": {
            rid: {
                "reasons": list(screen.reasons),
                "source": screen.source,
                "contract_ratios": {channel: round(value, 6) for channel, value in screen.ratios.items()},
            }
            for rid, screen in sorted(screens.items())
        },
    }


def evaluate(rows, params):
    """Grade a batch, isolating any ceiling-rush coupons from grade fitting.

    Normal coupons always receive the same deterministic grades the legacy
    pipeline would produce on the rush-free subset; the rush coupons remain in
    ``records`` as QC-held retest items and never occupy a ``texture_grade``
    slot.
    """
    if not rows:
        raise ValueError("Calculation requires at least one observation.")

    # Provisional all-row fit supplies the structural safety-net signals and,
    # when no coupon is screened, the exact legacy result.
    provisional, _provisional_ctx = _fit_core(rows, params)
    envelope = quarantine.envelope_screen(rows)
    structural = quarantine.structural_screen(provisional["records"], provisional["diagnostics"])
    screens = quarantine.merge_screens(envelope, structural)

    if not screens:
        records = [_admitted_record(record) for record in provisional["records"]]
        result = dict(provisional)
        result["records"] = records
        result["quarantine"] = _screening_report({}, rows)
        result["diagnostics"] = {**provisional["diagnostics"], "ceiling_rush_screen": result["quarantine"]}
        return result

    screened_ids = set(screens)
    normal_rows = [row for row in rows if row["id"] not in screened_ids]
    graded, context = _fit_core(normal_rows, params)
    graded_by_id = {record["id"]: record for record in graded["records"]}

    records: list[dict] = []
    missing = []
    for row in rows:
        screen = screens.get(row["id"])
        if screen is None:
            core_record = graded_by_id.get(row["id"])
            if core_record is None:
                missing.append(row["id"])
                continue
            records.append(_admitted_record(core_record))
        else:
            records.append(_held_record(row, screen, context))
    if missing:
        raise ValueError(f"Calculation lost graded records for: {', '.join(missing[:5])}")

    screening = _screening_report(screens, rows)
    return {
        # The handoff gate metric is measured on the admissible population,
        # so one isolated rush cannot inflate the lot-level quality gate.
        "metrics": graded["metrics"],
        "diagnostics": {**graded["diagnostics"], "ceiling_rush_screen": screening},
        "records": records,
        "quarantine": screening,
    }
