"""W6-T2：15 个核心特征提取（docs/05 §2.5）。

每个特征函数接收 (keypoints, phases)，输出浮点数。
`extract_features` 是统一入口，按固定顺序调用它们，返回 {name: value} 字典。

设计约束
--------
- **失败则跳过**：单特征算不出时不灌「理想中点」虚高分，交给可测性/置信度过滤
- 角度单位统一用**度**；比例单位统一为 float，范围由 docs/05 §2.6 决定
- MediaPipe 坐标系约定：x/y ∈ [0,1]，y **向下**增长（屏幕坐标系）
- 测量窗口或几何依据不足时抛出 ValueError，由统一入口隔离该项
"""

from __future__ import annotations

import logging
import math
from typing import TYPE_CHECKING

import numpy as np

from app.pipeline.constants import FEATURES
from app.pipeline.handedness import lead_arm_indices, lead_leg_indices
from app.pipeline.pose import (
    LANDMARK_LEFT_ANKLE,
    LANDMARK_LEFT_ELBOW,
    LANDMARK_LEFT_HIP,
    LANDMARK_LEFT_KNEE,
    LANDMARK_LEFT_SHOULDER,
    LANDMARK_LEFT_WRIST,
    LANDMARK_NOSE,
    LANDMARK_RIGHT_ANKLE,
    LANDMARK_RIGHT_ELBOW,
    LANDMARK_RIGHT_HIP,
    LANDMARK_RIGHT_SHOULDER,
    MOTION_REFERENCE_FPS,
    motion_interval_frames,
)

if TYPE_CHECKING:
    from app.pipeline.phases import PhaseSegmentResult

log = logging.getLogger("ai_engine.features")


# ==================== 几何工具 ====================


def geometry_keypoints(keypoints: np.ndarray, frame_aspect: float) -> np.ndarray:
    """以画面高度为统一单位测角，保留原始归一化坐标供位移、比例计算。"""
    if not math.isfinite(frame_aspect) or frame_aspect <= 0:
        raise ValueError("画面宽高比必须为有限正数")
    geometry = keypoints.astype(np.result_type(keypoints.dtype, np.float32), copy=True)
    # MediaPipe 的 x、y 分别除以宽、高。测角时 dx 与 dy 必须同尺度。
    geometry[..., 0] *= frame_aspect
    return geometry


def _line_angle_deg(p_left: np.ndarray, p_right: np.ndarray) -> float:
    """两点连线相对水平轴的角度，度数，范围 (-180, 180]。"""
    dy = p_right[1] - p_left[1]
    dx = p_right[0] - p_left[0]
    return float(np.degrees(np.arctan2(dy, dx)))


def _direction_deg(a: np.ndarray, b: np.ndarray) -> float:
    """两点重合或坐标无效时，不能把 atan2 的输出当作实测方向。"""
    length = math.hypot(b[0] - a[0], b[1] - a[1])
    if not math.isfinite(length) or length <= 1e-8:
        raise ValueError("方向向量不可测")
    return _line_angle_deg(a, b)


def _angle_delta(current: float, baseline: float) -> float:
    """最短圆弧夹角，跨越 ±180° 时仍在 [0, 180] 内。"""
    return abs((current - baseline + 180.0) % 360.0 - 180.0)


def _angle_between(a: np.ndarray, b: np.ndarray, c: np.ndarray) -> float:
    """计算以 B 为顶点的二维夹角。"""
    return _angle_delta(_direction_deg(b, a), _direction_deg(b, c))


def _safe_frame(keypoints: np.ndarray, frame_idx: int) -> np.ndarray:
    """取一帧；越界就 clip。"""
    frame_idx = max(0, min(frame_idx, len(keypoints) - 1))
    return keypoints[frame_idx]


def _has_pose(frames: np.ndarray) -> np.ndarray:
    """未检出人体时 pose.py 会填全零帧，不能参与位置和时序计算。"""
    xy = frames[..., :2]
    return (np.isfinite(xy).all(axis=-1) & (xy != 0).any(axis=-1)).any(axis=-1)


def _key_frame(keypoints: np.ndarray, frame_idx: int) -> np.ndarray:
    """单帧测量要求指定帧存在，不能用邻帧替代。"""
    if not 0 <= frame_idx < len(keypoints) or not _has_pose(keypoints[frame_idx]):
        raise ValueError("关键帧缺失")
    return keypoints[frame_idx]


