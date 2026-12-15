"""P2-M7-13 · 多挥识别 + 试挥判别单测。"""

from __future__ import annotations

import numpy as np
import pytest

from app.errors import MultiSwingOverflowError, NoSwingError
from app.pipeline.pose import (
    LANDMARK_LEFT_SHOULDER,
    LANDMARK_LEFT_WRIST,
    LANDMARK_RIGHT_SHOULDER,
    LANDMARK_RIGHT_WRIST,
    PoseResult,
)
from app.pipeline.multi_swing import (
    MAX_SWING_CANDIDATES,
    MIN_INTER_SWING_IDLE_FRAMES,
    SwingCandidate,
    default_swing_index,
    detect_swing_candidates,
    find_swing_windows,
    merge_intr_swing_split_windows,
    resolve_swing_selection,
    segment_phases_with_multi_swing,
)
from app.pipeline.phases import MIN_MOTION_SPEED, MIN_SWING_FRAMES, SWING_END_IDLE_FRAMES
from app.pipeline.pose_denoise import denoise_pose_result

_FPS = 30.0


def _fill_static_body(kp: np.ndarray) -> None:
    kp[:, :, 2] = 1.0
    kp[:, LANDMARK_LEFT_SHOULDER, :2] = (0.45, 0.40)
    kp[:, LANDMARK_RIGHT_SHOULDER, :2] = (0.55, 0.40)
    kp[:, LANDMARK_RIGHT_WRIST, :2] = (0.52, 0.55)


def _paint_swing_segment(
    kp: np.ndarray,
    start: int,
    end: int,
    *,
    step: float,
    lead: int = LANDMARK_LEFT_WRIST,
) -> None:
    """逐帧固定步长位移，保证连续活跃帧数 ≥ MIN_SWING_FRAMES。"""
    rest = np.array([0.48, 0.58], dtype=np.float32)
    length = end - start
    top = start + length // 3
    impact = start + (2 * length) // 3
    settle = end - 3

    pos = rest.copy()
    kp[start, lead, :2] = pos
    for i in range(start + 1, end + 1):
        if i > settle:
            kp[i, lead, :2] = rest
            continue
        if i <= top:
            delta = np.array([-step * 0.72, -step * 0.72], dtype=np.float32)
        elif i <= impact:
            delta = np.array([step * 0.88, step * 0.88], dtype=np.float32)
        else:
            delta = np.array([step * 0.35, step * 0.30], dtype=np.float32)
        pos = pos + delta
        kp[i, lead, :2] = pos


def _make_multi_swing_pose(n: int = 200) -> PoseResult:
    kp = np.zeros((n, 33, 3), dtype=np.float32)
    _fill_static_body(kp)
    kp[:, LANDMARK_LEFT_WRIST, :2] = (0.48, 0.58)
    _paint_swing_segment(kp, 15, 50, step=0.012)
    kp[51:118, LANDMARK_LEFT_WRIST, :2] = (0.48, 0.58)
    _paint_swing_segment(kp, 118, 168, step=0.028)
    return PoseResult(
        keypoints=kp,
        visibility=np.ones((n, 33), dtype=np.float32),
        valid_mask=np.ones(n, dtype=bool),
        num_frames=n,
        fps=_FPS,
    )


def _speeds_three_swings() -> np.ndarray:
    n = 200
    speeds = np.zeros(n, dtype=np.float32)
    speeds[10:41] = 0.012
    speeds[70:101] = 0.011
    speeds[130:171] = 0.025
    speeds[155] = 0.04
    return speeds


def test_find_swing_windows_finds_three() -> None:
    windows = find_swing_windows(
        _speeds_three_swings(),
        min_speed=MIN_MOTION_SPEED,
        min_frames=MIN_SWING_FRAMES,
        gap_frames=SWING_END_IDLE_FRAMES,
    )
    assert len(windows) == 3
    merged = merge_intr_swing_split_windows(windows)
    assert len(merged) == 3


def test_merge_top_of_swing_valley_false_split() -> None:
    """顶点速度低于阈值时不应把一次挥杆切成两段。"""
    n = 90
    speeds = np.zeros(n, dtype=np.float32)
    speeds[10:27] = 0.015
    speeds[27:39] = 0.002
    speeds[39:58] = 0.018
    speeds[58] = 0.025

    raw = find_swing_windows(speeds)
    assert len(raw) == 2
    merged = merge_intr_swing_split_windows(raw)
    assert merged == [(10, 58)]


def test_detect_single_swing_after_top_valley_merge() -> None:
    n = 90
    kp = np.zeros((n, 33, 3), dtype=np.float32)
    _fill_static_body(kp)
    kp[:, LANDMARK_LEFT_WRIST, :2] = (0.48, 0.58)
    _paint_swing_segment(kp, 10, 58, step=0.022)
    pose = PoseResult(
        keypoints=kp,
        visibility=np.ones((n, 33), dtype=np.float32),
        valid_mask=np.ones(n, dtype=bool),
        num_frames=n,
        fps=_FPS,
    )
    cands = detect_swing_candidates(pose)
    assert len(cands) == 1
    assert not cands[0].is_practice


