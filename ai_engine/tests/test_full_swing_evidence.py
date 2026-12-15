"""端到端验证全挥杆实测范围。替换视频 I/O，保留阶段分割、计分、诊断、推荐和响应。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.errors import KeypointMissingError
from app.pipeline import camera_angle, feature_confidence_map, real_pipeline, rotation_track
from app.pipeline.confidence import should_recommend_retake
from app.pipeline.diagnose import DiagnosedIssue
from app.pipeline.preprocess import PreprocessResult
from app.pipeline.real_pipeline import DerivedAssetsResult, run_real_analysis
from app.pipeline.real_pipeline_v2 import diagnose_v2
from app.pipeline.score_trust import WARN_SCORE_LOW_TRUST
from app.pipeline.scoring import measured_phase_scores, score_overall, score_phase, weakest_phase
from app.schemas import AnalyzeRequest
from tests.test_diagnose import _ideal_features


@pytest.fixture
def analysis_input(monkeypatch, synthetic_pose_result, tmp_path):
    video = tmp_path / "original.mp4"
    video.touch()
    normalized = tmp_path / "normalized.mp4"
    normalized.touch()
    pre = PreprocessResult(
        normalized_video_path=normalized, fps=30.0, num_frames=90, width=1280, height=720,
        duration_sec=3.0, clarity_score=220, stability_score=0.95, frame_loss_ratio=0, quality_score=0.9,
    )
    monkeypatch.setattr(real_pipeline, "preprocess_for_pipeline", lambda *a, **kw: (pre, [], "test"))
    monkeypatch.setattr(real_pipeline, "estimate_poses", lambda _, **kw: synthetic_pose_result)
    monkeypatch.setattr(
        real_pipeline, "_produce_derived_assets", lambda **kw: DerivedAssetsResult(None, None, None, {})
    )
    monkeypatch.setattr(
        camera_angle, "infer_camera_angle_from_pose",
        lambda pose, declared_raw, **kwargs: SimpleNamespace(effective_angle=declared_raw),
    )
    request = AnalyzeRequest(analysis_id="a", video_url=str(video), camera_angle="face_on", club_type="iron_7")
    return request, normalized


def _set_readings(monkeypatch, readings):
    monkeypatch.setattr(real_pipeline, "extract_features", lambda *a, **kw: dict(readings))
    monkeypatch.setattr(rotation_track, "apply_rotation_track", lambda features, *a, **kw: features)


@pytest.mark.asyncio
@pytest.mark.parametrize("v2", [False, True])
async def test_side_view_unmeasured_backswing_does_not_trigger_drill(monkeypatch, analysis_input, v2):
    request, _ = analysis_input
    request.camera_angle = "down_the_line"
    _set_readings(monkeypatch, _ideal_features())
    result = await run_real_analysis(request, club_aware_scoring=v2, diagnose_fn=diagnose_v2 if v2 else None)
    back = result.phase_scores["backswing"]
    assert (back.score, back.is_measured, back.is_weakest) == (50, False, False)
    assert result.phase_timestamps.backswing["end"] > 0
    measured = {k: ps.score for k, ps in result.phase_scores.items() if ps.is_measured}
    assert result.overall_score == score_overall(
        measured, camera_angle=request.camera_angle if v2 else None, club_category="iron" if v2 else None
    )
    assert result.overall_score > 80
    assert [k for k, ps in result.phase_scores.items() if ps.is_weakest] == [weakest_phase(measured)]
    assert not result.recommendations
    assert not any("上杆轨迹" in line for line in result.phase_highlights)


def test_real_50_and_missing_50_have_different_meanings():
    scores = {"setup": 50, "backswing": 50, "impact": 80}
    readings = {"shoulder_rotation_top": 85.0, "spine_angle_impact_delta": 1.0}
    measured = measured_phase_scores(scores, readings, camera_angle=None)
    assert measured == {"backswing": 50, "impact": 80}
    assert weakest_phase(measured) == "backswing"
    assert weakest_phase({"top": 100, "impact": 100}) == "top"
    assert score_overall(scores, features=readings) == round((50 * 0.2 + 80 * 0.15) / 0.35)


@pytest.mark.asyncio
@pytest.mark.parametrize("v2", [False, True])
async def test_single_reliable_phase_is_not_a_full_swing_rating(monkeypatch, analysis_input, v2):
    request, _ = analysis_input
    _set_readings(monkeypatch, {"spine_angle_impact_delta": 1.0})
    result = await run_real_analysis(request, club_aware_scoring=v2)
    assert [p for p, ps in result.phase_scores.items() if ps.is_measured] == ["impact"]
    assert WARN_SCORE_LOW_TRUST in result.quality_warnings
    assert not result.phase_highlights
    assert not result.recommendations
    assert not any(ps.is_weakest for ps in result.phase_scores.values())


@pytest.mark.asyncio
async def test_no_measurable_phase_fails_and_preserves_original(monkeypatch, analysis_input):
    request, normalized = analysis_input
    _set_readings(monkeypatch, _ideal_features())
    monkeypatch.setattr(feature_confidence_map, "compute_feature_confidences", lambda *_: {})
    with pytest.raises(KeypointMissingError) as error:
        await run_real_analysis(request, club_aware_scoring=True)
    assert error.value.code == 50116
    assert not normalized.exists()
    assert (normalized.parent / "original.mp4").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "feature,value,issue_type",
    [("wrist_release_timing", 0.1, "casting"), ("downswing_sequence", -4.0, "over_the_top")],
)
async def test_unreliable_downswing_reading_cannot_score_or_trigger_a_drill(
    monkeypatch, analysis_input, feature, value, issue_type
):
    request, _ = analysis_input
    readings = {**_ideal_features(), feature: value}
    assert any(issue.type == issue_type for issue in diagnose_v2(readings, None))
    _set_readings(monkeypatch, readings)
    confidences = dict.fromkeys(readings, 0.95)
    confidences[feature] = 0.0
    monkeypatch.setattr(feature_confidence_map, "compute_feature_confidences", lambda *_: confidences)
    result = await run_real_analysis(request, club_aware_scoring=True, diagnose_fn=diagnose_v2)
    assert result.phase_scores["downswing"].is_measured
    reliable = {k: v for k, v in readings.items() if k != feature}
    assert result.phase_scores["downswing"].score == score_phase(
        reliable, "downswing", club_category="iron", camera_angle="face_on"
    )
    assert not any(issue.type == issue_type for issue in result.issues)
    assert not any(rec.target_issue == issue_type for rec in result.recommendations)


@pytest.mark.asyncio
@pytest.mark.parametrize("hook_failure", [False, True])
async def test_zero_confidence_is_not_replaced_with_one(monkeypatch, analysis_input, hook_failure):
    request, _ = analysis_input
    _set_readings(monkeypatch, _ideal_features())

    def enrich(result, ctx):
        if hook_failure:
            raise RuntimeError("unavailable")
        result.analysis_confidence = 0.0

    result = await run_real_analysis(request, club_aware_scoring=True, enrichment_fn=enrich)
    assert result.analysis_confidence == 0.0
    assert should_recommend_retake(result.analysis_confidence)
    assert result.overall_score <= 52
    assert WARN_SCORE_LOW_TRUST in result.quality_warnings
    assert not result.recommendations
    assert not result.phase_highlights
    assert not any(ps.is_weakest for ps in result.phase_scores.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("include_visible", [False, True])
async def test_filter_hidden_after_enrichment_before_drills(analysis_input, include_visible):
    request, _ = analysis_input

    def diagnose(features, phases, **kwargs):
        issues = [DiagnosedIssue("casting", "抛杆", "high", "a", 0.9)]
        if include_visible:
            issues.append(DiagnosedIssue("early_extension", "提前伸展", "medium", "b", 0.9))
        return issues

    def enrich(result, ctx):
        for issue in result.issues:
            issue.confidence_tier = "hidden" if issue.type == "casting" else "confirmed"

    result = await run_real_analysis(request, diagnose_fn=diagnose, enrichment_fn=enrich)
    assert result.issues[0].confidence_tier == "hidden"
    assert [rec.target_issue for rec in result.recommendations] == (["early_extension"] if include_visible else [])


@pytest.mark.asyncio
async def test_no_body_scale_excludes_size_features_from_score_and_diagnosis(
    monkeypatch, analysis_input, synthetic_pose_result,
):
    request, _ = analysis_input
    synthetic_pose_result.visibility[:, 27:29] = 0
    _set_readings(monkeypatch, {
        "spine_angle_impact_delta": 1.0, "head_lateral_shift": 0.25,
        "top_wrist_position": 0.25, "finish_height": 0.1, "finish_balance": 0.02,
    })
    result = await run_real_analysis(request, club_aware_scoring=True, diagnose_fn=diagnose_v2)
    assert [p for p, score in result.phase_scores.items() if score.is_measured] == ["impact"]
    assert not result.issues