def _observed_window(keypoints: np.ndarray, start: int, end: int) -> np.ndarray:
    """计算位移或波动量至少需要两个有效采样点。"""
    if not 0 <= start < end < len(keypoints):
        raise ValueError("测量窗口不足")
    window = keypoints[start : end + 1]
    observed = window[_has_pose(window)]
    if len(observed) < 2:
        raise ValueError("有效采样点不足")
    return observed


# ==================== 特征函数：Setup ====================


def _spine_angle_at(frame_kp: np.ndarray) -> float:
    """脊柱前倾角：肩中点—髋中点—与垂直线的夹角。"""
    shoulder_mid = (frame_kp[LANDMARK_LEFT_SHOULDER, :2] + frame_kp[LANDMARK_RIGHT_SHOULDER, :2]) / 2
    hip_mid = (frame_kp[LANDMARK_LEFT_HIP, :2] + frame_kp[LANDMARK_RIGHT_HIP, :2]) / 2
    return _angle_delta(_direction_deg(hip_mid, shoulder_mid), -90.0)


def feat_spine_angle_setup(keypoints: np.ndarray, phases: PhaseSegmentResult) -> float:
    kp = _key_frame(keypoints, phases.phases["setup"].key_frame)
    return _spine_angle_at(kp)


def feat_knee_flexion_setup(
    keypoints: np.ndarray, phases: PhaseSegmentResult, *, use_lead: bool = False
) -> float:
    """准备位髋、膝、踝夹角。V1 固定左侧，V2 取前导腿。"""
    kp = _key_frame(keypoints, phases.phases["setup"].key_frame)
    hip, knee, ankle = lead_leg_indices(phases) if use_lead else (
        LANDMARK_LEFT_HIP, LANDMARK_LEFT_KNEE, LANDMARK_LEFT_ANKLE
    )
    return _angle_between(kp[hip, :2], kp[knee, :2], kp[ankle, :2])


# ==================== 特征函数：Backswing / Top ====================


def _rotation_at_top(
    keypoints: np.ndarray, phases: PhaseSegmentResult, left: int, right: int
) -> float:
    setup = phases.phases["setup"].key_frame
    if not 0 <= setup < phases.top_frame < len(keypoints):
        raise ValueError("缺少准备至顶点的有效时间窗")
    baseline = _direction_deg(keypoints[setup, left], keypoints[setup, right])
    top = keypoints[phases.top_frame]
    return _angle_delta(_direction_deg(top[left], top[right]), baseline)


def feat_shoulder_rotation_top(keypoints: np.ndarray, phases: PhaseSegmentResult) -> float:
    return _rotation_at_top(keypoints, phases, LANDMARK_LEFT_SHOULDER, LANDMARK_RIGHT_SHOULDER)


def feat_hip_rotation_top(keypoints: np.ndarray, phases: PhaseSegmentResult) -> float:
    return _rotation_at_top(keypoints, phases, LANDMARK_LEFT_HIP, LANDMARK_RIGHT_HIP)


def feat_x_factor(keypoints: np.ndarray, phases: PhaseSegmentResult) -> float:
    """X-Factor = 肩旋转 - 髋旋转 @Top。保留绝对值（负值不合理）。"""
    return max(
        0.0,
        feat_shoulder_rotation_top(keypoints, phases) - feat_hip_rotation_top(keypoints, phases),
    )


def feat_left_arm_straightness(
    keypoints: np.ndarray, phases: PhaseSegmentResult, *, use_lead: bool = False
) -> float:
    """上杆顶点肘角。V2 沿用历史特征键，左手持杆者测右臂。"""
    kp = _key_frame(keypoints, phases.top_frame)
    shoulder, elbow, wrist = lead_arm_indices(phases) if use_lead else (
        LANDMARK_LEFT_SHOULDER, LANDMARK_LEFT_ELBOW, LANDMARK_LEFT_WRIST
    )
    return _angle_between(kp[shoulder, :2], kp[elbow, :2], kp[wrist, :2])


