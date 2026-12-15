"""引擎阶段对象落库、本人报告与进步曲线共用的实测边界。"""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from app.models.analysis import AnalysisIssue, AnalysisRecommendation, SwingAnalysis
from app.models.user import User
from app.services import analysis_service
from app.services.scoring_narrative import build_phase_highlights
from app.tasks import analysis_tasks
from app.tasks.analysis_tasks import _dump_phase_scores


@pytest.fixture
def analysis(monkeypatch: pytest.MonkeyPatch) -> SwingAnalysis:
    row = SwingAnalysis(
        id="ana_test",
        user_id="usr_test",
        status="completed",
        camera_angle="down_the_line",
        club_type="iron_7",
        analysis_mode="full_swing",
        engine_version="v2",
        analysis_confidence=0.83,
        overall_score=64,
        created_at=datetime.now(UTC),
        video_url="https://example.com/swing.mp4",
        phase_timestamps={"backswing": {"start": 0.5, "end": 1.25}},
        phase_scores=_dump_phase_scores({
            "backswing": {"score": 50, "label": "上杆", "is_measured": False, "is_weakest": True},
            "top": {"score": 65, "label": "顶点"},
            "impact": {"score": 50, "label": "击球", "is_measured": True, "is_weakest": True},
        }),
        recommendations=[
            AnalysisRecommendation(drill_id=target, target_issue=target, sort_order=i)
            for i, target in enumerate(["weak_backswing", "weak_impact"])
        ],
    )
    monkeypatch.setattr(analysis_service, "_load_owned", AsyncMock(return_value=row))
    return row


async def _read(row: SwingAnalysis):
    return await analysis_service.get_report(
        analysis_id=row.id, user=User(id=row.user_id), db=AsyncMock()
    )


async def test_only_measured_scores_used_but_replay_is_preserved(analysis):
    stored = analysis.phase_scores
    assert stored["backswing"]["is_measured"] is False
    assert stored["backswing"]["is_weakest"] is False
    assert analysis_service._flatten_phase_scores(stored) == {"top": 65, "impact": 50}
    report = await _read(analysis)
    assert report.phase_timestamps["backswing"].end == 1.25
    assert report.phase_scores["backswing"].is_measured is False
    assert report.phase_scores["impact"].is_weakest is True
    assert report.phase_scores["top"].is_measured is True
    assert len(report.phase_highlights) == 1
    assert "击球" in report.phase_highlights[0]
    assert [r.target_issue for r in report.recommendations] == ["weak_impact"]


@pytest.mark.parametrize(("confidence", "warnings"), [(0.0, []), (0.499, []), (0.86, ["score_low_trust"])])
async def test_low_trust_does_not_claim_strengths_or_prescribe_weak_phase(analysis, confidence, warnings):
    analysis.analysis_confidence = confidence
    analysis.quality_warnings = warnings
    analysis.phase_scores["top"]["score"] = 95
    report = await _read(analysis)
    assert report.analysis_confidence == confidence
    assert report.quality_warnings == warnings
    assert report.phase_highlights == []
    assert not any(p.is_weakest for p in report.phase_scores.values())
    assert report.recommendations == []


async def test_legacy_report_preserves_real_fifty_and_old_confidence_default(analysis):
    analysis.analysis_confidence = None
    analysis.phase_scores = {"setup": {"label": "站位", "score": 50, "is_weakest": True}, "impact": 58}
    report = await _read(analysis)
    assert report.analysis_confidence == 1.0
    assert report.phase_scores["setup"].is_measured is True
    assert report.phase_scores["setup"].is_weakest is True
    assert "站位" in report.phase_highlights[0]


async def test_single_measured_phase_cannot_be_ranked(analysis):
    analysis.phase_scores["top"]["is_measured"] = False
    report = await _read(analysis)
    assert report.phase_scores["impact"].is_weakest is False
    assert report.phase_highlights == []
    assert report.recommendations == []


def test_equal_low_scores_pick_first_phase_in_swing_order():
    lines = build_phase_highlights({"impact": 55, "setup": 55}, analysis_confidence=0.5)
    assert "站位" in lines[0]


async def test_hidden_issue_remains_private_but_does_not_drive_drills(analysis):
    analysis.issues = [
        AnalysisIssue(
            issue_type=issue, name=issue, description=issue,
            confidence_tier=tier, severity="high", sort_order=i,
        )
        for i, (issue, tier) in enumerate([("casting", "hidden"), ("grip_weak", None)])
    ]
    analysis.recommendations = [
        AnalysisRecommendation(drill_id=target, target_issue=target, sort_order=i)
        for i, target in enumerate(["casting", "grip_weak"])
    ]
    report = await _read(analysis)
    assert [i.type for i in report.issues] == ["casting", "grip_weak"]
    assert [r.target_issue for r in report.recommendations] == ["grip_weak"]


async def test_only_hidden_issues_do_not_trigger_fallback(analysis):
    analysis.issues = [
        AnalysisIssue(
            issue_type="casting", name="抛杆", description="待确认",
            confidence_tier="hidden", severity="high", sort_order=0,
        ),
    ]
    report = await _read(analysis)
    assert report.recommendations == []


async def test_no_measurable_phase_routes_to_retake_and_quota_refund(monkeypatch):
    meta = {"video_url": "https://example.com/swing.mp4", "camera_angle": "face_on", "club_type": "iron_7"}
    engine = AsyncMock()
    engine.analyze.return_value = {"status": "failed", "error_code": 50116, "error_message": "请重拍"}
    fail, complete = AsyncMock(), AsyncMock()
    monkeypatch.setattr(analysis_tasks, "_mark_processing", AsyncMock(return_value=meta))
    monkeypatch.setattr(analysis_tasks, "_progress_stages_loop", AsyncMock())
    monkeypatch.setattr(analysis_tasks, "get_ai_engine", lambda: engine)
    monkeypatch.setattr(analysis_tasks, "_mark_failed", fail)
    monkeypatch.setattr(analysis_tasks, "_mark_completed", complete)
    await analysis_tasks._run_swing_analysis_async("ana_test")
    fail.assert_awaited_once_with("ana_test", error_code=50116, error_message="请重拍", refund=True)
    complete.assert_not_awaited()
