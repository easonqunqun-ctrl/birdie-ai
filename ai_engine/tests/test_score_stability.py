"""V2 计分对机位、可信度边界和三维肩转的方向性回归。"""

from dataclasses import replace

import pytest

from app.pipeline.camera_angle import CameraAngleResult
from app.pipeline.constants import FEATURES
from app.pipeline.feature_measurability import (
    WARN_ANGLE_LIMITED_SCORING,
    WARN_ROTATION_SANITY,
    sanitize_features,
    scoring_quality_warnings,
)
from app.pipeline.real_pipeline_v2 import _enrich_v2, _enrich_v2_fallback
from app.pipeline.score_trust import WARN_SCORE_LOW_TRUST, calibrate_trusted_overall, compute_trust_metrics
from app.pipeline.scoring import collect_skipped_features_for_scoring, phase_evidence_coverage, score_overall, score_phase
from tests.test_real_pipeline_v2_enrich_precise import (
    _make_ctx_with_features,
    _make_pose,
    _make_result,
    _phases_right_handed,
)

DTL = "down_the_line"
PHASES = {"setup": 93, "top": 90, "downswing": 91, "follow_through": 55}
DTL_CONF = {
    "spine_angle_setup": 0.25, "knee_flexion_setup": 0.987, "top_wrist_position": 0.926,
    "downswing_sequence": 0.0, "wrist_release_angle": 0.923, "wrist_release_timing": 0.926,
    "spine_angle_impact_delta": 0.237, "head_lateral_shift": 0.999,
    "tempo_ratio": 0.924, "finish_height": 0.678, "finish_balance": 0.883,
}


def _dtl(arm, enrich=_enrich_v2, warnings=()):
    raw = dict.fromkeys(DTL_CONF, 1.0)
    raw.update(left_arm_straightness=arm, top_wrist_position=0.17, tempo_ratio=3.0)
    feats, sanity = sanitize_features(raw, camera_angle=DTL)
    skipped = collect_skipped_features_for_scoring(feats, camera_angle=DTL)
    codes = [*warnings, *sanity, *scoring_quality_warnings(DTL, skipped)]
    ctx = replace(
        _make_ctx_with_features(_make_pose(vis=0.792), _phases_right_handed(), feats),
        declared_camera_angle=DTL,
        angle_result=CameraAngleResult(DTL, 4.25, 0.88, DTL, False),
        quality_warnings=codes,
        feature_confidences={**DTL_CONF, "left_arm_straightness": 0.96},
    )
    result = _make_result([])
    enrich(result, ctx)
    score, _ = calibrate_trusted_overall(
        85, PHASES, feature_confidences=ctx.feature_confidences if enrich is _enrich_v2_fallback
        else result.feature_confidences, analysis_confidence=result.analysis_confidence,
        quality_warnings=codes, camera_angle=DTL,
    )
    return score, result.analysis_confidence, codes


@pytest.mark.parametrize("enrich", [_enrich_v2, _enrich_v2_fallback])
def test_dtl_unscored_arm_cannot_change_confidence_or_overall(enrich):
    below = _dtl(129.999, enrich)
    above = _dtl(130, enrich)
    assert WARN_ANGLE_LIMITED_SCORING not in below[2]
    assert WARN_ANGLE_LIMITED_SCORING in above[2]
    assert below[:2] == above[:2] == _dtl(130, enrich, [WARN_ROTATION_SANITY])[:2]
    assert _dtl(130, enrich, ["low_light"])[1] < above[1]


def test_coverage_counts_only_supported_features_and_keeps_observed_zero():
    measured = compute_trust_metrics(DTL_CONF, camera_angle=DTL)
    assert measured.scored_feature_count == 7
    assert measured.measurable_ratio == pytest.approx(7 / 9)
    assert measured == compute_trust_metrics({**DTL_CONF, "left_arm_straightness": 0.96}, camera_angle=DTL)
    for confidences in ({}, {"shoulder_rotation_top": 1.0}):
        metrics = compute_trust_metrics(confidences, camera_angle=DTL)
        assert metrics.measurable_ratio == metrics.core_confidence == metrics.scored_feature_count == 0


def _calibrate(ac, core=0.88, phases=PHASES, warnings=()):
    return calibrate_trusted_overall(
        85, phases, feature_confidences={f["name"]: core for f in FEATURES},
        analysis_confidence=ac, quality_warnings=list(warnings), camera_angle=DTL,
    )


