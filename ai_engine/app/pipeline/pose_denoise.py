"""Pose 关键点时域降噪（P2 评分护城河 v0.3）。

MediaPipe 已开 ``smooth_landmarks=True``，但在 office/转播/遮挡场景仍会有单帧跳变。
对 x/y 做 visibility 加权滑动平均，再交给特征抽取，减少「噪音帧」拉偏分数。
"""

from __future__ import annotations

import numpy as np

from app.pipeline.pose import (
    LANDMARK_LEFT_ANKLE,
    LANDMARK_LEFT_WRIST,
    LANDMARK_NOSE,
    LANDMARK_RIGHT_ANKLE,
    LANDMARK_RIGHT_WRIST,
    MIN_PER_FRAME_CONFIDENCE,
    MOTION_REFERENCE_FPS,
    PoseResult,
)

_POSITION_LANDMARKS = np.array([
    LANDMARK_NOSE, LANDMARK_LEFT_WRIST, LANDMARK_RIGHT_WRIST, LANDMARK_LEFT_ANKLE, LANDMARK_RIGHT_ANKLE,
])


def denoise_pose_keypoints(
    keypoints: np.ndarray,
    visibility: np.ndarray,
    *,
    window: int = 5,
) -> np.ndarray:
    """对 (F, L, 3) 关键点做轻度时域平滑；仅平滑 x/y，保留 z。"""
    if keypoints.ndim != 3 or len(keypoints) < 2:
        return keypoints
    out = keypoints.copy()
    n_frames = out.shape[0]
    half = max(1, window // 2)
    # 同一窗口内 33 个点、两个坐标共用帧范围。沿时间轴一次处理，
    # 每个点仍按自己的可见度加权，整窗不可见时保留原值。
    weighted_xy = keypoints[:, :, :2] * visibility[:, :, None]
    for i in range(n_frames):
        lo = max(0, i - half)
        hi = min(n_frames, i + half + 1)
        vis = visibility[lo:hi]
        xy = weighted_xy[lo:hi]
        if window > 0 and window % 2 == 0:
            # 60 fps 的 10 帧窗若两端都按整帧处理，实际会平滑 11 帧。
            # 只给落在时间窗边界的两帧半权，避免平移中心或向外多看一帧。
            vis, xy = vis.copy(), xy.copy()
            if lo == i - half:
                vis[0] *= 0.5
                xy[0] *= 0.5
            if hi == i + half + 1:
                vis[-1] *= 0.5
                xy[-1] *= 0.5
        weights = vis.sum(axis=0)[:, None]
        np.divide(
            xy.sum(axis=0),
            weights,
            out=out[i, :, :2],
            where=weights >= 1e-6,
        )
    return out


def denoise_pose_result(
    pose: PoseResult, *, window: int | None = None, filter_occluded_positions: bool = False
) -> PoseResult:
    """V2 先排除不可见的鼻、腕、踝位置，缺测帧仍留在置信度窗口内。"""
    points, visibility = pose.keypoints, pose.visibility
    if window is None:
        # 时间窗随帧率缩放，保持采样点位于中心。
        window = round(5 * pose.fps / MOTION_REFERENCE_FPS) if filter_occluded_positions else 5
    if filter_occluded_positions:
        xy = points[:, _POSITION_LANDMARKS, :2]
        vis = visibility[:, _POSITION_LANDMARKS]
        missing = ~(
            pose.valid_mask[:, None]
            & np.isfinite(vis)
            & (vis >= MIN_PER_FRAME_CONFIDENCE)
            & (vis <= 1)
            & np.isfinite(xy).all(axis=2)
            & (xy != 0).any(axis=2)
        )
        # NaN 乘零仍是 NaN，坐标和权重必须一起排除，避免污染相邻有效帧。
        points, visibility = points.copy(), visibility.copy()
        rows, cols = np.nonzero(missing)
        indices = _POSITION_LANDMARKS[cols]
        points[rows, indices, :2] = 0
        visibility[rows, indices] = 0
    kp = denoise_pose_keypoints(points, visibility, window=window)
    if filter_occluded_positions:
        # 邻帧插值不能充当新的观测。
        kp[rows, indices, :2] = 0
    return PoseResult(
        keypoints=kp,
        visibility=visibility,
        fps=pose.fps,
        num_frames=pose.num_frames,
        world_keypoints=pose.world_keypoints,
        valid_mask=pose.valid_mask,
    )
