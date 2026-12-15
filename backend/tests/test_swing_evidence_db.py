"""全挥杆证据边界集成测试，需在迁移至 head 的独立 PostgreSQL 测试库执行。

CI 使用固定响应，本机可额外读入实拍响应。任务、PostgreSQL 写入、JWT 鉴权和 ASGI 读回均走项目实际代码。
"""

import json
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import delete, select

from app.core.database import AsyncSessionLocal
from app.core.security import create_access_token, new_id, new_invite_code
from app.models import SwingAnalysis, User
from app.models.analysis import AnalysisRecommendation
from app.tasks.analysis_tasks import _mark_completed
from tests.fakes import FakeAIEngine


@pytest_asyncio.fixture
async def swing_record(request: pytest.FixtureRequest) -> AsyncIterator[tuple[SwingAnalysis, dict[str, str]]]:
    camera_angle, club_type = getattr(request, "param", ("down_the_line", "iron_7"))
    user_id = new_id("usr")
    openid = new_id("mock")
    record = SwingAnalysis(
        id=new_id("ana"),
        user_id=user_id,
        status="processing",
        camera_angle=camera_angle,
        club_type=club_type,
        video_url="https://example.com/swing.mp4",
    )
    async with AsyncSessionLocal() as db:
        assert db.get_bind().dialect.name == "postgresql"
        db.add(User(id=user_id, wechat_openid=openid, market="cn", invite_code=new_invite_code()))
        await db.flush()
        db.add(record)
        await db.commit()
    try:
        token, _ = create_access_token(user_id, openid)
        yield record, {"Authorization": f"Bearer {token}"}
    finally:
        # 只清理本例刚创建的随机用户，由外键级联清理本例的报告和训练记录。
        async with AsyncSessionLocal() as db:
            await db.execute(delete(User).where(User.id == user_id, User.wechat_openid == openid))
            await db.commit()


