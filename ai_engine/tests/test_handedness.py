"""选中杆手别、前导侧测角及 V1 兼容性。"""

from dataclasses import replace

import numpy as np
import pytest

from app.pipeline.features import extract_features, geometry_keypoints
from app.pipeline.handedness import lead_arm_indices, lead_leg_indices, refine_handedness
from app.pipeline.multi_swing import segment_phases_with_multi_swing
from app.pipeline.phases import segment_phases
from app.pipeline.pose import (
    LANDMARK_LEFT_HIP,
    LANDMARK_LEFT_SHOULDER,
    LANDMARK_LEFT_WRIST,
    LANDMARK_RIGHT_ANKLE,
    LANDMARK_RIGHT_HIP,
    LANDMARK_RIGHT_SHOULDER,
    LANDMARK_RIGHT_WRIST,
)
from tests.test_swing_event_order import _capture


def _swap_sides(pose, start=0):
    # MediaPipe 肩到脚趾的解剖点成对排列。左右互换时可见度随同交换。
    pairs = np.arange(11, 33).reshape(-1, 2)[:, ::-1].ravel()
    pose.keypoints[start:, 11:] = pose.keypoints[start:, pairs]
    pose.visibility[start:, 11:] = pose.visibility[start:, pairs]


@pytest.mark.parametrize("mirror", [False, True])
@pytest.mark.parametrize("swap", [False, True])
@pytest.mark.parametrize("scale", [1.0, 0.3])
def test_signed_shoulder_width_preserves_direction_across_framing(mirror, swap, scale):
    pose, _ = _capture(30, (0.0,))
    phases = segment_phases(pose)
    # 准备位左肩在画面左侧，双手向左肩一侧上杆，前导臂为右臂。
    if swap:
        _swap_sides(pose)
        phases = replace(phases, handedness="left", lead_wrist_idx=16, lead_shoulder_idx=12)
    else:
        phases = replace(phases, handedness="right", lead_wrist_idx=15, lead_shoulder_idx=11)
    x = pose.keypoints[:, :, 0]
    x[:] = 0.5 + (x - 0.5) * (-scale if mirror else scale)
    # 模拟镜头跟随，整个人在画面中的横移大于手腕相对身体的位移。
    x += np.linspace(0, 0.2, pose.num_frames)[:, None]
    corrected = refine_handedness(pose, phases, camera_angle="face_on")
    assert corrected.handedness == ("right" if swap else "left")
    assert lead_arm_indices(corrected) == ((11, 13, 15) if swap else (12, 14, 16))
    assert lead_leg_indices(corrected) == ((23, 25, 27) if swap else (24, 26, 28))
    assert corrected.lead_shoulder_idx == lead_arm_indices(corrected)[0]
    assert corrected.handedness != phases.handedness
    assert corrected.phases is phases.phases
    assert (corrected.top_frame, corrected.impact_frame) == (phases.top_frame, phases.impact_frame)


def test_opposite_swings_use_independent_setup_and_backswing():
    pose, events = _capture(30, (0.0, 0.9))
    _swap_sides(pose, start=events[0][1] + 45)
    for index, hand in enumerate(("left", "right")):
        phases, candidates, selected = segment_phases_with_multi_swing(pose, selected_swing_index=index)
        assert selected == index and len(candidates) == 2
        corrected = refine_handedness(pose, phases, camera_angle="face_on")
        assert corrected.handedness == hand
        assert corrected.top_frame == candidates[index].top_frame


@pytest.mark.parametrize("camera", ["down_the_line", "oblique", None])
def test_non_frontal_or_unknown_view_preserves_segmentation(camera):
    pose, _ = _capture(30, (0.0,))
    phases = segment_phases(pose)
    assert refine_handedness(pose, phases, camera_angle=camera) is phases


def test_one_continuously_visible_wrist_is_enough():
    pose, _ = _capture(30, (0.0,))
    phases = replace(segment_phases(pose), handedness="right", lead_wrist_idx=15, lead_shoulder_idx=11)
    pose.visibility[:, LANDMARK_RIGHT_WRIST] = 0.1
    pose.keypoints[:, LANDMARK_RIGHT_WRIST, 0] = np.linspace(0, 1, pose.num_frames)
    assert refine_handedness(pose, phases, camera_angle="face_on").handedness == "left"


@pytest.mark.parametrize("reason", [
    "missing_shoulder", "invalid", "different_wrists", "conflict", "no_shift", "reversed_hips", "nan", "short",
])
def test_uncertain_evidence_does_not_override_original_side(reason):
    pose, _ = _capture(30, (0.0,))
    phases = replace(segment_phases(pose), handedness="right", lead_wrist_idx=15, lead_shoulder_idx=11)
    x = pose.keypoints[:, :, 0]
    start = phases.swing_start
    if reason == "missing_shoulder":
        pose.visibility[:start, LANDMARK_LEFT_SHOULDER] = 0.1
    elif reason == "invalid":
        pose.valid_mask[start : phases.top_frame - 1] = False
    elif reason == "different_wrists":
        pose.visibility[:start, LANDMARK_LEFT_WRIST] = 0.1
        pose.visibility[start:, LANDMARK_RIGHT_WRIST] = 0.1
    elif reason == "conflict":
        x[:, LANDMARK_RIGHT_WRIST] = 1 - x[:, LANDMARK_RIGHT_WRIST]
    elif reason == "no_shift":
        x[:, [LANDMARK_LEFT_WRIST, LANDMARK_RIGHT_WRIST]] = 0.5
    elif reason == "reversed_hips":
        x[:start, [LANDMARK_LEFT_HIP, LANDMARK_RIGHT_HIP]] = x[:start, [LANDMARK_RIGHT_HIP, LANDMARK_LEFT_HIP]]
    elif reason == "nan":
        x[:start, LANDMARK_RIGHT_SHOULDER] = np.nan
    elif reason == "short":
        phases = replace(phases, top_frame=start + 1)
    assert refine_handedness(pose, phases, camera_angle="face_on") is phases


def test_v2_measures_matching_lead_arm_and_knee_while_v1_keeps_left(synthetic_pose_result):
    pose = synthetic_pose_result
    phases = segment_phases(pose)
    kp = pose.keypoints
    kp[:, LANDMARK_RIGHT_ANKLE, 0] += 0.12
    legacy = extract_features(kp, phases)
    _swap_sides(pose)
    kp[:, :, 0] = 1 - kp[:, :, 0]
    mirrored = replace(phases, handedness="left", lead_wrist_idx=16, lead_shoulder_idx=12)
    old = extract_features(kp, mirrored)
    new = extract_features(kp, mirrored, geometry=geometry_keypoints(kp, 1.0))
    for name in ("left_arm_straightness", "knee_flexion_setup"):
        assert old[name] != pytest.approx(legacy[name])
        assert new[name] == pytest.approx(legacy[name])
