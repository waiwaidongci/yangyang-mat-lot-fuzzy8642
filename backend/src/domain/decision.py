"""Handoff criterion and the single-coupon quarantine resolution policy.

The legacy rule only knew two outcomes: publish the grade guide, or reject the
whole run and repeat mixed texture coupons.  That binary choice is what turned
one ceiling-rush coupon into a whole-lot return.  The repaired handoff keeps
the numeric quality gate for the *admissible* population and adds an explicit
third, policy-backed outcome:

* normal lot meets the gate and no rush is screened  -> release as before;
* normal lot meets the gate but rush coupons are held -> release the normal
  grades with a QC retest hold for the rush coupons (the conflict between QC
  interception and the floor's no-whole-stop demand is resolved by targeting
  only the offending coupon);
* the admissible population itself misses the gate     -> whole-lot fallback.

Every handoff carries ``review_ids`` (复核片), ``qc_hold_ids`` and an
``admission`` / ``admission_changes`` manifest spelling out exactly which
coupons are admitted and where the held coupons go.
"""


RULE = {
    "metric": 'holdout_mean_distance',
    "operator": '<=',
    "threshold": 0.52,
    "success_action": 'release_texture_grade_guide',
    "fallback_action": 'repeat_mixed_texture_coupons',
    "quarantine_action": 'release_texture_grade_guide_with_qc_retest_hold',
    "resolution_policy": 'quarantine_single_coupon_continue_lot',
}

POLICY_STANDARD = "standard_grade_gate"
POLICY_TARGETED = "quarantine_single_coupon_continue_lot"
POLICY_WHOLE_LOT = "repeat_mixed_texture_coupons"

# Human-readable resolution statement (the handoff sheet is Chinese-facing).
RESOLUTION_STATEMENT = (
    "单片范围内冲顶片只隔离该片并转质检复测台两档对照复测，"
    "不参与本批三档中心拟合、不占用最高档名额；同批正常片档位按剔除该片后的"
    "同一模型复算并维持不变，其余正常片准予交接，现场不需整批陪停。"
)
WHOLE_LOT_STATEMENT = (
    "剔除冲顶片后，正常观测的验收指标仍未达到门槛，按原规则整批退回并重复"
    "混纹片复测；冲顶片记录仍保留在本批并标明复测去向。"
)


def _grade_counts(records, field):
    counts = {}
    for row in records:
        grade = row.get(field)
        if grade is None:
            continue
        key = str(grade)
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items(), key=lambda item: int(item[0]) if item[0].lstrip("-").isdigit() else item[0]))


def _review_coupons(records):
    coupons = []
    for row in records:
        if not row["review"]:
            continue
        if row.get("quarantined"):
            category = "ceiling_rush_qc_hold"
        elif row.get("grade_membership") is not None and row["grade_membership"] < 0.76:
            category = "ambiguous_transition"
        else:
            category = "distance_review"
        coupons.append({
            "id": row["id"],
            "category": category,
            "texture_grade": row.get("texture_grade"),
            "provisional_texture_grade": row.get("provisional_texture_grade"),
            "grade_membership": row.get("grade_membership"),
            "alternate_grade": row.get("alternate_grade"),
            "alternate_membership": row.get("alternate_membership"),
            "reference_distance": row.get("reference_distance"),
            "retest_destination": row.get("retest_destination"),
            "retest_destination_name": row.get("retest_destination_name"),
            "quarantine_reason": row.get("quarantine_reason") or "",
        })
    return coupons


