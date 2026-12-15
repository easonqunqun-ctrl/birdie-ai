"""计分前：按特征窗口从 pose.visibility 预估各特征可信度。"""

from __future__ import annotations

import math

import numpy as np

from app.pipeline.confidence import feature_confidence
from app.pipeline.features import DOWNSWING_AXES, downswing_onsets
from app.pipeline.phases import PhaseSegmentResult
from app.pipeline.pose import MIN_PER_FRAME_CONFIDENCE, PoseResult, motion_interval_frames


def _sequence_confidence(pose: PoseResult, phases: PhaseSegmentResult, geometry: np.ndarray) -> float:
    """较早启动的一轴只需可靠到自己的确认帧，之后的遮挡不影响判定。"""
    try:
        starts = downswing_onsets(geometry, phases)
    except ValueError:
        return 0.0
    confidence = 1.0
    for axis, first in zip(DOWNSWING_AXES, starts, strict=True):
        confirmed = first + motion_interval_frames(phases.fps)
        window = slice(phases.top_frame, confirmed + 1)
        if confirmed >= pose.num_frames or not pose.valid_mask[window].all():
            return 0.0
        visibility = pose.visibility[window, axis]
        if not ((visibility >= MIN_PER_FRAME_CONFIDENCE) & (visibility <= 1)).all():
            return 0.0
        confidence = min(confidence, float(visibility.min()))
    return confidence


def compute_feature_confidences(
    pose: PoseResult,
    phases: PhaseSegmentResult,
    features: dict[str, float] | None = None,
    geometry: np.ndarray | None = None,
) -> dict[str, float]:
    """Layer-1 特征 confidence；供计分过滤与 trust 校准复用。"""
    from app.pipeline.real_pipeline_v2 import _landmark_indices_for, _visibility_sub_for_feature

    # 邻帧可见不能代替实际测量帧。释放时机的观测止于首次越过阈值。
    setup, top, impact = phases.phases["setup"].key_frame, phases.top_frame, phases.impact_frame
    anchors = {
        "spine_angle_setup": [setup],
        "spine_angle_impact_delta": [setup, impact],
        "knee_flexion_setup": [setup],
        "left_arm_straightness": [top],
        "top_wrist_position": [top],
        "wrist_release_angle": [top, impact],
        "wrist_release_timing": [top],
        "finish_height": [phases.phases["follow_through"].key_frame],
    }
    release = (features or {}).get("wrist_release_timing")
    if release is not None and 0 < release <= 1:
        first = top + round(release * (impact - top))
        anchors["wrist_release_timing"] = list(range(top, first + 1))

    out: dict[str, float] = {}
    for name in (
        "spine_angle_setup",
        "knee_flexion_setup",
        "shoulder_rotation_top",
        "hip_rotation_top",
        "x_factor",
        "left_arm_straightness",
        "top_wrist_position",
        "downswing_sequence",
        "wrist_release_angle",
        "wrist_release_timing",
        "spine_angle_impact_delta",
        "head_lateral_shift",
        "tempo_ratio",
        "finish_height",
        "finish_balance",
    ):
        if name == "downswing_sequence":
            coords = pose.keypoints if geometry is None else geometry
            out[name] = round(_sequence_confidence(pose, phases, coords), 3)
            continue
        sub = _visibility_sub_for_feature(pose, phases, name)
        if name == "wrist_release_timing" and release is not None:
            sub = sub[:len(anchors[name])]
        conf = feature_confidence(sub)
        if name in anchors:
            indices = _landmark_indices_for(name, phases)
            for frame in anchors[name]:
                if not 0 <= frame < pose.num_frames or not pose.valid_mask[frame]:
                    conf = 0.0
                    break
                if name in ("spine_angle_setup", "spine_angle_impact_delta"):
                    xy = pose.keypoints[frame, indices, :2]
                    if not np.isfinite(xy).all() or (xy == 0).all(axis=1).any():
                        conf = 0.0
                        break
                visibility = float(pose.visibility[frame, indices].min())
                conf = min(conf, visibility) if math.isfinite(visibility) and visibility >= 0 else 0.0
        out[name] = round(float(conf), 3)
    return out
