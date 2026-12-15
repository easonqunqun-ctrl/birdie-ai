"""V2 的动作读数要有对应时刻的可见证据。"""

from dataclasses import replace

import numpy as np
import pytest

from app.pipeline.feature_confidence_map import compute_feature_confidences
from app.pipeline.features import extract_features, feat_finish_balance
from app.pipeline.phases import segment_phases
from app.pipeline.pose import (
    LANDMARK_LEFT_ANKLE,
    LANDMARK_LEFT_HIP,
    LANDMARK_LEFT_SHOULDER,
    LANDMARK_LEFT_WRIST,
    LANDMARK_RIGHT_ANKLE,
    LANDMARK_RIGHT_HIP,
    LANDMARK_RIGHT_SHOULDER,
    LANDMARK_RIGHT_WRIST,
)
from app.pipeline.pose_denoise import denoise_pose_result
from app.pipeline.real_pipeline_v2 import _feature_phase_frames
from app.pipeline.score_trust import MIN_FEATURE_CONFIDENCE_TO_SCORE


@pytest.mark.parametrize("joint", [
    LANDMARK_LEFT_SHOULDER, LANDMARK_RIGHT_SHOULDER, LANDMARK_LEFT_HIP, LANDMARK_RIGHT_HIP,
])
@pytest.mark.parametrize("at_impact", [False, True])
def test_visible_neighbors_do_not_substitute_for_torso_anchor(synthetic_pose_result, joint, at_impact):
    pose = synthetic_pose_result
    phases = segment_phases(pose)
    anchor = phases.impact_frame if at_impact else phases.phases["setup"].key_frame
    pose.visibility[anchor, joint] = 0.1
    conf = compute_feature_confidences(pose, phases)
    assert conf["spine_angle_impact_delta"] < MIN_FEATURE_CONFIDENCE_TO_SCORE
    assert (conf["spine_angle_setup"] >= MIN_FEATURE_CONFIDENCE_TO_SCORE) == at_impact
    pose.visibility[anchor, joint] = 1.0
    pose.keypoints[anchor, joint, :2] = 0
    assert compute_feature_confidences(pose, phases)["spine_angle_impact_delta"] == 0.0


@pytest.mark.parametrize("joint", [LANDMARK_LEFT_ANKLE, LANDMARK_RIGHT_ANKLE, LANDMARK_LEFT_WRIST, LANDMARK_RIGHT_WRIST])
@pytest.mark.parametrize("bad_x", [0.02, np.nan])
def test_occluded_limb_is_excluded_before_smoothing(synthetic_pose_result, joint, bad_x):
    pose = synthetic_pose_result
    pose.visibility[15:19, joint] = 0.49
    control = denoise_pose_result(pose, filter_occluded_positions=True)
    pose.keypoints[15:19, joint, 0] = bad_x
    filtered = denoise_pose_result(pose, filter_occluded_positions=True)
    np.testing.assert_array_equal(filtered.keypoints, control.keypoints)
    assert not filtered.keypoints[15:19, joint, :2].any()
    assert not filtered.visibility[15:19, joint].any()


@pytest.mark.parametrize("fps", [30, 60])
def test_balance_reads_paired_ankles_for_one_third_second(synthetic_pose_result, fps):
    pose = synthetic_pose_result
    phases = replace(segment_phases(pose), fps=fps)
    kp = pose.keypoints
    width = fps // 3
    end = phases.phases["follow_through"].end_frame
    start = end - width + 1
    assert _feature_phase_frames("finish_balance", phases, len(kp)) == list(range(start, end + 1))
    kp[start : end + 1, LANDMARK_LEFT_ANKLE, 0] = np.repeat([0.45, 0.55], width // 2)
    kp[start : end + 1, LANDMARK_RIGHT_ANKLE, 0] = 0.6
    assert feat_finish_balance(kp, phases, require_visible_pair=True) == pytest.approx(0.025)
    # 缺测两端各 20%，仅另一只脚仍有坐标，不能与空坐标做差。
    missing = width // 5
    kp[start : start + missing, LANDMARK_LEFT_ANKLE, :2] = 0
    kp[end - missing + 1 : end + 1, LANDMARK_RIGHT_ANKLE, :2] = 0
    assert feat_finish_balance(kp, phases, require_visible_pair=True) == pytest.approx(0.025)
    kp[start + missing, LANDMARK_RIGHT_ANKLE, :2] = 0
    assert "finish_balance" not in extract_features(kp, phases, geometry=kp)
    assert "finish_balance" in extract_features(kp, phases)


def test_alternating_visible_ankles_cannot_prove_balance(synthetic_pose_result):
    pose = synthetic_pose_result
    phases = segment_phases(pose)
    pose.visibility[::2, LANDMARK_LEFT_ANKLE] = 0.01
    pose.visibility[1::2, LANDMARK_RIGHT_ANKLE] = 0.01
    filtered = denoise_pose_result(pose, filter_occluded_positions=True)
    kp = filtered.keypoints
    assert "finish_balance" not in extract_features(kp, phases, geometry=kp)
