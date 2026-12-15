"""检查 V2 同一份测量在机位、计分、分级和练习之间是否一致。"""

from dataclasses import replace

import pytest

from app.pipeline.camera_angle import CameraAngleResult
from app.pipeline.confidence import issue_tier
from app.pipeline.constants import FEATURES
from app.pipeline.feature_confidence_map import compute_feature_confidences
from app.pipeline.phases import has_sustained_top_hold
from app.pipeline.multi_swing import segment_phases_with_multi_swing
from app.pipeline.real_pipeline_v2 import _enrich_v2, _enrich_v2_fallback, diagnose_v2
from app.pipeline.recommend import recommend
from app.pipeline.rotation_track import compute_rotation_track
from app.pipeline.score_trust import calibrate_trusted_overall
from app.pipeline.scoring import phase_evidence_coverage, score_overall
from tests.test_real_pipeline_v2_enrich_precise import (
    _make_ctx_with_features,
    _make_pose,
    _make_result,
    _phases_right_handed,
)
from tests.test_swing_event_order import _capture


@pytest.mark.parametrize("fps", [30, 60])
@pytest.mark.parametrize("pause", [0.0, 0.9])
def test_tempo_only_excludes_sustained_hold(fps, pause):
    pose, _ = _capture(fps, (pause,))
    phases, _, _ = segment_phases_with_multi_swing(pose)
    assert has_sustained_top_hold(pose, phases) == bool(pause)
    pose.visibility[:] = 0
    assert not has_sustained_top_hold(pose, phases)


def test_visible_wrist_only_supports_shared_timing():
    pose = _make_pose()
    phases = _phases_right_handed()
    pose.visibility[:, phases.lead_wrist_idx] = 0
    pose.visibility[phases.impact_frame + 1:] = 0
    pose.visibility[phases.top_frame + 1:, 0] = 0
    conf = compute_feature_confidences(pose, phases)
    assert conf["tempo_ratio"] == pytest.approx(0.9)
    assert conf["head_lateral_shift"] == pytest.approx(0.9)
    assert conf["wrist_release_angle"] == conf["wrist_release_timing"] == 0
    pose.valid_mask[:] = False
    assert compute_feature_confidences(pose, phases)["tempo_ratio"] == 0


@pytest.mark.parametrize("enrich", [_enrich_v2, _enrich_v2_fallback])
def test_enrichment_reuses_selected_angle_and_measurement_confidences(monkeypatch, enrich):
    from app.pipeline import real_pipeline_v2

    monkeypatch.setattr(real_pipeline_v2, "_maybe_detect_angle", lambda *a, **kw: pytest.fail("重复判断机位"))
    ctx = _make_ctx_with_features(_make_pose(), _phases_right_handed(), {"head_lateral_shift": 0.25})
    ctx = replace(
        ctx,
        declared_camera_angle="down_the_line",
        angle_result=CameraAngleResult("face_on", 0.0, 0.9, "down_the_line", True),
        feature_confidences={"head_lateral_shift": 0.98},
    )
    result = _make_result(["sway_slide"])
    enrich(result, ctx)
    assert [w["code"] for w in result.engine_warnings] == ["camera_angle_mismatch"]
    if enrich is _enrich_v2:
        assert result.issues[0].confidence_tier == "confirmed"
        assert result.feature_confidences == ctx.feature_confidences
        assert result.analysis_confidence == pytest.approx(0.9 * 0.98)


def test_unmeasurable_rotation_cannot_discredit_dtl_timing():
    pose, _ = _capture(30, (0.9,))
    phases, _, _ = segment_phases_with_multi_swing(pose)
    track = compute_rotation_track(pose.keypoints, phases, camera_angle="down_the_line")
    assert not track.as_feature_dict()
    assert not track.quality_warnings
    assert track.estimator_a is None


def test_hidden_diagnosis_loses_exclusion_and_limit_to_supported_issue():
    features = {"spine_angle_impact_delta": 13.0, "head_lateral_shift": 0.20}
    conf = {"spine_angle_impact_delta": 0.42, "head_lateral_shift": 0.99}
    issues = diagnose_v2(features, feature_confidences=conf, camera_angle="face_on", max_issues=1)
    assert [i.type for i in issues] == ["sway_slide"]
    # 非互斥的隐藏项仍可留在本人报告。
    other = {"wrist_release_timing": 0.05, "head_lateral_shift": 0.14}
    conf = {"wrist_release_timing": 0.42, "head_lateral_shift": 0.99}
    both = diagnose_v2(other, feature_confidences=conf, camera_angle="face_on", max_issues=2)
    assert [i.type for i in both] == ["sway_slide", "casting"]
    result = _make_result([i.type for i in both])
    ctx = _make_ctx_with_features(_make_pose(), _phases_right_handed(), other)
    _enrich_v2(result, replace(ctx, feature_confidences=conf))
    assert [issue_tier(i.confidence) for i in result.issues] == ["leaning", "hidden"]


@pytest.mark.parametrize("partial", [15, 95])
def test_partial_phase_has_less_influence_in_both_directions(partial):
    scores = {"impact": 60, "downswing": partial}
    args = dict(camera_angle="down_the_line", club_category="driver")
    feats = dict.fromkeys([f["name"] for f in FEATURES], 1.0)
    full = phase_evidence_coverage(feats, "down_the_line")
    assert full["setup"] == full["downswing"] == 1.0
    assert full["backswing"] == 0.0
    normal = score_overall(scores, **args)
    assert score_overall(scores, coverage=full, **args) == normal
    del feats["wrist_release_timing"], feats["wrist_release_angle"]
    limited = phase_evidence_coverage(feats, "down_the_line")
    assert 0 < limited["downswing"] < 1
    adjusted = score_overall(scores, coverage=limited, **args)
    assert 0 < abs(adjusted - 60) < abs(normal - 60)


def test_trust_cap_is_continuous_for_sufficient_core_evidence():
    args = dict(
        feature_confidences={f["name"]: 0.9 for f in FEATURES},
        quality_warnings=[],
        camera_angle="face_on",
    )
    def score(conf, **phases):
        return calibrate_trusted_overall(74, phases, analysis_confidence=conf, **args)

    both = dict(downswing=70, impact=72)
    assert score(0, **both)[0] <= 52
    assert score(0.49, impact=72)[0] <= 52
    assert score(0.25, **both)[0] < score(0.50, **both)[0] <= 74
    assert abs(score(0.519, **both)[0] - score(0.52, **both)[0]) <= 1
    assert "score_low_trust" in score(0.519, **both)[1]


def test_sequence_only_recommends_tempo_without_path_assumption():
    issues = diagnose_v2({"downswing_sequence": -4.0}, camera_angle="face_on", club_category="iron")
    recs = recommend(issues, sequence_only=True)
    assert [r.drill_id for r in recs] == ["drill_half_swing"]
    assert "肩" in recs[0].description and "髋" in recs[0].description
    assert "内侧" not in recs[0].description + "".join(recs[0].steps)
    assert "drill_inside_path" in [r.drill_id for r in recommend(issues)]
