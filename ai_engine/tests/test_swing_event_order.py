"""全挥杆分段回归。用已知转向时间的关键点轨迹检验候选和报告。"""

from __future__ import annotations

import numpy as np
import pytest

from app.pipeline.multi_swing import segment_phases_with_multi_swing
from app.pipeline.phases import segment_phases
from app.pipeline.pose import (
    LANDMARK_LEFT_HIP,
    LANDMARK_LEFT_SHOULDER,
    LANDMARK_LEFT_WRIST,
    LANDMARK_NOSE,
    LANDMARK_RIGHT_HIP,
    LANDMARK_RIGHT_SHOULDER,
    LANDMARK_RIGHT_WRIST,
    NUM_LANDMARKS,
    PoseResult,
)
from app.pipeline.pose_denoise import denoise_pose_result


def _posture(wrist_x: float, wrist_y: float, turn: float) -> np.ndarray:
    """正面机位，双腕一起移动，肩、髋从准备位向两侧转动。"""
    frame = np.zeros((NUM_LANDMARKS, 3), dtype=np.float32)
    frame[LANDMARK_NOSE, :2] = (0.50, 0.23)
    frame[LANDMARK_LEFT_WRIST, :2] = (wrist_x - 0.012, wrist_y)
    frame[LANDMARK_RIGHT_WRIST, :2] = (wrist_x + 0.012, wrist_y + 0.012)
    frame[LANDMARK_LEFT_SHOULDER, :2] = (0.42 + 0.04 * abs(turn), 0.35 + 0.06 * turn)
    frame[LANDMARK_RIGHT_SHOULDER, :2] = (0.58 - 0.04 * abs(turn), 0.35 - 0.06 * turn)
    frame[LANDMARK_LEFT_HIP, :2] = (0.45, 0.55 + 0.02 * turn)
    frame[LANDMARK_RIGHT_HIP, :2] = (0.55, 0.55 - 0.02 * turn)
    return frame


def _capture(fps: int, pauses: tuple[float, ...]) -> tuple[PoseResult, list[tuple[int, int]]]:
    """每杆从相同准备位出发，先上杆、下杆到原高度，再收杆至高于上杆顶点。"""
    address = _posture(0.49, 0.62, 0.0)
    top = _posture(0.29, 0.17, 1.0)
    impact = _posture(0.51, 0.63, -0.15)
    finish = _posture(0.69, 0.10, -0.9)
    frames = [address] * round(0.5 * fps)
    events = []

    def move_to(target: np.ndarray, seconds: float, *, accelerate: bool = False) -> None:
        origin = frames[-1]
        count = round(seconds * fps)
        for i in range(1, count + 1):
            t = i / count
            if accelerate:
                t *= 0.6 + 0.4 * t
            frames.append(origin + t * (target - origin))

    for i, pause in enumerate(pauses):
        if i:
            # 放低双手，重新站定后起杆。此处和顶点的静止时长相同。
            move_to(address, 0.4)
            frames.extend([address] * round(0.9 * fps))
        move_to(top, 0.8)
        frames.extend([top] * round(pause * fps))
        top_frame = len(frames) - 1
        move_to(impact, 0.3, accelerate=True)
        events.append((top_frame, len(frames) - 1))
        move_to(finish, 0.7)
        frames.extend([finish] * round(0.5 * fps))

    pose = PoseResult(
        keypoints=np.stack(frames),
        visibility=np.full((len(frames), NUM_LANDMARKS), 0.95, dtype=np.float32),
        valid_mask=np.ones(len(frames), dtype=bool),
        num_frames=len(frames),
        fps=float(fps),
    )
    return pose, events