def feat_top_wrist_position(
    keypoints: np.ndarray, phases: PhaseSegmentResult, *, require_nose: bool = False
) -> float:
    """顶点手腕相对于头部的垂直高度比例。

    定义 = (nose.y - wrist.y)：MediaPipe y 向下增长，所以手腕在头上时 wrist.y < nose.y，
    差值为正 → 越大表示越高。
    归一化为 **(head_y - wrist_y) / 0.5**（0.5 是 MediaPipe 坐标系里身高约占图像一半的经验值），
    最终落在 ~0.1-0.4 区间符合 ideal_min/max。
    """
    kp = _key_frame(keypoints, phases.top_frame)
    wrist = kp[phases.lead_wrist_idx, :2]
    nose = kp[LANDMARK_NOSE, :2]
    if require_nose and (not np.isfinite(nose).all() or not nose.any()):
        raise ValueError("顶点鼻尖缺失")
    return float((nose[1] - wrist[1]) / 0.5)


# ==================== Downswing ====================


DOWNSWING_AXES = (
    (LANDMARK_LEFT_SHOULDER, LANDMARK_RIGHT_SHOULDER),
    (LANDMARK_LEFT_HIP, LANDMARK_RIGHT_HIP),
)


def downswing_onsets(keypoints: np.ndarray, phases: PhaseSegmentResult) -> tuple[int, int]:
    """V2 肩、髋分别同向越阈持续约 1/30 秒才确认，返回各自的首帧。"""
    top = phases.top_frame
    ds = phases.phases["downswing"]
    if not 0 <= top <= ds.start_frame <= top + 1 < ds.end_frame <= phases.impact_frame < len(keypoints):
        raise ValueError("下杆时序窗口不足或不连续")
    if not math.isfinite(phases.fps) or phases.fps <= 0:
        raise ValueError("下杆时序需要有效帧率")
    interval = motion_interval_frames(phases.fps)

    def confirmed_start(line: tuple[int, int]) -> int:
        left, right = line

        def direction(frame: int) -> float:
            a, b = keypoints[frame, left, :2], keypoints[frame, right, :2]
            if not a.any() or not b.any():
                raise ValueError("下杆时序端点缺失")
            return _direction_deg(a, b)

        baseline = direction(top)
        previous, count = 0, 0
        for frame in range(top + 1, ds.end_frame + 1):
            delta = (direction(frame) - baseline + 180.0) % 360.0 - 180.0
            sign = 1 if delta > 2.0 else -1 if delta < -2.0 else 0
            count = count + 1 if sign and sign == previous else int(bool(sign))
            if count > interval:
                return frame - interval
            previous = sign
        raise ValueError("下杆未观察到连续同向变化")

    shoulder, hip = DOWNSWING_AXES
    return confirmed_start(shoulder), confirmed_start(hip)


def _first_direction_change(
    keypoints: np.ndarray,
    line: tuple[int, int],
    *,
    top: int,
    start: int,
    end: int,
    threshold: float,
) -> int:
    """相对顶点方向首次超过阈值的帧，中间读数缺失时无法确定首次启动。"""
    a, b = line
    baseline = _direction_deg(keypoints[top, a], keypoints[top, b])
    for f in range(start, end + 1):
        current = _direction_deg(keypoints[f, a], keypoints[f, b])
        if _angle_delta(current, baseline) > threshold:
            return f
    raise ValueError("时间窗内未观察到方向变化超过阈值")


def feat_downswing_sequence(keypoints: np.ndarray, phases: PhaseSegmentResult) -> float:
    """肩启动帧减髋启动帧。髋先动为正，同时启动为零，肩先动为负。"""
    downswing = phases.phases["downswing"]
    top = phases.top_frame
    start, end = downswing.start_frame, downswing.end_frame
    if not 0 <= top <= start < end <= phases.impact_frame < len(keypoints):
        raise ValueError("下杆时序窗口不足")

    hip = _first_direction_change(
        keypoints, (LANDMARK_LEFT_HIP, LANDMARK_RIGHT_HIP), top=top, start=start, end=end, threshold=2.0
    )
    shoulder = _first_direction_change(
        keypoints, (LANDMARK_LEFT_SHOULDER, LANDMARK_RIGHT_SHOULDER), top=top, start=start, end=end, threshold=2.0
    )
    return float(shoulder - hip)


def _forearm_line(phases: PhaseSegmentResult) -> tuple[int, int]:
    wrist = phases.lead_wrist_idx
    elbow = LANDMARK_LEFT_ELBOW if wrist == LANDMARK_LEFT_WRIST else LANDMARK_RIGHT_ELBOW
    return elbow, wrist


