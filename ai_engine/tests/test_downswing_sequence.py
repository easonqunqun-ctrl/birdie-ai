"""V2 下杆时序的连续观测、帧率换算及评分和诊断口径。"""

import numpy as np
import pytest

from app.pipeline.feature_confidence_map import compute_feature_confidences
from app.pipeline.features import extract_features, geometry_keypoints
from app.pipeline.phases import segment_phases
from app.pipeline.pose import (
    LANDMARK_LEFT_HIP,
    LANDMARK_LEFT_SHOULDER,
    LANDMARK_RIGHT_HIP,
    LANDMARK_RIGHT_SHOULDER,
)
from app.pipeline.real_pipeline_v2 import diagnose_v2
from app.pipeline.scoring import score_phase
from tests.test_features import _set_line

SHOULDERS = (LANDMARK_LEFT_SHOULDER, LANDMARK_RIGHT_SHOULDER)
HIPS = (LANDMARK_LEFT_HIP, LANDMARK_RIGHT_HIP)
SEQUENCE = "downswing_sequence"


def _turn(pose, phases, shoulder=2, hip=6):
    for axis, offset in ((SHOULDERS, shoulder), (HIPS, hip)):
        _set_line(pose.keypoints[phases.top_frame :], *axis, 0)
        _set_line(pose.keypoints[phases.top_frame + offset :], *axis, 6)


def _measure(pose, phases, aspect=1.0):
    geometry = geometry_keypoints(pose.keypoints, aspect)
    features = extract_features(pose.keypoints, phases, geometry=geometry)
    conf = compute_feature_confidences(pose, phases, features, geometry)
    return features.get(SEQUENCE), conf[SEQUENCE]


@pytest.mark.parametrize(
    "shoulder,hip,severity,ms",
    [(2, 3, "low", 33), (2, 4, "medium", 67), (2, 6, "high", 133), (2, 2, None, None), (6, 2, None, None)],
)
def test_same_time_gap_gives_same_score_and_feedback_at_30_and_60_fps(
    synthetic_pose_result, shoulder, hip, severity, ms
):
    pose = synthetic_pose_result
    phases = segment_phases(pose)
    scores = []
    for scale in (1, 2):
        phases.fps = pose.fps = 30.0 * scale
        _turn(pose, phases, shoulder * scale, hip * scale)
        value, confidence = _measure(pose, phases)
        assert value == shoulder - hip
        assert confidence == 0.9
        assert extract_features(pose.keypoints, phases)[SEQUENCE] == (shoulder - hip) * scale
        features = {SEQUENCE: value}
        scores.append(score_phase(features, "downswing", camera_angle="face_on", club_category="iron"))
        issues = diagnose_v2(features, phases, camera_angle="face_on", club_category="iron")
        if severity is None:
            assert not issues
        else:
            (issue,) = issues
            assert issue.severity == severity
            assert f"早约 {ms} 毫秒" in issue.description
            assert issue.metrics == features
    assert scores[0] == scores[1]


@pytest.mark.parametrize("second_angle", [0, -6])
def test_spike_or_reversal_does_not_hide_later_confirmed_start(synthetic_pose_result, second_angle):
    pose = synthetic_pose_result
    phases = segment_phases(pose)
    _turn(pose, phases, shoulder=5, hip=3)
    top = phases.top_frame
    _set_line(pose.keypoints[top + 1], *SHOULDERS, 6)
    _set_line(pose.keypoints[top + 2], *SHOULDERS, second_angle)
    assert _measure(pose, phases) == (2.0, 0.9)
    assert extract_features(pose.keypoints, phases)[SEQUENCE] == -2.0
    pose.valid_mask[top + 3] = False
    assert _measure(pose, phases)[1] == 0


def test_two_high_fps_samples_are_too_short_and_confirmation_requires_visibility(synthetic_pose_result):
    pose = synthetic_pose_result
    phases = segment_phases(pose)
    phases.fps = pose.fps = 60
    _turn(pose, phases, shoulder=5, hip=3)
    top = phases.top_frame
    _set_line(pose.keypoints[top + 1 : top + 3], *SHOULDERS, 6)
    assert _measure(pose, phases) == (1.0, 0.9)
    pose.visibility[top + 7, LANDMARK_LEFT_SHOULDER] = 0.2
    assert _measure(pose, phases) == (1.0, 0.0)


def test_unconfirmed_last_frame_and_missing_endpoint_are_not_measurable(synthetic_pose_result):
    pose = synthetic_pose_result
    phases = segment_phases(pose)
    _turn(pose, phases, shoulder=phases.phases["downswing"].end_frame - phases.top_frame)
    assert _measure(pose, phases) == (None, 0.0)
    _turn(pose, phases)
    pose.keypoints[phases.top_frame + 1, LANDMARK_LEFT_SHOULDER] = 0
    assert _measure(pose, phases) == (None, 0.0)


@pytest.mark.parametrize("axis,first", [(SHOULDERS, 2), (HIPS, 6)])
@pytest.mark.parametrize("side", [0, 1])
def test_axis_needs_both_endpoints_from_top_through_its_own_confirmation(
    synthetic_pose_result, axis, first, side
):
    pose = synthetic_pose_result
    phases = segment_phases(pose)
    _turn(pose, phases)
    top = phases.top_frame
    for offset, visibility in ((0, 0.2), (first - 1, np.nan), (first, 0.49), (first + 1, 0.0)):
        pose.visibility[top + offset, axis[side]] = visibility
        assert _measure(pose, phases)[1] == 0
        pose.visibility[top + offset, axis[side]] = 0.9
    pose.visibility[top + first + 2 :, axis[side]] = 0
    assert _measure(pose, phases) == (-4.0, 0.9)


def test_visibility_window_ends_at_confirmation_in_corrected_geometry(synthetic_pose_result):
    pose = synthetic_pose_result
    phases = segment_phases(pose)
    _turn(pose, phases, shoulder=5, hip=6)
    top = phases.top_frame
    # 竖屏中这两帧的真实方向变化约为 3°，未校正时只有 1.5°。
    _set_line(pose.keypoints[top + 1 : top + 3], *SHOULDERS, 1.5)
    pose.visibility[top + 3 :, LANDMARK_RIGHT_SHOULDER] = 0
    assert _measure(pose, phases, aspect=0.5) == (-5.0, 0.9)
    assert _measure(pose, phases, aspect=1.0) == (-1.0, 0.0)


@pytest.mark.parametrize("fps", [0, -30, np.nan, np.inf])
def test_invalid_rate_cannot_create_a_timing_measurement(synthetic_pose_result, fps):
    pose = synthetic_pose_result
    phases = segment_phases(pose)
    _turn(pose, phases)
    phases.fps = fps
    assert _measure(pose, phases) == (None, 0.0)