def _check_events(pose: PoseResult, expected: list[tuple[int, int]], selected: int = 0) -> None:
    phases, candidates, idx = segment_phases_with_multi_swing(pose, selected_swing_index=selected)
    assert len(candidates) == len(expected)
    assert idx == selected
    # 容忍约 67ms 的平滑偏差。顶点须在停顿结束处，击球须在低点附近。
    tolerance = round(pose.fps / 15)
    for candidate, (top, impact) in zip(candidates, expected, strict=True):
        assert abs(candidate.top_frame - top) <= tolerance
        assert abs(candidate.impact_frame - impact) <= tolerance
        assert candidate.start_frame < candidate.top_frame < candidate.impact_frame < candidate.end_frame

    candidate = candidates[selected]
    assert phases.top_frame == phases.phases["top"].key_frame == candidate.top_frame
    assert phases.impact_frame == phases.phases["impact"].key_frame == candidate.impact_frame
    assert phases.phases["downswing"].end_frame < phases.impact_frame
    assert phases.impact_frame < phases.phases["follow_through"].start_frame
    if len(expected) == 1:
        direct = segment_phases(pose)
        assert (direct.top_frame, direct.impact_frame) == (phases.top_frame, phases.impact_frame)


@pytest.mark.parametrize("fps", [30, 60])
@pytest.mark.parametrize("pause", [0.0, 0.9])
def test_higher_finish_does_not_replace_top(fps: int, pause: float) -> None:
    pose, events = _capture(fps, (pause,))
    _check_events(pose, events)


def test_pause_at_top_and_new_swing_from_address_are_distinct() -> None:
    pose, events = _capture(30, (0.0, 0.9))
    _check_events(pose, events, selected=0)
    _check_events(pose, events, selected=1)


def test_occluded_wrist_outlier_does_not_override_visible_wrist() -> None:
    pose, events = _capture(30, (0.0,))
    # 一侧遮挡使腕点跳到画面左上角，另一侧保持连续可见。
    pose.visibility[:, LANDMARK_LEFT_WRIST] = 0.05
    pose.keypoints[events[0][0] - 10, LANDMARK_LEFT_WRIST, :2] = (0.03, 0.02)
    _check_events(pose, events)


@pytest.mark.parametrize("first_visible", [LANDMARK_LEFT_WRIST, LANDMARK_RIGHT_WRIST])
def test_each_swing_can_have_a_different_visible_wrist(first_visible):
    pose, events = _capture(30, (0.0, 0.0))
    other = LANDMARK_RIGHT_WRIST if first_visible == LANDMARK_LEFT_WRIST else LANDMARK_LEFT_WRIST
    # 两杆之间已回到准备位。遮挡侧的坐标一直停在准备位。
    for frames, hidden in [(slice(None, 100), other), (slice(100, None), first_visible)]:
        pose.visibility[frames, hidden] = 0.01
        pose.keypoints[frames, hidden] = pose.keypoints[0, hidden]
    observed = denoise_pose_result(pose)
    for index, expected_wrist in enumerate((first_visible, other)):
        _check_events(observed, events, selected=index)
        phases, _, _ = segment_phases_with_multi_swing(observed, selected_swing_index=index)
        assert phases.lead_wrist_idx == expected_wrist


def test_short_part_before_occlusion_remains_in_backswing():
    pose, events = _capture(30, (0.0,))
    # 断点前只有 10 次可见位移，单独检查时达不到候选最短时长。
    pose.visibility[25:33, 15:17] = 0.01
    pose.keypoints[25:33, 15:17, :2] = 0.02
    _check_events(pose, events)
    phases, candidates, _ = segment_phases_with_multi_swing(pose)
    assert phases.swing_start == candidates[0].start_frame == 15


@pytest.mark.parametrize("duration", [1, 5])
def test_short_wrist_switch_during_top_hold_preserves_turn_and_impact(duration):
    pose, events = _capture(30, (0.9,))
    # 持顶时一腕短暂遮挡，另一腕高度略有偏差。不能提前判定转折或分成两杆。
    pose.visibility[46 - duration : 46, LANDMARK_LEFT_WRIST] = 0.01
    pose.keypoints[46 - duration : 46, LANDMARK_LEFT_WRIST, :2] = 0.02
    pose.keypoints[45, LANDMARK_RIGHT_WRIST, 1] += 0.075
    _check_events(pose, events)