def feat_wrist_release_angle(keypoints: np.ndarray, phases: PhaseSegmentResult) -> float:
    """顶点到击球时前臂方向的变化角。两帧方向相同也是有效读数。"""
    top, impact = phases.top_frame, phases.impact_frame
    if not 0 <= top < impact < len(keypoints):
        raise ValueError("缺少顶点至击球的有效时间窗")
    elbow, wrist = _forearm_line(phases)
    top_angle = _direction_deg(keypoints[top, elbow], keypoints[top, wrist])
    impact_angle = _direction_deg(keypoints[impact, elbow], keypoints[impact, wrist])
    return _angle_delta(impact_angle, top_angle)


def feat_wrist_release_timing(keypoints: np.ndarray, phases: PhaseSegmentResult) -> float:
    """前臂方向相对顶点变化超过 15° 的首帧，占下杆总时长的比例。"""
    top, impact = phases.top_frame, phases.impact_frame
    if not 0 <= top < impact < len(keypoints):
        raise ValueError("缺少顶点至击球的有效时间窗")
    first = _first_direction_change(
        keypoints, _forearm_line(phases), top=top, start=top + 1, end=impact, threshold=15.0
    )
    return float((first - top) / (impact - top))


# ==================== Impact ====================


def feat_spine_angle_impact_delta(keypoints: np.ndarray, phases: PhaseSegmentResult) -> float:
    setup, impact = phases.phases["setup"].key_frame, phases.impact_frame
    if not 0 <= setup < impact < len(keypoints):
        raise ValueError("缺少准备至击球的有效时间窗")
    return abs(_spine_angle_at(keypoints[setup]) - _spine_angle_at(keypoints[impact]))


# ==================== 全程 ====================


def feat_head_lateral_shift(keypoints: np.ndarray, phases: PhaseSegmentResult) -> float:
    """V1 全程头部（鼻尖）水平位移的最大-最小差，归一化坐标。"""
    start = phases.swing_start
    end = phases.swing_end
    head_x = _observed_window(keypoints, start, end)[:, LANDMARK_NOSE, 0]
    return float(head_x.max() - head_x.min())


def _backswing_head_lateral_shift(keypoints: np.ndarray, phases: PhaseSegmentResult) -> float:
    """V2 仅观察准备至顶点的横移，避免把跟进时的转身计入上杆。"""
    start = phases.phases["setup"].key_frame
    nose = _observed_window(keypoints, start, phases.top_frame)[:, LANDMARK_NOSE, :2]
    # 即使其他关节可见，鼻尖本身仍可能缺测。
    valid = np.isfinite(nose).all(axis=1) & (nose != 0).any(axis=1)
    if valid.sum() < 2:
        raise ValueError("上杆鼻尖有效采样点不足")
    return float(np.ptp(nose[valid, 0]))


def feat_tempo_ratio(keypoints: np.ndarray, phases: PhaseSegmentResult) -> float:
    """上杆时长 / 下杆时长（帧数）。"""
    if not 0 <= phases.swing_start < phases.top_frame < phases.impact_frame < len(keypoints):
        raise ValueError("上杆或下杆时长无效")
    for anchor in (phases.swing_start, phases.top_frame, phases.impact_frame):
        _key_frame(keypoints, anchor)
    backswing_frames = phases.top_frame - phases.swing_start
    downswing_frames = phases.impact_frame - phases.top_frame
    return float(backswing_frames / downswing_frames)


def feat_finish_height(keypoints: np.ndarray, phases: PhaseSegmentResult) -> float:
    """收杆手腕相对肩的高度比例 = wrist.y - shoulder.y（负值表示高于肩）。

    取 follow_through 的 key_frame。
    """
    finish = phases.phases["follow_through"].key_frame
    kp = _key_frame(keypoints, finish)
    wrist_y = kp[phases.lead_wrist_idx, 1]
    shoulder_y = kp[phases.lead_shoulder_idx, 1]
    return float(wrist_y - shoulder_y)


def balance_window_frames(fps: float) -> int:
    """V2 用相同的观察时长衡量不同帧率的收杆。"""
    return max(3, round(fps / 3)) if math.isfinite(fps) and fps > 0 else 0


