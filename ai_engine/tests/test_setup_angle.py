"""准备阶段机位与上传预判的几何回归。"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from app.pipeline import detect_swings
from app.pipeline.camera_angle import (
    DETECTION_CONFIDENCE_FALLBACK,
    angle_engine_warnings,
    infer_camera_angle_from_pose,
    suggested_camera_angle_for_upload,
)
from app.pipeline.multi_swing import SwingCandidate
from app.pipeline.pose import PoseResult
from app.schemas import DetectSwingsRequest


def _pose(projection, *, aspect=1.0, scale=1.0, mirror=False, fps=30.0) -> PoseResult:
    """在像素等距的空间绕纵轴转动肩髋，再按画幅归一化。"""
    projection = np.asarray(projection)
    n = len(projection)
    points = np.zeros((n, 33, 3), dtype=np.float32)
    torso = scale * 0.20
    for left, right, width, y in ((11, 12, 0.86, 0.5 - torso), (23, 24, 0.48, 0.5)):
        half = width * torso / (2 * aspect)
        dx = projection * half * (-1 if mirror else 1)
        dz = np.sqrt(1 - projection**2) * half
        points[:, left, 0], points[:, right, 0] = 0.5 + dx, 0.5 - dx
        points[:, [left, right], 1] = y
        points[:, left, 2], points[:, right, 2] = dz, -dz
    return PoseResult(points, np.ones((n, 33)), np.ones(n, dtype=bool), n, fps)


@pytest.mark.parametrize("projection, expected", [(0.9, "face_on"), (0.1, "down_the_line"), (0.5, "oblique")])
def test_framing_and_long_finish_do_not_change_setup_angle(projection, expected):
    def detect(aspect, scale, mirror, finish_frames):
        # 片头和收杆均与所选准备阶段方向不同，不能计入本杆。
        frames = [0.0] * 30 + [projection] * 15 + [1.0 - projection] * finish_frames
        pose = _pose(frames, aspect=aspect, scale=scale, mirror=mirror)
        return infer_camera_angle_from_pose(
            pose, declared_raw="dtl", setup_window=(30, 44), frame_aspect=aspect
        )

    reference = detect(9 / 16, 1.0, False, 30)
    assert reference.detected_angle == expected
    assert reference.confidence >= DETECTION_CONFIDENCE_FALLBACK
    assert reference.mismatch == (expected == "face_on")
    assert reference.should_recommend_retake == (expected == "oblique")
    if expected == "oblique":
        assert reference.effective_angle == "down_the_line"
        assert suggested_camera_angle_for_upload(reference) is None
        assert [w.code for w in angle_engine_warnings(reference)] == ["camera_angle_large_offset"]
    for result in (detect(16 / 9, 0.35, True, 30), detect(9 / 16, 1.0, False, 900)):
        assert result.detected_angle == expected
        assert result.offset_deg == pytest.approx(reference.offset_deg, abs=1e-4)
        assert result.confidence == pytest.approx(reference.confidence)


def test_ignore_occluded_frames_outlier_and_label_swaps():
    pose = _pose([0.0] * 3 + [0.95] * 12)
    pose.visibility[0, 11] = 0.1
    pose.valid_mask[1] = False
    pose.keypoints[3::2, [11, 12, 23, 24]] = pose.keypoints[3::2, [12, 11, 24, 23]]
    result = infer_camera_angle_from_pose(pose, setup_window=(0, 14), frame_aspect=1.0)
    assert suggested_camera_angle_for_upload(result) == "face_on"
    assert DETECTION_CONFIDENCE_FALLBACK <= result.confidence < 1.0
    assert not result.should_recommend_retake


def test_side_view_coincident_projections_with_depth_are_measurable():
    pose = _pose([0.0] * 3 + [1.0] * 30)
    result = infer_camera_angle_from_pose(
        pose, declared_raw="face_on", setup_window=(0, 2), frame_aspect=1.0
    )
    assert result.effective_angle == "down_the_line"
    assert result.mismatch
    assert [w.code for w in angle_engine_warnings(result)] == ["camera_angle_mismatch"]


@pytest.mark.parametrize("case", ["occlusion", "collapsed", "nonfinite", "torso", "conflict", "unstable", "few"])
def test_insufficient_setup_evidence_preserves_declaration_without_retake(case):
    pose = _pose([0.5] * 15 + [0.0] * 90)
    if case == "occlusion":
        pose.visibility[:12, 23] = 0.1
    elif case == "collapsed":
        pose.keypoints[:, [11, 23]] = pose.keypoints[:, [12, 24]]
    elif case == "nonfinite":
        pose.keypoints[:, 12, 0] = np.nan
    elif case == "torso":
        pose.keypoints[:, 11:13] = pose.keypoints[:, 23:25]
    elif case == "conflict":
        pose.keypoints[:15, 23:25] = _pose([0.0] * 15).keypoints[:, 23:25]
    elif case == "unstable":
        pose = _pose([0.0, 0.9] * 8)
    elif case == "few":
        pose = _pose([0.0] * 2)
    result = infer_camera_angle_from_pose(
        pose, declared_raw="face_on", setup_window=(0, 14), frame_aspect=1.0
    )
    assert result.confidence < DETECTION_CONFIDENCE_FALLBACK
    assert result.effective_angle == "face_on"
    assert suggested_camera_angle_for_upload(result) is None
    assert not angle_engine_warnings(result)
    assert not result.should_recommend_retake


@pytest.mark.parametrize("mode", ["default_candidate", "no_candidates", "no_dimensions", "no_preparation"])
def test_upload_uses_default_candidate_preparation_or_opening(monkeypatch, mode):
    # 60 fps，片头试挥为正面，正式挥杆前 0.5 秒才转为侧面。
    pose = _pose([0.95] * 60 + [0.1] * 30 + [0.95] * 45, aspect=16 / 9, fps=60)
    # 最后六帧被遮挡。若误用固定 15 帧窗口，可见帧只剩 60%，无法给出建议。
    pose.visibility[84:90, 23] = 0.1
    pre = SimpleNamespace(normalized_video_path="local.mp4", fps=pose.fps, side_padding=0, mirror_for_pose=False)
    if mode != "no_dimensions":
        pre.width, pre.height = 1280, 720
    candidates = [
        SwingCandidate(10, 50, True, 0.8, 0.02, 25, 35),
        SwingCandidate(90, 134, False, 0.9, 0.1, 110, 120),
    ]
    if mode == "no_candidates":
        candidates = []
    elif mode == "no_preparation":
        candidates = [SwingCandidate(0, 50, False, 0.9, 0.1, 25, 35)]
    monkeypatch.setattr(detect_swings, "preprocess_video", lambda _: pre)
    monkeypatch.setattr(detect_swings, "estimate_poses", lambda _, **kw: pose)
    monkeypatch.setattr(detect_swings, "detect_swing_candidates", lambda _: candidates)
    monkeypatch.setattr(
        detect_swings, "build_swing_candidate_items", lambda **_: [c.to_dict(pose.fps) for c in candidates]
    )
    result = detect_swings.run_detect_swings(DetectSwingsRequest(analysis_id="test", video_url="local.mp4"))
    assert result.status == "ok"
    if mode in ("no_dimensions", "no_preparation"):
        assert result.suggested_camera_angle is None
        assert result.camera_angle_confidence == 0.0
    else:
        assert result.default_selected_index == (1 if candidates else 0)
        assert result.suggested_camera_angle == ("down_the_line" if candidates else "face_on")
        assert result.detected_camera_angle == result.suggested_camera_angle
