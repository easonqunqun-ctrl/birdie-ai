"""纯软件测试。所有评分和字节均为人为构造，不写入真实盲评集。"""

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.ecs.coach_comparison import Manifest, compare
from app.schemas import AnalyzeResult, PhaseTimestamps


def _review(score, coach_id="a", **kwargs):
    return dict(coach_id=coach_id, rubric_id="test", blind=True, score=score, **kwargs)


def _swing(tmp_path, i=0, **changes):
    video = tmp_path / f"{i}.mp4"
    video.write_bytes(b"\0\0\0\x18ftypisom" + bytes([i]))
    return {
        "swing_id": f"s{i}", "player_id": f"p{i}", "split": "validation", "source": "unit-test",
        "authorized": True, "authorization_ref": "test-only", "video": video.name,
        "sha256": hashlib.sha256(video.read_bytes()).hexdigest(), "mode": "full_swing",
        "camera_angle": "face_on", "club_type": "iron_7", "swing_count": 1, "swing_index": 0,
        "impact_window_sec": [2.5, 3.5], "reviews": [_review(70)], **changes,
    }


def _manifest(*swings):
    return Manifest.model_validate({"rubric_id": "test", "scale": "0-100", "swings": list(swings)})


def _prediction(s, score=80, **changes):
    ts = PhaseTimestamps(setup={}, backswing={}, top={}, downswing={}, impact={"start": 3}, follow_through={})
    return AnalyzeResult.model_validate({
        "analysis_id": s["swing_id"], "status": "completed", "overall_score": score, "analysis_confidence": .8,
        "engine_version": "v2", "selected_swing_index": 0, "phase_timestamps": ts, **changes,
    })


@pytest.mark.parametrize("changes", [
    {"authorized": False}, {"authorized": 1}, {"authorization_ref": "  "}, {"source": ""},
    {"mode": "putting"}, {"club_type": "unknown"}, {"sha256": "invalid"}, {"swing_index": 1},
    {"impact_window_sec": [3, 2]}, {"reviews": [_review(-1)]}, {"reviews": [_review(101)]},
    {"reviews": [_review(True)]}, {"reviews": [_review(float("nan"))]}, {"reviews": [_review("70")]},
    {"reviews": [_review(None)]}, {"reviews": [_review(55), _review(70)]},
    {"reviews": [{**_review(80), "blind": False}]}, {"reviews": [{**_review(80), "rubric_id": "other"}]},
    {"reviews": [{"coach_id": "a", "rubric_id": "test", "blind": True}]},
    {"engine_score": 99},
])
def test_invalid_evidence_rejected(tmp_path, changes):
    with pytest.raises(ValidationError):
        _manifest(_swing(tmp_path, **changes))


def test_sha_index_canonical_id_and_player_split_are_all_checked(tmp_path):
    a, b = _swing(tmp_path), _swing(tmp_path, 1)
    for duplicate in (
        {**b, "swing_id": a["swing_id"]},
        {**a, "swing_id": b["swing_id"]},
        {**b, "player_id": a["player_id"], "split": "calibration"},
    ):
        with pytest.raises(ValidationError):
            _manifest(a, duplicate)
    with pytest.raises(ValidationError):
        Manifest(rubric_id="test", scale="1-10", swings=[])
    first = {**a, "swing_count": 2}
    second = {**first, "swing_id": "second", "swing_index": 1}
    with pytest.raises(ValidationError):
        _manifest(first, second)
    assert len(_manifest(first, {**second, "impact_window_sec": [5, 6]}).swings) == 2


@pytest.mark.asyncio
async def test_each_swing_counts_once_and_abstentions_are_not_zero(tmp_path):
    swings = [
        _swing(tmp_path, 0, reviews=[_review(60), _review(80, "b"), _review(None, "c", reason="遮挡")]),
        _swing(tmp_path, 1, reviews=[_review(80)]),
        _swing(tmp_path, 2, reviews=[_review(90)]),
        _swing(tmp_path, 3, reviews=[_review(None, reason="遮挡")]),
        _swing(tmp_path, 4, reviews=[]),
        _swing(tmp_path, 5, split="calibration", reviews=[_review(0)]),
    ]
    analyze = AsyncMock(side_effect=[_prediction(swings[i], v) for i, v in [(0, 60), (1, 80), (2, 100), (5, 0)]])
    report = await compare(_manifest(*swings), tmp_path, analyze)
    assert analyze.await_count == 4
    request = analyze.await_args_list[0].args[0]
    assert request.force_engine_version == "v2" and request.selected_swing_index == 0
    assert request.video_url == str(tmp_path / "0.mp4")
    assert report["rows"][0]["coach_score"] == 70 and report["rows"][0]["error"] == -10
    v = report["splits"]["validation"]
    assert v["compared"] == 3 and v["players"] == 5 and v["declined_reviews"] == 2
    assert v["mae"] == pytest.approx(20/3) and v["bias"] == 0 and v["pearson_r"] == pytest.approx(1)
    assert report["splits"]["calibration"]["compared"] == 1
    assert "pearson_r" not in report["splits"]["calibration"]