async def _get(client: AsyncClient, path: str, headers: dict[str, str] | None = None) -> dict:
    response = await client.get(path, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["code"] == 0
    return response.json()["data"]


@pytest.mark.parametrize("confidence", [0.0, 0.875])
async def test_engine_result_round_trip(client: AsyncClient, fake_ai_engine: FakeAIEngine, swing_record, confidence):
    record, headers = swing_record
    result = await fake_ai_engine.analyze(
        analysis_id=record.id, video_url=record.video_url, camera_angle=record.camera_angle, club_type=record.club_type
    )
    result.update(engine_version="v2", analysis_confidence=confidence)
    result["phase_scores"]["backswing"].update(score=50, is_measured=False, is_weakest=True)
    result["phase_scores"]["downswing"].update(score=50, is_measured=True, is_weakest=True)
    # 模拟曾按严重度先推荐动作、后赋予诊断分级的旧引擎。
    result["issues"][0].update(confidence_tier="hidden", confidence=0.18)
    result["issues"][1].update(confidence_tier="confirmed", confidence=0.92)
    result["recommendations"].append({"drill_id": "drill_hip_rotation", "target_issue": "early_extension"})
    await _mark_completed(record.id, result)

    # 独立会话直接读 JSONB 和推荐子表，避免只验证内存中的响应值。
    async with AsyncSessionLocal() as db:
        stored = await db.get(SwingAnalysis, record.id)
        assert stored is not None and stored.status == "completed"
        assert stored.analysis_confidence == confidence
        assert stored.phase_scores["backswing"]["is_measured"] is False
        assert stored.phase_scores["backswing"]["is_weakest"] is False
        assert stored.phase_scores["downswing"]["is_measured"] is True
        targets = await db.scalars(
            select(AnalysisRecommendation.target_issue).where(AnalysisRecommendation.analysis_id == record.id)
        )
        assert set(targets) == {"casting", "early_extension"}

    path = f"/v1/analyses/{record.id}"
    report = await _get(client, path, headers)
    assert report["analysis_confidence"] == confidence
    assert report["phase_scores"]["backswing"]["is_measured"] is False
    assert report["phase_timestamps"]["backswing"] == {"start": 0.8, "end": 1.5}
    assert report["phase_scores"]["downswing"]["is_measured"] is True
    assert report["phase_scores"]["downswing"]["is_weakest"] is (confidence >= 0.5)
    assert bool(report["phase_highlights"]) is (confidence >= 0.5)
    assert [issue["confidence_tier"] for issue in report["issues"]] == ["hidden", "confirmed"]
    assert [r["target_issue"] for r in report["recommendations"]] == ["early_extension"]

    progress = await _get(client, "/v1/users/me/analysis-progress", headers)
    (point,) = progress["points"]
    assert point["analysis_id"] == record.id
    assert point["analysis_confidence"] == confidence
    assert "backswing" not in point["phase_scores"]
    assert point["phase_scores"]["downswing"] == 50

    public = await _get(client, f"{path}/public")
    assert public["issues_total"] == 1
    assert [issue["name"] for issue in public["issues"]] == [result["issues"][1]["name"]]
    assert "analysis_confidence" not in public
    if confidence == 0:
        assert "score_low_trust" in public["quality_warnings"]


@pytest.mark.skipif(not os.getenv("SWING_REPORT_DIR"), reason="未指定本机实拍响应目录")
@pytest.mark.parametrize(
    "swing_record",
    [pytest.param(("face_on", "iron_7"), id="face_on"), pytest.param(("down_the_line", "driver"), id="down_the_line")],
    indirect=True,
)
async def test_real_video_round_trip(client: AsyncClient, swing_record):
    record, headers = swing_record
    source = Path(os.environ["SWING_REPORT_DIR"]) / f"{record.camera_angle}.json"
    result = json.loads(source.read_text(encoding="utf-8"))
    assert result["analysis_id"] == f"timing-{record.camera_angle}"
    assert result["status"] == "completed" and result["engine_version"] == "v2"
    assert not any(w["code"] == "fallback_to_v1" for w in result["engine_warnings"])
    await _mark_completed(record.id, result)

    path = f"/v1/analyses/{record.id}"
    report = await _get(client, path, headers)
    assert report["id"] == record.id and report["status"] == "completed"
    assert (report["camera_angle"], report["club_type"]) == (record.camera_angle, record.club_type)
    assert report["phase_timestamps"] == result["phase_timestamps"]
    assert report["quality_warnings"] == result["quality_warnings"]
    assert report["feature_confidences"] == result["feature_confidences"]
    phases = result["phase_scores"]
    assert len(phases) == 6 and report["phase_scores"].keys() == phases.keys()
    for name, phase in phases.items():
        actual = report["phase_scores"][name]
        assert actual["is_measured"] is phase["is_measured"]
        assert actual["score"] == phase["score"]
        if not phase["is_measured"]:
            assert not actual["is_weakest"]
    assert [(i["type"], i["confidence_tier"]) for i in report["issues"]] == [
        (i["type"], i["confidence_tier"]) for i in result["issues"]
    ]

    progress = await _get(client, "/v1/users/me/analysis-progress", headers)
    (point,) = progress["points"]
    assert point["analysis_id"] == record.id
    assert point["phase_scores"] == {k: p["score"] for k, p in phases.items() if p["is_measured"]}
    for field in ("engine_version", "overall_score", "analysis_confidence"):
        assert report[field] == point[field] == result[field]

    public = await _get(client, f"{path}/public")
    visible = [i for i in result["issues"] if i["confidence_tier"] != "hidden"]
    assert public["overall_score"] == result["overall_score"]
    assert public["issues_total"] == len(visible)
    assert public["issues"] == [
        {"name": i["name"], "severity": i["severity"]} for i in visible if i["severity"] in ("high", "medium")
    ][:3]
    assert "analysis_confidence" not in public


async def test_legacy_jsonb_fifty_remains_measured(client: AsyncClient, swing_record):
    record, headers = swing_record
    # 直接写入无 is_measured 键的历史格式，不能通过新版任务补齐字段后再测。
    async with AsyncSessionLocal() as db:
        row = await db.get(SwingAnalysis, record.id)
        row.status = "completed"
        row.analyzed_at = datetime.now(UTC)
        row.overall_score = 68
        row.phase_scores = {
            "backswing": {"score": 50, "label": "上杆轨迹", "is_weakest": True},
            "impact": {"score": 86, "label": "击球触球"},
        }
        await db.commit()

    report = await _get(client, f"/v1/analyses/{record.id}", headers)
    phase = report["phase_scores"]["backswing"]
    assert phase["is_measured"] is True
    assert phase["is_weakest"] is True
    assert phase["score"] == 50
    progress = await _get(client, "/v1/users/me/analysis-progress", headers)
    assert progress["points"][0]["phase_scores"] == {"backswing": 50, "impact": 86}