def _admission_manifest(records, screening):
    held = [row for row in records if row.get("quarantined")]
    admitted = [row for row in records if not row.get("quarantined")]
    admitted_counts = _grade_counts(records, "admitted_grade")
    official_counts = _grade_counts(records, "texture_grade")
    held_items = [
        {
            "id": row["id"],
            "disposition": row.get("disposition"),
            "reason": row.get("quarantine_reason") or screening.get("screens", {}).get(row["id"], {}).get("reasons", []),
            "provisional_texture_grade": row.get("provisional_texture_grade"),
            "retest_destination": row.get("retest_destination"),
            "retest_destination_name": row.get("retest_destination_name"),
            "retest_route": row.get("retest_route"),
            "next_action": row.get("next_action"),
        }
        for row in held
    ]
    return {
        "mode": "partial_quarantine" if held else "full_release",
        "total_rows": len(records),
        "admitted_count": len(admitted),
        "held_count": len(held),
        "admitted_grade_counts": admitted_counts,
        "official_texture_grade_counts": official_counts,
        "grade_slots": ["1", "2", "3"],
        "held_coupons": held_items,
        "review_coupon_count": sum(1 for row in records if row["review"]),
        "slot_policy": "held_coupons_are_ungraded_and_do_not_occupy_any_texture_grade_slot",
        "grade_protection": "normal_coupon_grades_are_computed_without_held_coupons_and_match_the_clean_lot",
        "changes": [
            f"冲顶片 {', '.join(row['id'] for row in held)} 已在拟合前隔离，不改写同批正常片档位、不占最高档",
            f"准入范围由整批 {len(records)} 片调整为正常片 {len(admitted)} 片按三档交接",
            f"复核/拦截片 {len(held)} 片保留本批记录并转 {screening.get('destination_name', '质检复测台')}（{screening.get('destination', 'qc-retest-bench')}）",
        ] if held else [
            "无冲顶隔离片，按原三档结果整批准入",
        ],
    }


def handoff(result):
    value = result["metrics"][RULE["metric"]]
    gate_eligible = value <= RULE["threshold"]
    records = result["records"]
    screening = result.get("quarantine") or {"screened_count": 0, "screened_ids": [], "screens": {}}
    held_ids = [row["id"] for row in records if row.get("quarantined")]
    review_coupons = _review_coupons(records)
    review_ids = [coupon["id"] for coupon in review_coupons]
    admission = _admission_manifest(records, screening)

    if held_ids and gate_eligible:
        eligible = True
        action = RULE["quarantine_action"]
        policy = POLICY_TARGETED
        resolution = {
            "conflict": "qc_intercept_the_rush_coupon_vs_floor_line_refuses_whole_lot_stop",
            "chosen_side": "targeted_qc_interception_with_lot_continuation",
            "decision": POLICY_TARGETED,
            "statement_zh": RESOLUTION_STATEMENT,
            "qc_gate": "rush_coupon_blocked_from_grade_release_and_routed_to_retest",
            "floor_impact": f"{admission['admitted_count']}_normal_coupons_continue_to_handoff",
            "whole_lot_stop_required": False,
        }
    elif not gate_eligible:
        eligible = False
        action = RULE["fallback_action"]
        policy = POLICY_WHOLE_LOT
        resolution = {
            "conflict": "quality_gate_not_met_on_admissible_population",
            "chosen_side": "quality_gate_first_whole_lot_fallback",
            "decision": POLICY_WHOLE_LOT,
            "statement_zh": WHOLE_LOT_STATEMENT,
            "qc_gate": "reviewer_must_reject_and_recollect/repeat",
            "floor_impact": "whole_lot_returned",
            "whole_lot_stop_required": True,
        }
    else:
        eligible = True
        action = RULE["success_action"]
        policy = POLICY_STANDARD
        resolution = {
            "conflict": None,
            "chosen_side": "standard_grade_gate",
            "decision": POLICY_STANDARD,
            "statement_zh": "本批无冲顶隔离片且验收指标达标，按三档分级结果正常交接。",
            "qc_gate": "standard_review",
            "floor_impact": f"{admission['admitted_count']}_coupons_continue_to_handoff",
            "whole_lot_stop_required": False,
        }

    return {
        **RULE,
        "observed": value,
        "eligible": eligible,
        "action": action,
        "resolution_policy": policy,
        "resolution": resolution,
        "review_ids": review_ids,
        "review_coupons": review_coupons,
        "qc_hold_ids": held_ids,
        "quarantined_ids": held_ids,
        "retest_items": admission["held_coupons"],
        "admission": admission,
        # Explicit alias matching the issue wording 准入变化.
        "admission_changes": admission,
        "message": resolution["statement_zh"],
    }
