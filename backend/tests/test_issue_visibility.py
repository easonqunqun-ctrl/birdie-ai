"""隐藏诊断仅留在本人报告，不产生训练、教练摘要或公开问题。"""

from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BadRequestError
from app.models.analysis import AnalysisIssue, SwingAnalysis
from app.models.user import User
from app.services import chat_prompt, coach_recap_service, share_service, training_service
from app.services.llm.coach_recap_prompt import build_fallback_summary, build_recap_messages


def _analysis(*, only_hidden: bool = False) -> SwingAnalysis:
    rows = [
        ("casting", "抛杆", "high", "hidden"),
        ("chicken_wing", "鸡翅", "medium", "confirmed"),
        ("over_the_top", "越顶", "medium", None),
        ("sway_slide", "侧移", "low", "leaning"),
    ]
    return SwingAnalysis(
        id="ana", user_id="user", status="completed", camera_angle="face_on",
        club_type="driver", overall_score=75,
        issues=[
            AnalysisIssue(issue_type=code, name=name, severity=severity, confidence_tier=tier, sort_order=i)
            for i, (code, name, severity, tier) in enumerate(rows)
            if not only_hidden or tier == "hidden"
        ],
    )


async def test_no_weekly_plan_for_hidden_only():
    db = Mock(spec=AsyncSession)
    plan = await training_service.generate_or_update_weekly(
        db, "user", "ana", [{"type": "casting", "severity": "high", "confidence_tier": "hidden"}]
    )
    assert plan is None
    db.execute.assert_not_awaited()
    db.add.assert_not_called()


async def test_automatic_plan_skips_hidden_before_querying_drills():
    db = Mock(spec=AsyncSession)
    rows = Mock()
    rows.scalars.return_value.all.return_value = ["drill_visible"]
    db.execute.return_value = rows
    ids = await training_service._resolve_drill_ids_for_issues(db, [
        {"type": "casting", "severity": "high", "confidence_tier": "hidden"},
        {"type": "sway_slide", "severity": "medium"},
    ])
    assert ids == ["drill_visible"]
    db.execute.assert_awaited_once()
    assert ["sway_slide"] in db.execute.await_args.args[0].compile().params.values()


@pytest.mark.parametrize("only_hidden", [True, False])
async def test_manual_plan_excludes_hidden_before_dropping_tier(monkeypatch, only_hidden):
    analysis = _analysis(only_hidden=only_hidden)
    db = Mock(spec=AsyncSession)
    db.get.return_value = analysis
    rows = Mock()
    rows.scalars.return_value.all.return_value = analysis.issues
    db.execute.return_value = rows
    generate = AsyncMock()
    monkeypatch.setattr(training_service, "generate_or_update_weekly", generate)
    user = User(id="user")
    if only_hidden:
        with pytest.raises(BadRequestError, match="重新拍摄") as err:
            await training_service.add_analysis_to_weekly_plan(db, analysis_id="ana", user=user)
        assert err.value.code == 40015
        generate.assert_not_awaited()
    else:
        await training_service.add_analysis_to_weekly_plan(db, analysis_id="ana", user=user)
        assert [item["type"] for item in generate.await_args.args[3]] == ["chicken_wing", "over_the_top", "sway_slide"]


def test_chat_brief_skips_hidden_before_ranking_and_distinguishes_missing_evidence():
    brief = chat_prompt._format_analysis_brief(_analysis())
    assert "鸡翅、越顶" in brief and "抛杆" not in brief
    hidden = chat_prompt._format_analysis_brief(_analysis(only_hidden=True))
    assert "重拍" in hidden and "无明显问题" not in hidden and "抛杆" not in hidden


async def test_low_trust_empty_diagnosis_calls_for_retake():
    analysis = _analysis()
    analysis.issues = []
    analysis.analysis_confidence = 0.0
    assert "重拍" in chat_prompt._format_analysis_brief(analysis)
    db = Mock(spec=AsyncSession)
    db.get.return_value = analysis
    rows = Mock()
    rows.scalars.return_value.all.return_value = []
    db.execute.return_value = rows
    with pytest.raises(BadRequestError, match="重新拍摄"):
        await training_service.add_analysis_to_weekly_plan(db, analysis_id="ana", user=User(id="user"))


@pytest.mark.parametrize("only_hidden", [True, False])
async def test_public_report_excludes_hidden_from_count_and_names(only_hidden):
    analysis = _analysis(only_hidden=only_hidden)
    analysis.analysis_confidence = 0.0
    analysis.quality_warnings = []
    db = Mock(spec=AsyncSession)
    db.get.return_value = None
    rows = Mock()
    rows.scalar_one_or_none.return_value = analysis
    db.execute.return_value = rows
    report = await share_service.get_public_report(db, analysis_id="ana")
    assert report.quality_warnings == ["score_low_trust"]
    assert analysis.quality_warnings == []
    assert report.issues_total == (0 if only_hidden else 3)  # 包含可见的轻微项
    assert [issue.name for issue in report.issues] == ([] if only_hidden else ["鸡翅", "越顶"])
    assert len(analysis.issues) == (1 if only_hidden else 4)


@pytest.mark.parametrize("only_hidden", [True, False])
async def test_recap_filters_hidden_before_llm_and_fallback(monkeypatch, only_hidden):
    db = Mock(spec=AsyncSession)
    rows = Mock()
    rows.all.return_value = [(_analysis(only_hidden=only_hidden), User(id="user", nickname="球友"))]
    db.execute.return_value = rows
    monkeypatch.setattr(coach_recap_service, "require_active_relation", AsyncMock())
    contexts = await coach_recap_service._load_student_contexts(
        db, coach=User(id="coach"), student_ids=["user"], analysis_ids=["ana"]
    )
    message = build_recap_messages(contexts, session_date="2026-12-14")[1]["content"]
    fallback = build_fallback_summary(contexts, session_date="2026-12-14")
    assert "抛杆" not in message and "抛杆" not in fallback
    if only_hidden:
        assert not contexts[0].issues
        assert "复核" in fallback and "未检出明显" not in fallback
    else:
        assert "鸡翅" in message and "鸡翅" in fallback