@pytest.mark.asyncio
async def test_unreviewed_predictions_never_count_as_pairs(tmp_path):
    s = _swing(tmp_path, reviews=[])
    declined = _swing(tmp_path, 1, reviews=[_review(None, reason="incomplete")])
    predict = AsyncMock(return_value=_prediction(s, 72))
    report = await compare(_manifest(s, declined), tmp_path, predict, predict_unreviewed=True)
    predict.assert_awaited_once()
    row = report["rows"][0]
    assert row["engine_score"] == 72 and row["coach_score"] is None and "error" not in row
    v = report["splits"]["validation"]
    assert v["unreviewed"] == 1 and v["compared"] == 0 and "mae" not in v
    assert v["status_counts"] == {"unreviewed": 1, "coach_declined": 1}


@pytest.mark.asyncio
async def test_refusals_fallback_wrong_swing_and_errors_are_explicit(tmp_path):
    swings = [_swing(tmp_path, i) for i in range(11)]
    swings[4].update(swing_index=1, swing_count=2)
    swings[5].update(swing_count=2)
    swings[6].update(impact_window_sec=[4, 5])
    predict = AsyncMock(side_effect=[
        _prediction(swings[0], engine_version="v1"), _prediction(swings[1], engine_warnings=[{"code": "fallback_to_v1"}]),
        _prediction(swings[2], None), _prediction(swings[3], status="failed", error_code=50104),
        _prediction(swings[4]), _prediction(swings[5]), _prediction(swings[6]),
        _prediction(swings[7], analysis_confidence=0.49), _prediction(swings[8], quality_warnings=["score_low_trust"]),
        RuntimeError("private path"), _prediction(swings[10], engine_warnings=[{"code": "camera_angle_mismatch"}]),
    ])
    report = await compare(_manifest(*swings), tmp_path, predict)
    v = report["splits"]["validation"]
    assert v["status_counts"] == {"failed": 4, "engine_declined": 3, "mismatch": 4}
    assert v["not_compared"] == 11 and not (v.keys() & {"mae", "bias", "pearson_r"})
    assert "private path" not in json.dumps(report)


@pytest.mark.asyncio
async def test_no_correlation_with_uniform_scores_or_across_clubs(tmp_path):
    swings = [_swing(tmp_path, i) for i in range(4)]
    swings[-1].update(club_type="driver")
    predict = AsyncMock(side_effect=[_prediction(s, i + 70) for i, s in enumerate(swings)])
    report = await compare(_manifest(*swings), tmp_path, predict)
    v = report["splits"]["validation"]
    assert "mae" not in v and "pearson_r" not in v
    assert v["by_view_club"]["face_on/iron_7"]["mae"] == 1
    assert "pearson_r" not in v["by_view_club"]["face_on/iron_7"]


@pytest.mark.asyncio
async def test_local_hash_check_before_inference_and_split_selection(tmp_path):
    swings = [_swing(tmp_path, i) for i in range(4)]
    swings[0].update(sha256="0" * 64)
    swings[1].update(video="https://example.com/video.mp4")
    (tmp_path / "2.mp4").write_bytes(b"#EXTM3U")
    swings[3].update(split="calibration")
    predict = AsyncMock()
    report = await compare(_manifest(*swings), tmp_path, predict, split="validation")
    predict.assert_not_awaited()
    assert [r["reason"] for r in report["rows"]] == ["hash_mismatch", "video_unavailable", "unsupported_container"]
    assert "calibration" not in report["splits"]


@pytest.mark.parametrize("flags,status", [(["--check-only"], "verified"), ([], "unreviewed")])
def test_cli_stdout_is_json_even_when_initializing_real_engine(tmp_path, flags, status):
    manifest = tmp_path / "manifest.json"
    swing = _swing(tmp_path, reviews=[_review(70)] if flags else [])
    manifest.write_text(_manifest(swing).model_dump_json())
    root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, str(root / "scripts/compare_coach_scores.py"), str(manifest), *flags],
        capture_output=True, text=True, check=True,
    )
    report = json.loads(proc.stdout)
    assert report["check_only"] is bool(flags) and report["rows"][0]["status"] == status
    assert "mae" not in report["splits"]["validation"]