@pytest.mark.parametrize("phases", [PHASES, {"downswing": 95, "impact": 95}])
def test_confidence_edges_are_continuous_with_measured_core(phases):
    for ac in (0.52, 0.58):
        assert abs(_calibrate(ac, phases=phases)[0] - _calibrate(ac - 0.001, phases=phases)[0]) <= 1
    for core in (0.50, 0.58, 0.62):
        assert abs(_calibrate(0.7, core, phases)[0] - _calibrate(0.7, core - 0.001, phases)[0]) <= 1
    assert WARN_SCORE_LOW_TRUST in _calibrate(0.519, phases=phases)[1]
    assert _calibrate(0.53, phases=phases) == _calibrate(0.53, phases=phases, warnings=[WARN_ANGLE_LIMITED_SCORING])
    assert _calibrate(0.0, phases=phases)[0] <= 52


@pytest.mark.parametrize("phases", [{"impact": 96}, {"setup": 99, "top": 97}])
def test_isolated_or_missing_core_keeps_protection(phases):
    score, warnings = _calibrate(0.95, phases=phases)
    assert score <= 52
    assert WARN_SCORE_LOW_TRUST in warnings


def test_world_shoulder_turn_approaching_reference_does_not_lose_points():
    # 同一球员的两次设备读数仅验证分项方向，不能作为教练总分。
    def turn(degrees, *, club="iron", world=True):
        return score_phase(
            {"shoulder_rotation_top": degrees}, "backswing", club_category=club,
            camera_angle="face_on", world_rotation=world,
        )

    assert turn(61) < turn(80) <= turn(90) == 100
    assert turn(90) >= turn(95) > turn(105)
    assert turn(30) == 85
    assert abs(turn(95.001) - turn(95)) <= 1
    assert turn(61, world=False) == 99
    assert turn(61, club="wedge") == turn(61, club="wedge", world=False)
    assert turn(80, club="driver") > turn(61, club="driver")


@pytest.mark.parametrize("impact", [15, 100])
def test_single_impact_reading_enters_gradually_without_full_core_bonus(impact):
    def score(conf):
        readings = {**DTL_CONF, "spine_angle_impact_delta": conf}
        phases = dict(PHASES)
        if conf >= 0.42:
            phases["impact"] = impact
        supported = {name: 1.0 for name, c in readings.items() if c >= 0.42}
        coverage = phase_evidence_coverage(supported, DTL, feature_confidences=readings)
        raw = score_overall(phases, camera_angle=DTL, club_category="driver", coverage=coverage)
        return calibrate_trusted_overall(
            raw, phases, feature_confidences=readings, analysis_confidence=0.587,
            quality_warnings=[], camera_angle=DTL,
        )[0]

    assert abs(score(0.419) - score(0.420)) <= 1
    assert abs(score(0.499) - score(0.500)) <= 1
    assert abs(score(0.420) - score(0.419)) < abs(score(0.95) - score(0.419))


def test_weak_reading_has_partial_weight_within_a_phase():
    values = {"wrist_release_angle": 90.0, "wrist_release_timing": 0.0}
    def score(c):
        confs = {"wrist_release_angle": 0.95, "wrist_release_timing": c}
        return score_phase(values, "downswing", camera_angle=DTL, feature_confidences=confs)

    assert abs(score(0.419) - score(0.42)) <= 1
    assert score(0.42) > score(0.46) > score(0.50) == score(0.9)


def test_two_observations_are_not_a_complete_swing_and_very_low_trust_is_capped():
    conf = {"wrist_release_angle": 0.96, "spine_angle_impact_delta": 0.94}
    assert compute_trust_metrics(conf, camera_angle=DTL).measurable_ratio == pytest.approx(2 / 9)
    assert compute_trust_metrics(conf, camera_angle="face_on").measurable_ratio == pytest.approx(2 / 13)
    for features, ac in [(conf, 0.88), ({f["name"]: 0.90 for f in FEATURES}, 0.297)]:
        adjusted, warnings = calibrate_trusted_overall(
            100, {"downswing": 100, "impact": 100}, feature_confidences=features,
            analysis_confidence=ac, quality_warnings=[], camera_angle=DTL,
        )
        assert adjusted <= 52
        assert WARN_SCORE_LOW_TRUST in warnings
