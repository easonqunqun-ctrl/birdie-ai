"""W6-T2：特征抽取单测。"""

from __future__ import annotations

import math

import numpy as np
import pytest

from app.pipeline.constants import FEATURES
from app.pipeline.features import extract_features
from app.pipeline.phases import segment_phases
from app.pipeline.pose import (
    LANDMARK_LEFT_ELBOW,
    LANDMARK_LEFT_HIP,
    LANDMARK_LEFT_KNEE,
    LANDMARK_LEFT_SHOULDER,
    LANDMARK_LEFT_WRIST,
    LANDMARK_RIGHT_HIP,
    LANDMARK_RIGHT_SHOULDER,
)


def test_all_15_features_returned(synthetic_pose_result) -> None:
    """`extract_features` 必须返回恰好 15 个键（跟 constants.FEATURES 对齐），
    每个值都是有限 float。"""
    phases = segment_phases(synthetic_pose_result)
    feats = extract_features(synthetic_pose_result.keypoints, phases)

    expected = {f["name"] for f in FEATURES}
    assert set(feats.keys()) == expected
    for name, value in feats.items():
        assert isinstance(value, float), f"{name} 不是 float：{type(value)}"
        assert math.isfinite(value), f"{name} 非有限值：{value}"


def test_features_roughly_in_range_for_ideal_swing(synthetic_pose_result) -> None:
    """理想合成挥杆的关键特征应落在 ideal_min/max 附近（或至少在容忍 3 倍范围内）。

    这里不追求严格的数值符合（合成是粗糙的 2D 棒人模型，不可能跟真人完全一致），
    但至少"脊柱前倾角""膝弯角""左臂伸直度"这些单帧几何量应该接近 ideal 区间。
    """
    phases = segment_phases(synthetic_pose_result)
    feats = extract_features(synthetic_pose_result.keypoints, phases)

    # spine_angle_setup：合成是 face-on 视角、肩/髋中点同 x，理论脊柱角接近 0°。
    # 真实 down-the-line 视角才会出现前倾角；这里只要求在合理区间即可（不作为诊断关键）。
    assert 0.0 <= feats["spine_angle_setup"] <= 45.0

    # knee_flexion_setup：髋 (0.47, 0.58)-膝 (0.47, 0.73)-踝 (0.47, 0.90)，三点共线 → 180°
    assert feats["knee_flexion_setup"] > 160.0

    # left_arm_straightness @ top：shoulder(0.48,0.45)-elbow(0.42,0.25)-wrist(0.40,0.10)
    # 几乎成直线，夹角接近 180°
    assert feats["left_arm_straightness"] > 150.0

    # top_wrist_position @ top：lead=left wrist(0.40, 0.10)；nose(0.50, 0.25)
    # (nose.y - wrist.y) / 0.5 = 0.15 / 0.5 = 0.30 → 在 [0.1, 0.4] ideal
    assert 0.1 <= feats["top_wrist_position"] <= 0.5

    # head_lateral_shift：合成里 nose.x 始终 0.50，无位移
    assert feats["head_lateral_shift"] < 0.02

    # tempo_ratio：backswing = top - swing_start；downswing = impact - top
    # 约 (45-10)/(65-45) = 1.75；在 2.5-3.5 区间外，但 > 0 合理
    assert feats["tempo_ratio"] > 0.5


def test_zero_padded_frames_do_not_create_features(synthetic_pose_result) -> None:
    phases = segment_phases(synthetic_pose_result)
    keypoints = synthetic_pose_result.keypoints
    assert extract_features(np.zeros_like(keypoints), phases) == {}
    assert extract_features(np.full_like(keypoints, np.nan), phases) == {}

    # 漏检一帧不会把头部位移拉大。收杆只剩一个采样点时不评价平衡。
    keypoints[phases.swing_start + 1] = 0
    keypoints[-9:] = 0
    feats = extract_features(keypoints, phases)
    assert feats["head_lateral_shift"] == 0.0
    assert "finish_balance" not in feats