def test_inter_swing_idle_threshold_between_split_and_multi() -> None:
    """真·两次挥杆 idle ≥ MIN_INTER_SWING_IDLE_FRAMES 时不合并。"""
    assert MIN_INTER_SWING_IDLE_FRAMES == 20
    windows = [(10, 40), (61, 90)]
    assert merge_intr_swing_split_windows(windows) == [(10, 40), (61, 90)]


def test_practice_swing_classified_by_low_peak() -> None:
    cands = detect_swing_candidates(_make_multi_swing_pose())
    assert len(cands) >= 2
    assert any(c.is_practice for c in cands)
    assert any(not c.is_practice for c in cands)
    assert not cands[default_swing_index(cands)].is_practice


def test_occluded_noise_is_discarded_before_merging_nearby_windows() -> None:
    pose = _make_multi_swing_pose()
    # 在正式挥杆前插入一段遮挡跳点，两窗间隔短于 20 帧，先合并就会提前起杆。
    pose.keypoints[:118, LANDMARK_LEFT_WRIST, :2] = (0.48, 0.58)
    _paint_swing_segment(pose.keypoints, 70, 105, step=0.022)
    pose.visibility[:118, LANDMARK_LEFT_WRIST] = 0.1
    phases, candidates, selected = segment_phases_with_multi_swing(pose, selected_swing_index=0)
    assert len(candidates) == 1 and selected == 0
    assert phases.swing_start == candidates[0].start_frame == 119
    assert not candidates[0].is_practice


def test_visible_other_wrist_supports_a_swing_even_if_lead_wrist_is_hidden() -> None:
    pose = _make_multi_swing_pose()
    pose.visibility[:, LANDMARK_LEFT_WRIST] = 0.1
    pose.keypoints[:, LANDMARK_RIGHT_WRIST, :2] = pose.keypoints[:, LANDMARK_LEFT_WRIST, :2] * 0.9
    candidates = detect_swing_candidates(pose)
    assert len(candidates) == 2
    assert candidates[0].is_practice and not candidates[1].is_practice


@pytest.mark.parametrize("noise", [(0.01, 0.01), (np.nan, 0.5), (np.inf, 0.3)])
def test_occluded_wrist_outside_swing_does_not_change_tracking_side(noise) -> None:
    pose = _make_multi_swing_pose()
    baseline = segment_phases_with_multi_swing(pose)
    pose.keypoints[3:8, LANDMARK_RIGHT_WRIST, :2] = noise
    pose.visibility[3:8, LANDMARK_RIGHT_WRIST] = 0.01
    assert segment_phases_with_multi_swing(pose) == baseline


def test_selected_swing_uses_its_own_visible_tracking_wrist() -> None:
    pose = _make_multi_swing_pose()
    # 前一杆的右腕运动范围略大，后一杆的左腕运动范围更大。
    right = pose.keypoints[:60, LANDMARK_RIGHT_WRIST, :2]
    left = pose.keypoints[:60, LANDMARK_LEFT_WRIST, :2]
    right[:] += 1.2 * (left - left[0])
    for selected, wrist in enumerate((LANDMARK_RIGHT_WRIST, LANDMARK_LEFT_WRIST)):
        phases, candidates, index = segment_phases_with_multi_swing(pose, selected_swing_index=selected)
        assert index == selected and len(candidates) == 2
        assert phases.lead_wrist_idx == wrist
        assert phases.top_frame == candidates[index].top_frame
        assert phases.impact_frame == candidates[index].impact_frame


@pytest.mark.parametrize(
    "case", ["hidden", "alternating", "two_speeds", "isolated_jumps", "invalid_frame", "nonfinite"]
)
def test_no_single_swing_fallback_for_unobserved_motion(case: str) -> None:
    pose = _make_multi_swing_pose()
    pose.keypoints[:, LANDMARK_RIGHT_WRIST] = pose.keypoints[:, LANDMARK_LEFT_WRIST]
    wrists = [LANDMARK_LEFT_WRIST, LANDMARK_RIGHT_WRIST]
    pose.visibility[:, wrists] = 0.1
    if case == "alternating":
        # 帧帧可见一只手，但从未有同一只手连续可见。
        pose.visibility[::2, LANDMARK_LEFT_WRIST] = 0.9
        pose.visibility[1::2, LANDMARK_RIGHT_WRIST] = 0.9
    elif case == "two_speeds":
        pose.visibility[15:18, wrists] = 0.9
    elif case == "isolated_jumps":
        # 全片可见位移达到四次，但两个孤立窗口都只有两次，不足以判定挥杆。
        pose.visibility[15:18, wrists] = 0.9
        pose.visibility[118:121, wrists] = 0.9
    elif case == "invalid_frame":
        pose.visibility[15:19, wrists] = 0.9
        pose.valid_mask[16] = False
    elif case == "nonfinite":
        pose.visibility[15:19, LANDMARK_RIGHT_WRIST] = 0.9
        pose.keypoints[16, LANDMARK_RIGHT_WRIST, 0] = np.inf
    assert not detect_swing_candidates(pose)
    with pytest.raises(NoSwingError):
        segment_phases_with_multi_swing(pose)


