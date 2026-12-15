"""V2 正面世界坐标转体与投影回退回归。"""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest

from app.pipeline.phases import PhaseInfo, PhaseSegmentResult
from app.pipeline.pose import PoseResult
from app.pipeline.rotation_track import (
    BASE_CONFIDENCE,
    RotationTrackResult,
    apply_rotation_track,
    compute_rotation_track,
)


def _axis(points: np.ndarray, left: int, angle: float, length: float) -> None:
    radians = np.radians(angle)
    offset = np.array([np.cos(radians), 0.0, np.sin(radians)]) * length / 2
    points[:, left] = offset
    points[:, left + 1] = -offset


def _swing() -> tuple[PoseResult, PhaseSegmentResult]:
    phases = PhaseSegmentResult(
        phases={"setup": PhaseInfo(2, 8, 6)},
        swing_start=9,
        swing_end=33,
        top_frame=22,
        impact_frame=28,
        handedness="right",
        lead_wrist_idx=15,
        lead_shoulder_idx=11,
        fps=30.0,
    )
    world = np.zeros((36, 33, 3))
    # 准备位略有偏转，顶点停顿前与下杆后均有更高峰。
    for frames, shoulder, hip in [
        (slice(0, 9), -2, 3),
        (slice(9, 18), 98, 73),
        (slice(18, 23), 68, 43),
        (slice(23, None), 108, 88),
    ]:
        _axis(world[frames], 11, shoulder, 0.32)
        _axis(world[frames], 23, hip, 0.23)
    # 图像中的投影倾斜独立于世界转角，归一化 z 不可用作世界坐标。
    image = world.copy()
    image[:, [11, 12], 1] = 0.3
    image[:, [23, 24], 1] = 0.6
    image[9:, 11, 1] += 0.01
    return PoseResult(image, np.ones((36, 33)), np.ones(36, bool), 36, 30.0, world), phases


@pytest.mark.parametrize("mirror,swap", [(False, False), (False, True), (True, False), (True, True)])
def test_world_uses_relative_turn_and_only_the_top_window(mirror: bool, swap: bool) -> None:
    pose, phases = _swing()
    for points in (pose.keypoints, pose.world_keypoints):
        if mirror:
            points[..., 0] *= -1
        if swap:
            points[:, [11, 12, 23, 24]] = points[:, [12, 11, 24, 23]]
    meta: list[RotationTrackResult] = []
    features = apply_rotation_track(
        {"hip_rotation_top": 2.0, "tempo_ratio": 3.0},
        pose.keypoints,
        phases,
        camera_angle="face_on",
        visibility=np.zeros_like(pose.visibility),  # 投影骨长降权不污染世界坐标分支
        depth_pose=pose,
        track_result_out=meta,
    )
    assert features == pytest.approx(
        {"shoulder_rotation_top": 70, "hip_rotation_top": 40, "x_factor": 30, "tempo_ratio": 3}
    )
    assert meta[0].source == "world"
    assert meta[0].quality_warnings == []
    assert meta[0].rotation_confidence == BASE_CONFIDENCE


def test_world_respects_fps_and_excludes_downswing_without_seeing_the_future() -> None:
    pose, phases = _swing()
    pose.fps = 60
    # 60fps 取 10 帧。前七帧稳定，后三帧缺失，不能挪用顶点后的点。
    pose.world_keypoints[13:20] = pose.world_keypoints[18]
    pose.valid_mask[20:23] = False
    result = compute_rotation_track(pose.keypoints, phases, camera_angle="face_on", depth_pose=pose)
    assert result.source == "world"
    assert result.shoulder_rotation_top == pytest.approx(70)
    assert result.rotation_confidence == pytest.approx(BASE_CONFIDENCE * 0.7)


@pytest.mark.parametrize("window", [slice(2, 9), slice(18, 23)])
def test_original_weakest_joint_visibility_limits_confidence(window: slice) -> None:
    pose, phases = _swing()
    pose.visibility[window, 24] = 0.56
    result = compute_rotation_track(pose.keypoints, phases, camera_angle="face_on", depth_pose=pose)
    assert result.source == "world"
    assert result.rotation_confidence == pytest.approx(0.56)


