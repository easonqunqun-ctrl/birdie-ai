"""正面挥杆中，用 MediaPipe 世界坐标估算肩、髋在水平面上的转角。"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from app.pipeline.phases import PhaseSegmentResult, sustained_top_window
from app.pipeline.pose import (
    LANDMARK_LEFT_HIP,
    LANDMARK_LEFT_SHOULDER,
    LANDMARK_RIGHT_HIP,
    LANDMARK_RIGHT_SHOULDER,
    NUM_LANDMARKS,
    PoseResult,
)
from app.pipeline.pose_refine import BONE_LENGTH_DEVIATION_RATIO, VISIBILITY_INVALID

_POINTS = (LANDMARK_LEFT_SHOULDER, LANDMARK_RIGHT_SHOULDER, LANDMARK_LEFT_HIP, LANDMARK_RIGHT_HIP)
_TOP_SECONDS = 0.16
_MIN_FRAMES = 3
_MAX_DEVIATION_DEG = 15.0


@dataclass(frozen=True)
class _Window:
    heading: np.ndarray  # 肩、髋方位角，单位为度
    lengths: np.ndarray
    coverage: float
    visibility: float


def _signed_delta(angle: np.ndarray, reference: np.ndarray) -> np.ndarray:
    return (angle - reference + 180.0) % 360.0 - 180.0


def _measure_window(
    pose: PoseResult,
    frames: slice,
    setup_lengths: np.ndarray | None = None,
) -> _Window | None:
    """两条轴共用有效帧，避免把不同时刻的肩转和髋转拼成 X-Factor。"""
    assert pose.world_keypoints is not None
    points = pose.world_keypoints[frames, _POINTS].astype(np.float64)
    vis = pose.visibility[frames, _POINTS]
    valid = (
        pose.valid_mask[frames]
        & np.isfinite(points).all(axis=(1, 2))
        & ((vis >= VISIBILITY_INVALID) & (vis <= 1.0)).all(axis=1)
    )
    required = max(_MIN_FRAMES, len(points) // 2 + 1)
    axes = points[valid, ::2] - points[valid, 1::2]
    lengths = np.linalg.norm(axes, axis=2)
    # 近乎竖直的轴在水平面没有可靠方向。保留站位和顶点均可测的帧。
    horizontal = np.hypot(axes[..., 0], axes[..., 2])
    usable = ((lengths > 1e-5) & (horizontal >= 0.5 * lengths)).all(axis=1)
    if usable.sum() < required:
        return None
    if setup_lengths is None:
        setup_lengths = np.median(lengths[usable], axis=0)
    usable &= (np.abs(lengths / setup_lengths - 1.0) <= BONE_LENGTH_DEVIATION_RATIO).all(axis=1)
    if usable.sum() < required:
        return None

    # 以中位向量为圆周参考，镜像、左右标记对换和跨 ±180° 都不影响相对转角。
    axes = axes[usable]
    center = np.median(axes, axis=0)
    reference = np.degrees(np.arctan2(center[:, 2], center[:, 0]))
    angles = np.degrees(np.arctan2(axes[..., 2], axes[..., 0]))
    angles = reference + _signed_delta(angles, reference)
    error = np.abs(angles - np.median(angles, axis=0))
    stable = (error <= _MAX_DEVIATION_DEG).all(axis=1)
    if stable.sum() < required:
        return None
    weakest = vis[valid][usable][stable].min(axis=1)
    return _Window(
        heading=np.median(angles[stable], axis=0),
        lengths=np.median(lengths[usable][stable], axis=0),
        coverage=float(stable.sum() / len(valid)),
        visibility=float(np.median(weakest)),
    )


def measure_world_turn(
    pose: PoseResult,
    phases: PhaseSegmentResult,
    *,
    base_confidence: float,
) -> tuple[float, float, float] | None:
    """返回肩、髋相对站位的转角和置信度。仅接受世界坐标通道。"""
    world = pose.world_keypoints
    n = pose.num_frames
    setup = phases.phases["setup"]
    top = phases.top_frame
    if (
        world is None
        or world.shape != (n, NUM_LANDMARKS, 3)
        or pose.visibility.shape != (n, NUM_LANDMARKS)
        or pose.valid_mask.shape != (n,)
        or not np.isfinite(pose.fps)
        or pose.fps <= 0
        or not (0 <= setup.start_frame <= setup.end_frame <= phases.swing_start < top < n)
        or top >= phases.impact_frame
    ):
        return None
    baseline = _measure_window(pose, slice(setup.start_frame, setup.end_frame + 1))
    if baseline is None:
        return None
    # 正面准备位的肩髋线应主要沿画面横轴，防止将侧拍误声明当作可测正面。
    if np.any(np.abs(np.cos(np.radians(baseline.heading))) <= np.sqrt(0.5)):
        return None
    # 长停顿以转入下杆前的末端为准，排除早期投影峰及下杆帧。
    count = max(_MIN_FRAMES, round(_TOP_SECONDS * pose.fps))
    start = max(phases.swing_start, setup.end_frame + 1, top - count + 1)
    window = sustained_top_window(pose, phases) or slice(start, top + 1)
    at_top = _measure_window(pose, window, baseline.lengths)
    if at_top is None:
        return None
    shoulder, hip = _signed_delta(at_top.heading, baseline.heading)
    if shoulder * hip < 0:
        return None
    # 取较差窗口的覆盖率降权，再以原始观测中最弱关节的可见度为上限。
    confidence = min(
        base_confidence * min(baseline.coverage, at_top.coverage),
        baseline.visibility,
        at_top.visibility,
    )
    return abs(float(shoulder)), abs(float(hip)), confidence
