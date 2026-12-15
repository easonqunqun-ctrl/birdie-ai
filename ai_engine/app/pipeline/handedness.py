"""V2 全挥杆的前导侧取点与选中杆手别校正。"""

from __future__ import annotations

from dataclasses import replace

import numpy as np

from app.pipeline.phases import PhaseSegmentResult
from app.pipeline.pose import (
    LANDMARK_LEFT_ANKLE,
    LANDMARK_LEFT_ELBOW,
    LANDMARK_LEFT_HIP,
    LANDMARK_LEFT_KNEE,
    LANDMARK_LEFT_SHOULDER,
    LANDMARK_LEFT_WRIST,
    LANDMARK_RIGHT_ANKLE,
    LANDMARK_RIGHT_ELBOW,
    LANDMARK_RIGHT_HIP,
    LANDMARK_RIGHT_KNEE,
    LANDMARK_RIGHT_SHOULDER,
    LANDMARK_RIGHT_WRIST,
    MIN_PER_FRAME_CONFIDENCE,
    PoseResult,
)


def lead_arm_indices(phases: PhaseSegmentResult) -> tuple[int, int, int]:
    """前导侧肩、肘、腕，几何读数和可见度共用。"""
    if phases.lead_wrist_idx == LANDMARK_LEFT_WRIST:
        return LANDMARK_LEFT_SHOULDER, LANDMARK_LEFT_ELBOW, LANDMARK_LEFT_WRIST
    return LANDMARK_RIGHT_SHOULDER, LANDMARK_RIGHT_ELBOW, LANDMARK_RIGHT_WRIST


def lead_leg_indices(phases: PhaseSegmentResult) -> tuple[int, int, int]:
    """前导侧髋、膝、踝。"""
    if phases.lead_wrist_idx == LANDMARK_LEFT_WRIST:
        return LANDMARK_LEFT_HIP, LANDMARK_LEFT_KNEE, LANDMARK_LEFT_ANKLE
    return LANDMARK_RIGHT_HIP, LANDMARK_RIGHT_KNEE, LANDMARK_RIGHT_ANKLE


def _enough_frames(mask: np.ndarray) -> bool:
    return bool(mask.sum() >= 3 and mask.mean() >= 0.6)


def refine_handedness(
    pose: PoseResult, phases: PhaseSegmentResult, *, camera_angle: str | None
) -> PhaseSegmentResult:
    """仅用正面选中杆校正前导侧，保留既有分段和击球时刻。

    上杆时双手向后侧移动。以准备位从右肩到左肩的有向肩宽为单位，
    镜像、水平补边和缩放均不改变相对方向。沿用原判断处理遮挡与冲突。
    """
    setup = phases.phases.get("setup")
    if camera_angle != "face_on" or setup is None:
        return phases
    start, top = phases.swing_start, phases.top_frame
    if not 0 <= setup.start_frame <= setup.end_frame < start < top < pose.num_frames:
        return phases

    # 仅截取该杆准备位至顶点，后半程上杆能避开起杆前的小幅晃动。
    window = slice(setup.start_frame, top + 1)
    address = slice(0, setup.end_frame - setup.start_frame + 1)
    raised = slice((start + top) // 2 - setup.start_frame, None)
    xy = pose.keypoints[window, :, :2]
    visibility = pose.visibility[window]
    seen = (
        pose.valid_mask[window, None]
        & np.isfinite(visibility)
        & (visibility >= MIN_PER_FRAME_CONFIDENCE)
        & np.isfinite(xy).all(axis=2)
        & (xy != 0).any(axis=2)
    )
    x = xy[:, :, 0]
    hips_seen = seen[:, LANDMARK_LEFT_HIP] & seen[:, LANDMARK_RIGHT_HIP]
    hip_center = (x[:, LANDMARK_LEFT_HIP] + x[:, LANDMARK_RIGHT_HIP]) / 2
    shoulders = x[address, LANDMARK_LEFT_SHOULDER] - x[address, LANDMARK_RIGHT_SHOULDER]
    hips = x[address, LANDMARK_LEFT_HIP] - x[address, LANDMARK_RIGHT_HIP]
    aligned = (
        hips_seen[address]
        & seen[address, LANDMARK_LEFT_SHOULDER]
        & seen[address, LANDMARK_RIGHT_SHOULDER]
        & (shoulders * hips > 0)
    )
    if not _enough_frames(aligned):
        return phases
    width = float(np.median(shoulders[aligned]))
    if abs(width) < 1e-6 or np.mean(shoulders[aligned] * width > 0) < 0.8:
        return phases

    directions = set()
    for wrist in (LANDMARK_LEFT_WRIST, LANDMARK_RIGHT_WRIST):
        # 同一腕、相对髋中心比较，避免左右腕交替遮挡或镜头平移产生假位移。
        before = aligned & seen[address, wrist]
        after = hips_seen[raised] & seen[raised, wrist]
        if not (_enough_frames(before) and _enough_frames(after)):
            continue
        relative = x[:, wrist] - hip_center
        shift = (relative[raised][after] - np.median(relative[address][before])) / width
        # 至少七成有效帧向同一方向移动四分之一肩宽，且两腕证据不能冲突。
        if np.mean(shift <= -0.25) >= 0.7:
            directions.add("right")
        elif np.mean(shift >= 0.25) >= 0.7:
            directions.add("left")
        else:
            return phases

    if len(directions) != 1 or phases.handedness in directions:
        return phases
    right = "right" in directions
    return replace(
        phases,
        handedness="right" if right else "left",
        lead_wrist_idx=LANDMARK_LEFT_WRIST if right else LANDMARK_RIGHT_WRIST,
        lead_shoulder_idx=LANDMARK_LEFT_SHOULDER if right else LANDMARK_RIGHT_SHOULDER,
    )
