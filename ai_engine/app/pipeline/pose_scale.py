"""全挥杆的位移尺度。角度、机位、回放继续使用各自的原始坐标。"""

from __future__ import annotations

import math
from dataclasses import replace

import numpy as np

from app.pipeline.pose import (
    LANDMARK_LEFT_ANKLE,
    LANDMARK_NOSE,
    LANDMARK_RIGHT_ANKLE,
    PoseResult,
)

SCALE_DEPENDENT_FEATURES = (
    "head_lateral_shift", "top_wrist_position", "finish_height", "finish_balance",
)


def body_scaled_pose(pose: PoseResult, aspect: float | None) -> PoseResult | None:
    """横向按鼻踝高度计，纵向沿用腕高量表的半画幅基准。全程只用一个比例。"""
    if aspect is None or not math.isfinite(aspect) or aspect <= 0:
        return None
    indices = [LANDMARK_NOSE, LANDMARK_LEFT_ANKLE, LANDMARK_RIGHT_ANKLE]
    xy = pose.keypoints[:, indices, :2]
    seen = (
        pose.valid_mask[:, None]
        & (pose.visibility[:, indices] >= 0.5)
        & np.isfinite(xy).all(axis=2)
        & ((xy >= 0) & (xy <= 1)).all(axis=2)
        & (xy != 0).any(axis=2)
    )
    count = seen[:, 1:].sum(axis=1)
    ankles = np.where(seen[:, 1:], xy[:, 1:, 1], 0).sum(axis=1) / np.maximum(1, count)
    spans = ankles - xy[:, 0, 1]
    usable = seen[:, 0] & (count > 0) & (spans >= 0.1)
    if usable.sum() < max(5, pose.valid_mask.sum() / 2):
        return None

    height = float(np.median(spans[usable]))
    # 只做乘法，保留未检出人体时的全零帧。z 与原图 x 使用相同单位。
    normalized = pose.keypoints * np.array([aspect, 0.5, aspect], dtype=np.float64) / height
    return replace(pose, keypoints=normalized)


def timing_coordinates(scaled: PoseResult) -> PoseResult:
    """沿用竖屏速度阈值。鼻踝距离取参考画高的 45%，横向换算到 9∶16 画幅。"""
    reference_height = 0.45
    x = reference_height / (9 / 16)
    factors = np.array([x, reference_height / 0.5, x])
    return replace(scaled, keypoints=scaled.keypoints * factors)