def test_world_uses_common_frames_and_filters_an_isolated_spike() -> None:
    pose, phases = _swing()
    _axis(pose.world_keypoints[18:19], 11, -70, 0.32)
    pose.world_keypoints[20, 24] = np.nan
    result = compute_rotation_track(pose.keypoints, phases, camera_angle="face_on", depth_pose=pose)
    assert result.source == "world"
    assert result.shoulder_rotation_top == pytest.approx(70)
    assert result.hip_rotation_top == pytest.approx(40)
    assert result.rotation_confidence == pytest.approx(BASE_CONFIDENCE * 3 / 5)


@pytest.mark.parametrize(
    "fault",
    [
        "missing", "truncated", "invalid_setup", "low_setup", "low_top", "different_frames",
        "nonfinite", "degenerate", "length", "dispersed", "opposite", "side_setup", "excessive",
    ],
)
def test_bad_world_signal_falls_back_to_original_projection(fault: str) -> None:
    pose, phases = _swing()
    world = pose.world_keypoints
    if fault == "missing":
        pose.world_keypoints = None
    elif fault == "truncated":
        pose = replace(pose, world_keypoints=world[:-1])
    elif fault == "invalid_setup":
        pose.valid_mask[2:6] = False
    elif fault == "low_setup":
        pose.visibility[2:6, 11] = 0.3
    elif fault == "low_top":
        pose.visibility[18:21, 24] = 0.2
    elif fault == "different_frames":
        pose.visibility[18:20, 11] = 0.2
        pose.visibility[20:22, 24] = 0.2
    elif fault == "nonfinite":
        world[18:21, 23, 2] = np.nan
    elif fault == "degenerate":
        world[18:23, 11] = world[18:23, 12]
    elif fault == "length":
        world[18:23, [23, 24]] *= 1.5
    elif fault == "dispersed":
        for i, angle in enumerate((-60, -20, 20, 60, 100), 18):
            _axis(world[i : i + 1], 11, angle, 0.32)
    elif fault == "opposite":
        _axis(world[18:23], 23, -40, 0.23)
    elif fault == "side_setup":
        _axis(world[2:9], 11, 89, 0.32)
    elif fault == "excessive":
        _axis(world[18:23], 11, 120, 0.32)
    expected = compute_rotation_track(pose.keypoints, phases, camera_angle="face_on")
    actual = compute_rotation_track(pose.keypoints, phases, camera_angle="face_on", depth_pose=pose)
    assert actual == expected
    assert actual.source == "image"


@pytest.mark.parametrize("camera", [None, "down_the_line"])
def test_no_depth_outside_explicit_face_on(camera: str | None) -> None:
    pose, phases = _swing()
    expected = compute_rotation_track(pose.keypoints, phases, camera_angle=camera)
    result = compute_rotation_track(pose.keypoints, phases, camera_angle=camera, depth_pose=pose)
    assert result == expected
    if camera == "down_the_line":
        assert result.as_feature_dict() == {}


@pytest.mark.parametrize("delay", [0, 1, 2])
def test_long_pause_uses_stable_frames_even_when_top_is_late(delay: int) -> None:
    pose, phases = _swing()
    phases.swing_start = 8
    phases.top_frame = 22 + delay
    # 0.4 秒以上持顶，末尾两个骨架估计偏小，刚过顶点后手腕已明显下降。
    pose.keypoints[:, 15, :2] = (0.5, 0.6)
    pose.keypoints[9:23, 15, 1] = 0.2
    pose.world_keypoints[9:21] = pose.world_keypoints[18]
    _axis(pose.world_keypoints[21:23], 11, 55, 0.32)
    _axis(pose.world_keypoints[21:23], 23, 36, 0.23)
    rotation = compute_rotation_track(pose.keypoints, phases, camera_angle="face_on", depth_pose=pose)
    assert rotation.source == "world"
    assert rotation.shoulder_rotation_top == pytest.approx(70)
    assert rotation.hip_rotation_top == pytest.approx(40)
