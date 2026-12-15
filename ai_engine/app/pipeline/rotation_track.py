"""P2-M7-R1 · 旋转类特征多帧轨迹（Phase A/B）。

Phase A：setup median baseline + backswing/top 窗口聚合 + sanity
Phase B2：估计器 A（肩线）/ B（胸廓 proxy）/ C（几何下界）
Phase B3：weighted_median 融合 + ``rotation_confidence``
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

import numpy as np

from app.pipeline.features import _angle_delta, _direction_deg
from app.pipeline.pose import (
    LANDMARK_LEFT_HIP,
    LANDMARK_LEFT_SHOULDER,
    LANDMARK_RIGHT_HIP,
    LANDMARK_RIGHT_SHOULDER,
)

if TYPE_CHECKING:
    from app.pipeline.phases import PhaseSegmentResult
    from app.pipeline.pose import PoseResult

log = logging.getLogger("ai_engine.rotation_track")

CameraAngleLike = Literal["face_on", "down_the_line"] | None

# sanity · 与 feature_measurability 对齐
SHOULDER_ROT_MIN_SANE = 15.0
SHOULDER_ROT_MAX_SANE = 110.0
X_FACTOR_MAX_SANE = 80.0
HIP_ROT_MAX_SANE = 90.0

# 估计器 C · 几何下界
WRIST_HIGH_FOR_MIN_ROT = 0.12
MIN_PLAUSIBLE_SHOULDER_IF_WRIST_HIGH = 35.0
TOP_WINDOW_RADIUS = 5

# 融合 · kickoff §6.5
ESTIMATOR_DISAGREEMENT_DEG = 25.0
LOW_SHOULDER_VETO_DEG = 20.0
HIGH_SHOULDER_VETO_DEG = 110.0
HIGH_A_LOW_B_VETO_B = 50.0
VISIBILITY_MEAN_MIN = 0.5
WEIGHT_A_FACE_ON = 1.0
WEIGHT_B_FACE_ON = 0.85
WEIGHT_B_DTL = 0.2
BASE_CONFIDENCE = 0.85

# B5 · 腕 top vs 肩转峰值帧差
TOP_SHOULDER_PEAK_FRAME_GAP = 8
TOP_FRAME_MISMATCH_CONF_MUL = 0.75

WARN_ESTIMATOR_DISAGREEMENT = "estimator_disagreement"
WARN_ROTATION_LOW_VISIBILITY = "rotation_low_visibility"
WARN_TOP_FRAME_MISMATCH = "top_frame_mismatch"


@dataclass(frozen=True)
class RotationTrackResult:
    """三估计器 + 融合输出（kickoff §6.1）。"""

    shoulder_rotation_top: float | None
    hip_rotation_top: float | None
    x_factor: float | None
    rotation_confidence: float
    estimator_a: float | None
    estimator_b: float | None
    estimator_c_min: float | None
    quality_warnings: list[str] = field(default_factory=list)
    source: Literal["image", "world"] = "image"

    def as_feature_dict(self) -> dict[str, float]:
        out: dict[str, float] = {}
        if self.shoulder_rotation_top is not None:
            out["shoulder_rotation_top"] = self.shoulder_rotation_top
        if self.hip_rotation_top is not None:
            out["hip_rotation_top"] = self.hip_rotation_top
        if self.x_factor is not None:
            out["x_factor"] = self.x_factor
        return out


def _shoulder_line_angle(frame_kp: np.ndarray) -> float:
    l_sh = frame_kp[LANDMARK_LEFT_SHOULDER, :2]
    r_sh = frame_kp[LANDMARK_RIGHT_SHOULDER, :2]
    return _direction_deg(l_sh, r_sh)


def _hip_line_angle(frame_kp: np.ndarray) -> float:
    l_hip = frame_kp[LANDMARK_LEFT_HIP, :2]
    r_hip = frame_kp[LANDMARK_RIGHT_HIP, :2]
    return _direction_deg(l_hip, r_hip)


def _torso_angle_deg(frame_kp: np.ndarray) -> float:
    """Face-on 胸廓 proxy：肩中点相对髋中点的 2D 朝向（度）。"""
    mid_sh = (
        frame_kp[LANDMARK_LEFT_SHOULDER, :2] + frame_kp[LANDMARK_RIGHT_SHOULDER, :2]
    ) / 2.0
    mid_hip = (frame_kp[LANDMARK_LEFT_HIP, :2] + frame_kp[LANDMARK_RIGHT_HIP, :2]) / 2.0
    # 仅比较方向差，肩髋中点重合时跳过此帧。
    return _direction_deg(mid_hip, mid_sh)


def _valid_angles(
    keypoints: np.ndarray, frames: range, angle_fn: Callable[[np.ndarray], float]
) -> Iterator[tuple[int, float]]:
    """多帧估计只跳过当前信号的无效帧，保留其他方向的有效测量。"""
    for f in frames:
        if 0 <= f < len(keypoints):
            try:
                angle = angle_fn(keypoints[f])
            except ValueError:
                continue
            yield f, angle


def _setup_baseline_angles(
    keypoints: np.ndarray, phases: PhaseSegmentResult
) -> tuple[float | None, float | None, float | None] | None:
    """在准备窗口内分别计算方向中位数，避免 +179° 和 −179° 被平均成 0°。"""
    setup = phases.phases["setup"]
    frames = range(max(0, setup.start_frame), min(len(keypoints), setup.end_frame + 1))
    if not frames and 0 <= setup.key_frame < len(keypoints):
        frames = range(setup.key_frame, setup.key_frame + 1)

    def baseline(angle_fn: Callable[[np.ndarray], float]) -> float | None:
        values = [angle for _, angle in _valid_angles(keypoints, frames, angle_fn)]
        if not values:
            return None
        return float(np.median(np.unwrap(values, period=360.0)))

    shoulder = baseline(_shoulder_line_angle)
    hip = baseline(_hip_line_angle)
    torso = baseline(_torso_angle_deg)
    if shoulder is None and hip is None and torso is None:
        return None
    return shoulder, hip, torso


def _backswing_frame_range(
    phases: PhaseSegmentResult,
    num_frames: int,
    *,
    shoulder_peak_frame: int | None = None,
    top_frame_mismatch: bool = False,
) -> range:
    start = max(0, phases.swing_start)
    if top_frame_mismatch and shoulder_peak_frame is not None:
        # B5：腕 top 过早/过晚时，扩展扫描至肩转峰值，避免 backswing 窗被截断
        end = min(num_frames - 1, max(phases.top_frame, shoulder_peak_frame))
    else:
        end = min(num_frames - 1, phases.top_frame)
    if end <= start:
        end = min(num_frames - 1, start + 1)
    return range(start, end + 1)


def _shoulder_peak_frame(
    keypoints: np.ndarray,
    baseline_sh: float | None,
    *,
    swing_start: int,
    search_end: int,
) -> int | None:
    """B5 · 挥杆窗内肩线角 delta 最大帧（用于与 wrist top 对照）。"""
    lo = max(0, swing_start)
    hi = min(len(keypoints) - 1, search_end)
    if hi < lo or baseline_sh is None:
        return None
    best_frame: int | None = None
    best_delta = -1.0
    for f, angle in _valid_angles(keypoints, range(lo, hi + 1), _shoulder_line_angle):
        delta = _angle_delta(angle, baseline_sh)
        if delta > best_delta:
            best_delta = delta
            best_frame = f
    return best_frame


def _top_frame_mismatch(phases: PhaseSegmentResult, shoulder_peak_frame: int | None) -> bool:
    if shoulder_peak_frame is None:
        return False
    return abs(phases.top_frame - shoulder_peak_frame) > TOP_SHOULDER_PEAK_FRAME_GAP


def _rotation_aggregate(
    keypoints: np.ndarray,
    *,
    backswing_frames: range,
    top_frame: int,
    baseline: float | None,
    angle_fn: Callable[[np.ndarray], float],
    prefer_backswing_max_only: bool = False,
) -> float | None:
    """估计器 A 核心：backswing max 与 top±5 median 取较大值（A5）。

    B5：腕 top 与肩转峰值帧差 >8 时仅用 backswing max（忽略 wrist-top 窗口）。
    """
    if baseline is None:
        return None
    backswing_deltas = [
        _angle_delta(ang, baseline)
        for _, ang in _valid_angles(keypoints, backswing_frames, angle_fn)
    ]
    if not backswing_deltas:
        return None

    max_backswing = float(max(backswing_deltas))
    if prefer_backswing_max_only:
        return max_backswing

    top_lo = max(0, top_frame - TOP_WINDOW_RADIUS)
    top_hi = min(len(keypoints) - 1, top_frame + TOP_WINDOW_RADIUS)
    top_deltas = [
        _angle_delta(ang, baseline)
        for _, ang in _valid_angles(keypoints, range(top_lo, top_hi + 1), angle_fn)
    ]
    if not top_deltas:
        return max_backswing

    top_median = float(np.median(top_deltas))
    return float(max(max_backswing, top_median))


def _estimator_a_shoulder(
    keypoints: np.ndarray,
    phases: PhaseSegmentResult,
    baseline_sh: float | None,
    frames: range,
    *,
    prefer_backswing_max_only: bool = False,
) -> float | None:
    return _rotation_aggregate(
        keypoints,
        backswing_frames=frames,
        top_frame=phases.top_frame,
        baseline=baseline_sh,
        angle_fn=_shoulder_line_angle,
        prefer_backswing_max_only=prefer_backswing_max_only,
    )


def _estimator_b_torso(
    keypoints: np.ndarray,
    phases: PhaseSegmentResult,
    baseline_torso: float | None,
    frames: range,
) -> float | None:
    """估计器 B · 胸廓朝向相对 setup 的最大变化（度）。"""
    return _rotation_aggregate(
        keypoints,
        backswing_frames=frames,
        top_frame=phases.top_frame,
        baseline=baseline_torso,
        angle_fn=_torso_angle_deg,
    )


def _estimator_c_min(existing_features: dict[str, float] | None) -> float | None:
    """估计器 C · 几何下界（高腕位时肩转不应极低）。"""
    feats = existing_features or {}
    wrist = feats.get("top_wrist_position")
    if wrist is None or wrist < WRIST_HIGH_FOR_MIN_ROT:
        return None
    arm = feats.get("left_arm_straightness")
    if arm is not None and arm < 120.0:
        return None
    return MIN_PLAUSIBLE_SHOULDER_IF_WRIST_HIGH


def _shoulder_visibility_mean(
    visibility: np.ndarray | None,
    keypoints: np.ndarray,
    phases: PhaseSegmentResult,
) -> float:
    if visibility is None:
        return 0.9
    frames = _backswing_frame_range(phases, len(keypoints))
    vals: list[float] = []
    for f in frames:
        vals.append(float(visibility[f, LANDMARK_LEFT_SHOULDER]))
        vals.append(float(visibility[f, LANDMARK_RIGHT_SHOULDER]))
    return float(np.mean(vals)) if vals else 0.0


def _weighted_median(values: list[float], weights: list[float]) -> float:
    pairs = sorted(zip(values, weights, strict=True), key=lambda x: x[0])
    total = float(sum(weights))
    if total <= 0:
        return float(np.median(values))
    cumulative = 0.0
    for value, weight in pairs:
        cumulative += weight
        if cumulative >= total / 2.0:
            return value
    return pairs[-1][0]


def _apply_x_factor_sanity(
    shoulder: float | None,
    hip: float | None,
) -> tuple[float | None, float | None, float | None]:
    if shoulder is None or hip is None:
        return shoulder, hip, None
    if hip > HIP_ROT_MAX_SANE:
        return shoulder, None, None
    x_factor = max(0.0, shoulder - hip)
    if x_factor > X_FACTOR_MAX_SANE:
        return None, None, None
    return shoulder, hip, x_factor


def fuse_rotation_estimators(
    *,
    estimator_a: float | None,
    estimator_b: float | None,
    estimator_c_min: float | None,
    hip_rotation: float | None,
    camera_angle: CameraAngleLike,
    visibility_mean: float,
    top_frame_mismatch: bool = False,
) -> RotationTrackResult:
    """B3 · 融合 A/B/C + ``rotation_confidence``（kickoff §6.5）。"""
    warnings: list[str] = []
    conf = BASE_CONFIDENCE

    if top_frame_mismatch:
        conf *= TOP_FRAME_MISMATCH_CONF_MUL
        warnings.append(WARN_TOP_FRAME_MISMATCH)

    if visibility_mean < VISIBILITY_MEAN_MIN:
        return RotationTrackResult(
            None,
            None,
            None,
            0.0,
            estimator_a,
            estimator_b,
            estimator_c_min,
            [WARN_ROTATION_LOW_VISIBILITY],
        )

    if camera_angle == "down_the_line":
        return RotationTrackResult(
            None,
            None,
            None,
            0.0,
            estimator_a,
            estimator_b,
            estimator_c_min,
            warnings,
        )

    a = estimator_a
    b = estimator_b
    c_min = estimator_c_min

    if a is not None and a < LOW_SHOULDER_VETO_DEG and c_min is not None and c_min > a:
        a = None
        conf *= 0.7

    if (
        a is not None
        and a > HIGH_SHOULDER_VETO_DEG
        and b is not None
        and b < HIGH_A_LOW_B_VETO_B
    ):
        a = None
        conf *= 0.7

    w_b = WEIGHT_B_FACE_ON if camera_angle == "face_on" else WEIGHT_B_DTL
    shoulder: float | None = None

    if a is not None and b is not None:
        if abs(a - b) > ESTIMATOR_DISAGREEMENT_DEG:
            conf *= 0.6
            warnings.append(WARN_ESTIMATOR_DISAGREEMENT)
        shoulder = _weighted_median([a, b], [WEIGHT_A_FACE_ON, w_b])
    elif a is not None:
        shoulder = a
        conf *= 0.92
    elif b is not None:
        shoulder = b
        conf *= 0.75

    if shoulder is not None and (
        shoulder < SHOULDER_ROT_MIN_SANE or shoulder > SHOULDER_ROT_MAX_SANE
    ):
        shoulder = None
        conf = 0.0

    hip = hip_rotation
    shoulder, hip, x_factor = _apply_x_factor_sanity(shoulder, hip)

    return RotationTrackResult(
        shoulder,
        hip,
        x_factor,
        min(max(conf, 0.0), 1.0),
        estimator_a,
        estimator_b,
        estimator_c_min,
        warnings,
    )


def compute_rotation_track(
    keypoints: np.ndarray,
    phases: PhaseSegmentResult,
    *,
    visibility: np.ndarray | None = None,
    camera_angle: CameraAngleLike = None,
    existing_features: dict[str, float] | None = None,
    depth_pose: PoseResult | None = None,
) -> RotationTrackResult:
    """正面优先测量世界坐标转角。证据不足沿用投影融合，侧拍不测。"""
    # 侧拍肩线投影趋近一个点，峰值帧没有可比性，不能用它判定顶点错位。
    if camera_angle == "down_the_line":
        return RotationTrackResult(None, None, None, 0.0, None, None, None)
    if camera_angle == "face_on" and depth_pose is not None and depth_pose.num_frames == len(keypoints):
        from app.pipeline.rotation_depth import measure_world_turn

        measured = measure_world_turn(depth_pose, phases, base_confidence=BASE_CONFIDENCE)
        if measured is not None:
            shoulder, hip, confidence = measured
            if SHOULDER_ROT_MIN_SANE <= shoulder <= SHOULDER_ROT_MAX_SANE:
                shoulder, hip, x_factor = _apply_x_factor_sanity(shoulder, hip)
                if x_factor is not None:
                    return RotationTrackResult(
                        shoulder, hip, x_factor, confidence, None, None, None, source="world"
                    )
    baselines = _setup_baseline_angles(keypoints, phases)
    if baselines is None:
        return RotationTrackResult(
            None,
            None,
            None,
            0.0,
            None,
            None,
            _estimator_c_min(existing_features),
            [],
        )

    baseline_sh, baseline_hip, baseline_torso = baselines
    num_frames = len(keypoints)
    search_end = min(num_frames - 1, phases.impact_frame, phases.swing_end)
    shoulder_peak = _shoulder_peak_frame(
        keypoints,
        baseline_sh,
        swing_start=phases.swing_start,
        search_end=search_end,
    )
    top_mismatch = _top_frame_mismatch(phases, shoulder_peak)
    frames = _backswing_frame_range(
        phases,
        num_frames,
        shoulder_peak_frame=shoulder_peak,
        top_frame_mismatch=top_mismatch,
    )

    est_a = _estimator_a_shoulder(
        keypoints,
        phases,
        baseline_sh,
        frames,
        prefer_backswing_max_only=top_mismatch,
    )
    est_b = _estimator_b_torso(keypoints, phases, baseline_torso, frames)
    est_c = _estimator_c_min(existing_features)
    hip = _rotation_aggregate(
        keypoints,
        backswing_frames=frames,
        top_frame=phases.top_frame,
        baseline=baseline_hip,
        angle_fn=_hip_line_angle,
        prefer_backswing_max_only=top_mismatch,
    )

    vis_mean = _shoulder_visibility_mean(visibility, keypoints, phases)
    return fuse_rotation_estimators(
        estimator_a=est_a,
        estimator_b=est_b,
        estimator_c_min=est_c,
        hip_rotation=hip,
        camera_angle=camera_angle,
        visibility_mean=vis_mean,
        top_frame_mismatch=top_mismatch,
    )


def compute_rotation_features(
    keypoints: np.ndarray,
    phases: PhaseSegmentResult,
    *,
    existing_features: dict[str, float] | None = None,
    camera_angle: CameraAngleLike = None,
    visibility: np.ndarray | None = None,
) -> dict[str, float | None]:
    """兼容 Phase A 测试入口。"""
    result = compute_rotation_track(
        keypoints,
        phases,
        visibility=visibility,
        camera_angle=camera_angle,
        existing_features=existing_features,
    )
    return {
        "shoulder_rotation_top": result.shoulder_rotation_top,
        "hip_rotation_top": result.hip_rotation_top,
        "x_factor": result.x_factor,
    }


def apply_rotation_track(
    features: dict[str, float],
    keypoints: np.ndarray,
    phases: PhaseSegmentResult,
    *,
    visibility: np.ndarray | None = None,
    camera_angle: CameraAngleLike = None,
    track_result_out: list[RotationTrackResult] | None = None,
    depth_pose: PoseResult | None = None,
) -> dict[str, float]:
    """用融合旋转结果覆盖 features；可选回传 ``RotationTrackResult``。"""
    result = compute_rotation_track(
        keypoints,
        phases,
        visibility=visibility,
        camera_angle=camera_angle,
        existing_features=features,
        depth_pose=depth_pose,
    )
    if track_result_out is not None:
        track_result_out.append(result)

    out = dict(features)
    for key in ("shoulder_rotation_top", "hip_rotation_top", "x_factor"):
        out.pop(key, None)
    out.update(result.as_feature_dict())
    return out