def feat_finish_balance(
    keypoints: np.ndarray, phases: PhaseSegmentResult, *, require_visible_pair: bool = False
) -> float:
    """收杆时双踝横坐标标准差的均值，V1 保持最后 10 帧的口径。"""
    finish = phases.phases["follow_through"]
    size = balance_window_frames(phases.fps) if require_visible_pair else 10
    finish_end = finish.end_frame
    start = max(finish.start_frame, finish_end - size + 1)
    window = _observed_window(keypoints, start, finish_end)
    ankles = window[:, [LANDMARK_LEFT_ANKLE, LANDMARK_RIGHT_ANKLE], :2]
    if require_visible_pair:
        present = np.isfinite(ankles).all(axis=2) & (ankles != 0).any(axis=2)
        ankles = ankles[present.all(axis=1)]
        if len(ankles) < max(3, math.ceil(0.6 * size)):
            raise ValueError("收杆双踝同时可见的时长不足")
    ankle_x = ankles[:, :, 0]
    return float(ankle_x.std(axis=0, dtype=np.float64).mean())


# ==================== 统一入口 ====================

_FEATURE_FUNCS: dict[str, callable] = {
    "spine_angle_setup": feat_spine_angle_setup,
    "knee_flexion_setup": feat_knee_flexion_setup,
    "shoulder_rotation_top": feat_shoulder_rotation_top,
    "hip_rotation_top": feat_hip_rotation_top,
    "x_factor": feat_x_factor,
    "left_arm_straightness": feat_left_arm_straightness,
    "top_wrist_position": feat_top_wrist_position,
    "downswing_sequence": feat_downswing_sequence,
    "wrist_release_angle": feat_wrist_release_angle,
    "wrist_release_timing": feat_wrist_release_timing,
    "spine_angle_impact_delta": feat_spine_angle_impact_delta,
    "head_lateral_shift": feat_head_lateral_shift,
    "tempo_ratio": feat_tempo_ratio,
    "finish_height": feat_finish_height,
    "finish_balance": feat_finish_balance,
}

# 保证跟 constants.FEATURES 完全同步（漏一个就 fail fast）
assert set(_FEATURE_FUNCS.keys()) == {f["name"] for f in FEATURES}, (
    "features._FEATURE_FUNCS 和 constants.FEATURES 不同步"
)

# 其余特征直接测角，或用角度阈值判定下杆启动和释放时机。
_NORMALIZED_FEATURES = {"top_wrist_position", "head_lateral_shift", "tempo_ratio", "finish_height", "finish_balance"}


def extract_features(
    keypoints: np.ndarray, phases: PhaseSegmentResult, *, geometry: np.ndarray | None = None
) -> dict[str, float]:
    """批量跑 15 个特征函数。

    V2 传入同一时间轴上的等比例 geometry，仅用于角度及其派生指标。
    省略时保留 V1 的坐标与全程横移口径。
    任意特征函数抛异常或 non-finite 时**跳过该特征**（不再用 ideal 中点虚抬分）。

    Returns:
        {feature_name: value}，键为成功算出的特征（可能少于 15 个）。
    """
    if geometry is not None and geometry.shape != keypoints.shape:
        raise ValueError("测角坐标与原始关键点形状不一致")
    out: dict[str, float] = {}
    for name, fn in _FEATURE_FUNCS.items():
        try:
            if geometry is not None and name == "head_lateral_shift":
                value = _backswing_head_lateral_shift(keypoints, phases)
            elif geometry is not None and name == "top_wrist_position":
                value = feat_top_wrist_position(keypoints, phases, require_nose=True)
            elif geometry is not None and name == "finish_balance":
                value = feat_finish_balance(keypoints, phases, require_visible_pair=True)
            elif geometry is not None and name == "downswing_sequence":
                shoulder, hip = downswing_onsets(geometry, phases)
                value = (shoulder - hip) * MOTION_REFERENCE_FPS / phases.fps
            elif geometry is not None and name in ("left_arm_straightness", "knee_flexion_setup"):
                value = fn(geometry, phases, use_lead=True)
            else:
                coords = geometry if geometry is not None and name not in _NORMALIZED_FEATURES else keypoints
                value = float(fn(coords, phases))
            if not np.isfinite(value):
                raise ValueError(f"{name} returned non-finite value")
            out[name] = value
        except Exception as exc:
            log.warning(
                "feature_skip",
                extra={"feature": name, "error": str(exc)},
            )
    return out