def _set_line(frames: np.ndarray, a: int, b: int, angle: float) -> None:
    rad = math.radians(angle)
    frames[..., a, :2] = [0.5, 0.5]
    frames[..., b, :2] = [0.5 + 0.1 * math.cos(rad), 0.5 + 0.1 * math.sin(rad)]


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("hip, shoulder", [(2, 5), (5, 2), (4, 4)])
def test_sequence_uses_first_real_turn_across_angle_wrap(
    synthetic_pose_result, sign, hip, shoulder
) -> None:
    phases = segment_phases(synthetic_pose_result)
    kp = synthetic_pose_result.keypoints
    top = phases.top_frame
    for a, b, start in [
        (LANDMARK_LEFT_HIP, LANDMARK_RIGHT_HIP, hip),
        (LANDMARK_LEFT_SHOULDER, LANDMARK_RIGHT_SHOULDER, shoulder),
    ]:
        _set_line(kp[top], a, b, sign * 179.5)
        # 经过 ±180° 仅变化 1°，小于启动阈值。
        _set_line(kp[top + 1 : top + start], a, b, -sign * 179.5)
        _set_line(kp[top + start :], a, b, -sign * 172.0)
    feats = extract_features(kp, phases)
    assert feats["downswing_sequence"] == shoulder - hip


@pytest.mark.parametrize("sign", [-1, 1])
def test_release_timing_and_angle_use_short_arc(synthetic_pose_result, sign) -> None:
    phases = segment_phases(synthetic_pose_result)
    kp = synthetic_pose_result.keypoints
    top = phases.top_frame
    arm = (LANDMARK_LEFT_ELBOW, LANDMARK_LEFT_WRIST)
    _set_line(kp[top], *arm, sign * 179)
    _set_line(kp[top + 1 : top + 4], *arm, -sign * 178)
    _set_line(kp[top + 4 :], *arm, -sign * 161)
    feats = extract_features(kp, phases)
    assert feats["wrist_release_angle"] == pytest.approx(20.0, abs=1e-4)
    assert feats["wrist_release_timing"] == pytest.approx(4 / (phases.impact_frame - top))


def test_missing_motion_does_not_invent_ideal_timing(synthetic_pose_result) -> None:
    phases = segment_phases(synthetic_pose_result)
    kp = synthetic_pose_result.keypoints
    # 髋部仍然有变化，但没有观察到肩部启动和释放时机。
    for a, b in [
        (LANDMARK_LEFT_SHOULDER, LANDMARK_RIGHT_SHOULDER),
        (LANDMARK_LEFT_ELBOW, LANDMARK_LEFT_WRIST),
    ]:
        _set_line(kp[phases.top_frame :], a, b, 30)
    feats = extract_features(kp, phases)
    assert "downswing_sequence" not in feats
    assert "wrist_release_timing" not in feats
    assert feats["wrist_release_angle"] == 0.0
    assert feats["head_lateral_shift"] == 0.0
    assert feats["finish_balance"] == 0.0


def test_degenerate_geometry_only_removes_dependent_readings(synthetic_pose_result) -> None:
    phases = segment_phases(synthetic_pose_result)
    kp = synthetic_pose_result.keypoints
    setup = kp[phases.phases["setup"].key_frame]
    setup[LANDMARK_LEFT_KNEE] = setup[LANDMARK_LEFT_HIP]
    setup[LANDMARK_LEFT_SHOULDER] = setup[LANDMARK_LEFT_HIP]
    setup[LANDMARK_RIGHT_SHOULDER] = setup[LANDMARK_RIGHT_HIP]
    top = kp[phases.top_frame]
    top[LANDMARK_LEFT_ELBOW] = top[LANDMARK_LEFT_WRIST]
    top[LANDMARK_RIGHT_HIP] = top[LANDMARK_LEFT_HIP]
    feats = extract_features(kp, phases)
    assert {
        "spine_angle_setup", "spine_angle_impact_delta", "knee_flexion_setup",
        "left_arm_straightness", "hip_rotation_top", "x_factor", "downswing_sequence",
        "wrist_release_timing", "wrist_release_angle",
    }.isdisjoint(feats)
    assert feats["top_wrist_position"] == pytest.approx(0.30)
    assert "shoulder_rotation_top" in feats


def test_short_windows_do_not_invent_measurements(synthetic_pose_result) -> None:
    phases = segment_phases(synthetic_pose_result)
    phases.impact_frame = phases.top_frame
    phases.swing_end = phases.swing_start
    down = phases.phases["downswing"]
    down.end_frame = down.start_frame
    finish = phases.phases["follow_through"]
    finish.end_frame = finish.start_frame
    feats = extract_features(synthetic_pose_result.keypoints, phases)
    assert {
        "downswing_sequence", "wrist_release_angle", "wrist_release_timing",
        "head_lateral_shift", "tempo_ratio", "finish_balance",
    }.isdisjoint(feats)
    assert "spine_angle_setup" in feats