def test_three_visible_speeds_allow_a_window_and_short_window_fallback() -> None:
    pose = _make_multi_swing_pose()
    pose.visibility[:, LANDMARK_LEFT_WRIST] = 0.1
    pose.visibility[15:19, LANDMARK_LEFT_WRIST] = 0.9
    # 仅有 4 帧可见时不能借用后面的遮挡跳点补足 0.6 秒。
    assert not detect_swing_candidates(pose)
    with pytest.raises(NoSwingError):
        segment_phases_with_multi_swing(pose)
    # 缺口两边分别有 3 次可见位移，合并后的窗口足够长。
    pose.visibility[34:38, LANDMARK_LEFT_WRIST] = 0.9
    assert len(detect_swing_candidates(pose)) == 1
    # 提高 fps 后两段均不足候选时长，仍可保留有运动证据的原单杆回退路径。
    pose.fps = 120
    phases, candidates, selected = segment_phases_with_multi_swing(pose)
    assert candidates == [] and selected == 0
    assert phases.swing_start < phases.top_frame < phases.impact_frame


@pytest.mark.parametrize("visibility", [0.01, 0.2, 0.49])
def test_hidden_jump_cannot_turn_practice_into_default_swing(visibility: float) -> None:
    pose = _make_multi_swing_pose()
    baseline = detect_swing_candidates(denoise_pose_result(pose, filter_occluded_positions=True))
    assert default_swing_index(baseline) == 1
    pose.visibility[38:43, LANDMARK_LEFT_WRIST] = visibility
    pose.keypoints[38:43, LANDMARK_LEFT_WRIST, :2] = 0.02
    observed = denoise_pose_result(pose, filter_occluded_positions=True)
    phases, candidates, selected = segment_phases_with_multi_swing(observed)
    assert candidates == detect_swing_candidates(observed)
    assert [c.is_practice for c in candidates] == [True, False]
    assert selected == 1
    assert candidates[0].speed_peak < candidates[1].speed_peak
    assert phases.swing_start == baseline[1].start_frame


def test_short_noise_cannot_set_the_practice_speed_threshold() -> None:
    pose = _make_multi_swing_pose()
    pose.keypoints[74:79, LANDMARK_LEFT_WRIST, :2] = np.linspace((0.01, 0.01), (0.99, 0.99), 5)
    candidates = detect_swing_candidates(pose)
    assert [c.is_practice for c in candidates] == [True, False]


def test_short_noise_window_dropped() -> None:
    """近零时长噪声段不进入候选（避免 UI 出现 0:00–0:00 伪试挥）。"""
    from app.pipeline.multi_swing import filter_short_candidates

    cands = [
        SwingCandidate(0, 8, True, 0.5, 0.01, 4, 6),  # ~0.27s @30fps
        SwingCandidate(40, 100, False, 0.9, 0.05, 70, 85),
    ]
    kept = filter_short_candidates(cands, 30.0)
    assert len(kept) == 1
    assert kept[0].start_frame == 40


def test_default_swing_index_picks_first_non_practice() -> None:
    cands = [
        SwingCandidate(0, 30, True, 0.8, 0.01, 15, 25),
        SwingCandidate(50, 80, True, 0.75, 0.01, 65, 75),
        SwingCandidate(100, 140, False, 0.92, 0.03, 120, 130),
    ]
    assert default_swing_index(cands) == 2


def test_resolve_raises_50122_when_over_5() -> None:
    cands = [
        SwingCandidate(i * 30, i * 30 + 20, False, 0.9, 0.02, i * 30 + 10, i * 30 + 15)
        for i in range(MAX_SWING_CANDIDATES + 1)
    ]
    with pytest.raises(MultiSwingOverflowError):
        resolve_swing_selection(cands, None)


def test_segment_phases_with_multi_swing_end_to_end() -> None:
    phases, cands, idx = segment_phases_with_multi_swing(_make_multi_swing_pose())
    assert phases.impact_frame > phases.top_frame
    assert len(cands) >= 2
    assert not cands[idx].is_practice


def test_single_swing_still_segments() -> None:
    n = 60
    kp = np.zeros((n, 33, 3), dtype=np.float32)
    _fill_static_body(kp)
    kp[:, LANDMARK_LEFT_WRIST, :2] = (0.48, 0.58)
    _paint_swing_segment(kp, 8, 48, step=0.022)
    pose = PoseResult(
        keypoints=kp,
        visibility=np.ones((n, 33), dtype=np.float32),
        valid_mask=np.ones(n, dtype=bool),
        num_frames=n,
        fps=_FPS,
    )
    phases, cands, idx = segment_phases_with_multi_swing(pose)
    assert phases.swing_end >= phases.swing_start
    assert idx == 0
