"""V2 画幅校正、上杆横移窗口与 V1 兼容性。"""

import numpy as np
import pytest

from app.pipeline.feature_confidence_map import compute_feature_confidences
from app.pipeline.features import extract_features, geometry_keypoints
from app.pipeline.phases import segment_phases
from app.pipeline.pose import (
    LANDMARK_LEFT_ANKLE,
    LANDMARK_LEFT_ELBOW,
    LANDMARK_LEFT_HIP,
    LANDMARK_LEFT_SHOULDER,
    LANDMARK_LEFT_WRIST,
    LANDMARK_NOSE,
    LANDMARK_RIGHT_HIP,
    LANDMARK_RIGHT_SHOULDER,
)
from app.pipeline.pose_denoise import denoise_pose_result


@pytest.mark.parametrize("aspect", [9 / 16, 1.0, 16 / 9])
def test_same_pixel_pose_has_same_angles_across_aspects(synthetic_pose_result, aspect):
    phases = segment_phases(synthetic_pose_result)
    square = synthetic_pose_result.keypoints.astype(np.float64)
    setup = phases.phases["setup"].key_frame
    square[setup, [LANDMARK_LEFT_SHOULDER, LANDMARK_RIGHT_SHOULDER], 0] += 0.08
    square[setup, LANDMARK_LEFT_ANKLE, 0] += 0.05
    expected = extract_features(square, phases)

    # 增减画面两侧留白，不改变像素空间内的姿态。
    kp = square.copy()
    kp[..., 0] = (square[..., 0] - 0.5) / aspect + 0.5
    original = kp.copy()
    geometry = geometry_keypoints(kp, aspect)
    actual = extract_features(kp, phases, geometry=geometry)
    assert not np.shares_memory(geometry, kp)
    np.testing.assert_array_equal(kp, original)
    np.testing.assert_array_equal(geometry[..., 1:], kp[..., 1:])
    for name in (
        "spine_angle_setup", "knee_flexion_setup", "shoulder_rotation_top", "hip_rotation_top",
        "x_factor", "left_arm_straightness", "wrist_release_angle", "spine_angle_impact_delta",
    ):
        assert actual[name] == pytest.approx(expected[name])


def test_angle_thresholds_use_same_scale_as_joint_angles(synthetic_pose_result):
    phases = segment_phases(synthetic_pose_result)
    kp = synthetic_pose_result.keypoints
    top = phases.top_frame
    # 竖屏中前臂方向变化 11.3° → 21.8°，髋线变化 1.1° → 2.3°。
    for left, right, dy in (
        (LANDMARK_LEFT_ELBOW, LANDMARK_LEFT_WRIST, 0.02),
        (LANDMARK_LEFT_HIP, LANDMARK_RIGHT_HIP, 0.002),
        (LANDMARK_LEFT_SHOULDER, LANDMARK_RIGHT_SHOULDER, 0),
    ):
        kp[top:, left, :2] = [0.4, 0.5]
        kp[top:, right, :2] = [0.5, 0.5]
        kp[top + 1, right, 1] += dy
        kp[top + 2 :, right, 1] += 0.05

    old = extract_features(kp, phases)
    new = extract_features(kp, phases, geometry=geometry_keypoints(kp, 0.5))
    duration = phases.impact_frame - top
    assert old["wrist_release_timing"] == pytest.approx(2 / duration)
    assert new["wrist_release_timing"] == pytest.approx(1 / duration)
    assert old["downswing_sequence"] == 0
    assert new["downswing_sequence"] == 1


def test_position_features_keep_normalized_units_and_exclude_follow_through_from_sway(synthetic_pose_result):
    phases = segment_phases(synthetic_pose_result)
    kp = synthetic_pose_result.keypoints
    start = phases.phases["setup"].key_frame
    kp[start, LANDMARK_NOSE, 0] = 0.46
    kp[phases.top_frame, LANDMARK_NOSE, 0] = 0.56
    kp[phases.top_frame + 1 :, LANDMARK_NOSE, 0] = 0.80
    kp[-1, LANDMARK_LEFT_ANKLE, 0] += 0.04
    old = extract_features(kp, phases)
    new = extract_features(kp, phases, geometry=geometry_keypoints(kp, 0.5))
    assert old["head_lateral_shift"] == pytest.approx(0.30)
    assert new["head_lateral_shift"] == pytest.approx(0.10)
    assert old["finish_balance"] > 0
    for name in ("tempo_ratio", "top_wrist_position", "finish_height", "finish_balance"):
        assert new[name] == old[name]


def test_missing_nose_does_not_create_sway_or_fake_stability(synthetic_pose_result):
    phases = segment_phases(synthetic_pose_result)
    kp = synthetic_pose_result.keypoints
    start = phases.phases["setup"].key_frame
    kp[start : phases.top_frame, LANDMARK_NOSE] = 0
    kp[start + 1, LANDMARK_NOSE, 0] = np.nan
    assert "head_lateral_shift" not in extract_features(kp, phases, geometry=geometry_keypoints(kp, 1))
    kp[start, LANDMARK_NOSE, :2] = [0.54, 0.25]
    measured = extract_features(kp, phases, geometry=geometry_keypoints(kp, 1))
    assert measured["head_lateral_shift"] == pytest.approx(0.04)


def test_v2_head_shift_needs_two_observations_and_retains_full_confidence_window(synthetic_pose_result):
    pose = synthetic_pose_result
    phases = segment_phases(pose)
    start, top = phases.phases["setup"].key_frame, phases.top_frame
    pose.visibility[:, LANDMARK_NOSE] = 0.01
    pose.keypoints[:, LANDMARK_NOSE, 0] = 0.95
    pose.visibility[start, LANDMARK_NOSE] = 0.5
    pose.keypoints[start, LANDMARK_NOSE, 0] = 0.46
    filtered = denoise_pose_result(pose, filter_occluded_positions=True)
    kp = filtered.keypoints
    features = extract_features(kp, phases, geometry=geometry_keypoints(kp, 1))
    assert "head_lateral_shift" not in features
    assert "top_wrist_position" not in features

    pose.visibility[top, LANDMARK_NOSE] = 1
    pose.keypoints[top, LANDMARK_NOSE, 0] = 0.56
    filtered = denoise_pose_result(pose, filter_occluded_positions=True)
    kp = filtered.keypoints
    features = extract_features(kp, phases, geometry=geometry_keypoints(kp, 1))
    assert features["head_lateral_shift"] == pytest.approx(0.10)
    assert "top_wrist_position" in features
    assert compute_feature_confidences(filtered, phases, features)["head_lateral_shift"] < 0.1


@pytest.mark.parametrize("aspect", [0, -1, np.nan, np.inf])
def test_invalid_frame_aspect_is_rejected(synthetic_pose_result, aspect):
    with pytest.raises(ValueError, match="宽高比"):
        geometry_keypoints(synthetic_pose_result.keypoints, aspect)


def test_misaligned_geometry_is_rejected(synthetic_pose_result):
    phases = segment_phases(synthetic_pose_result)
    kp = synthetic_pose_result.keypoints
    with pytest.raises(ValueError, match="形状"):
        extract_features(kp, phases, geometry=kp[:-1])
