"""Pose 时域降噪单测。"""

from __future__ import annotations

import numpy as np
import pytest

from app.pipeline.pose import LANDMARK_NOSE
from app.pipeline.pose_denoise import denoise_pose_keypoints, denoise_pose_result


def test_denoise_smooths_spike() -> None:
    n, landmarks = 10, 3
    kp = np.zeros((n, landmarks, 3), dtype=np.float32)
    vis = np.ones((n, landmarks), dtype=np.float32) * 0.9
    kp[:, 0, 0] = 0.5
    kp[5, 0, 0] = 0.95  # 单帧尖峰
    out = denoise_pose_keypoints(kp, vis, window=5)
    # 以邻近帧稳定值为基准检查降噪，不能以尖峰本身为基准。
    assert abs(out[5, 0, 0] - 0.5) < abs(kp[5, 0, 0] - 0.5)
    assert 0.5 < out[5, 0, 0] < 0.95


def test_denoise_matches_weighted_window_with_invisible_points() -> None:
    rng = np.random.default_rng(42)
    kp = rng.random((20, 33, 3), dtype=np.float32)
    original = kp.copy()
    vis = rng.random((20, 33), dtype=np.float32)
    vis[:, 1] = 0
    vis[4:10, 8] = 0
    expected = kp.copy()
    for i in range(len(kp)):
        window = slice(max(0, i - 2), i + 3)
        for j in range(33):
            weights = vis[window, j]
            if weights.sum() >= 1e-6:
                expected[i, j, :2] = np.average(kp[window, j, :2], axis=0, weights=weights)
    actual = denoise_pose_keypoints(kp, vis)
    np.testing.assert_allclose(actual, expected, atol=1e-6)
    np.testing.assert_array_equal(kp, original)
    np.testing.assert_array_equal(actual[:, :, 2], kp[:, :, 2])
    np.testing.assert_array_equal(actual[:, 1], kp[:, 1])


@pytest.mark.parametrize("fault", ["occluded", "invalid", "zero", "nan", "infinite", "bad_visibility"])
def test_v2_missing_nose_neither_moves_neighbors_nor_fills_gaps(synthetic_pose_result, fault):
    pose = synthetic_pose_result
    nose = pose.keypoints[:, LANDMARK_NOSE, :2]
    nose[:] = (0.5, 0.25)
    frame = 25
    nose[frame] = (0.95, 0.75)
    if fault == "occluded":
        pose.visibility[frame, LANDMARK_NOSE] = 0.49
    elif fault == "invalid":
        pose.valid_mask[frame] = False
    elif fault == "zero":
        nose[frame] = 0
    elif fault == "nan":
        nose[frame, 0] = np.nan
    elif fault == "infinite":
        nose[frame, 1] = np.inf
    elif fault == "bad_visibility":
        pose.visibility[frame, LANDMARK_NOSE] = np.nan
    points, visibility = pose.keypoints.copy(), pose.visibility.copy()
    filtered = denoise_pose_result(pose, filter_occluded_positions=True)
    expected = nose.copy()
    expected[frame] = 0
    np.testing.assert_allclose(filtered.keypoints[:, LANDMARK_NOSE, :2], expected, atol=1e-6)
    assert filtered.visibility[frame, LANDMARK_NOSE] == 0
    np.testing.assert_array_equal(pose.keypoints, points)
    np.testing.assert_array_equal(pose.visibility, visibility)
    if fault == "occluded":
        legacy = denoise_pose_result(pose)
        assert legacy.keypoints[frame - 1, LANDMARK_NOSE, 0] > 0.5
        np.testing.assert_array_equal(filtered.keypoints[:, 1:], legacy.keypoints[:, 1:])


@pytest.mark.parametrize("window", [10, 20])
def test_even_time_window_keeps_center_and_half_weights_only_actual_endpoints(window):
    points = np.zeros((window + 1, 1, 3), dtype=np.float32)
    points[:, 0, 0] = np.arange(window + 1)
    points[[0, -1], 0, 1] = 1
    vis = np.ones((window + 1, 1), dtype=np.float32)
    result = denoise_pose_keypoints(points, vis, window=window)
    mid = window // 2
    assert result[mid, 0, 0] == pytest.approx(mid)
    assert result[mid, 0, 1] == pytest.approx(1 / window)
    assert result[0, 0, 1] == result[-1, 0, 1] == pytest.approx(1 / (mid + 0.5))
    np.testing.assert_array_equal(vis, 1)
