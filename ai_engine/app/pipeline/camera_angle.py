"""P2-M7-04 · 机位独立标尺：机位检测 + 偏角度量 + enum 规范化。

详 docs/release-notes/p2-m7-04-camera-angle-calibration-kickoff.md v0.1.1。

模块职责
--------
1. `normalize_camera_angle(raw)` — 三套命名（ECS manifest dtl / API down_the_line /
   docs/23 dtl）统一到 API 内部枚举（FR-1 配套）
2. `detect_camera_angle(pose_summary)` — 启发式机位识别（PoC 级，W18 标定）
3. `resolve_effective_angle(detected, declared, conf)` — §4.3 fallback 规则
4. `CameraAngleResult` dataclass — pipeline 出参

设计要点
--------
- V2 和上传预判用准备窗口内肩髋投影相对躯干的比例，旧入口保留画面肩宽规则
- `oblique` **仅作中间态**：DB 入库前必经 fallback 转为 face_on / down_the_line
- offset_deg ∈ [0, 90]；>15° 触发 `analysis_confidence < 0.5`（与 M7-06 联动）

与 M7-06 关系
-------------
- 本模块输出 `offset_deg` → `compute_analysis_confidence(camera_angle_offset_deg=...)`
- M7-06 阈值常量 `ANGLE_HARD_OFFSET_DEG = 15.0` 与本文件 `OFFSET_HARD_THRESHOLD` 等价
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

from app.pipeline.engine_warnings import EngineWarning

CameraAngleEnum = Literal["face_on", "down_the_line"]
DetectedAngleEnum = Literal["face_on", "down_the_line", "oblique"]

# ============================================================
# 阈值常量（kickoff §3.3）
# ============================================================

OFFSET_HARD_THRESHOLD = 15.0  # 与 M7-06 ANGLE_HARD_OFFSET_DEG 对齐
DETECTION_CONFIDENCE_FALLBACK = 0.7  # <0.7 退化到 declared_angle


# ============================================================
# 数据结构
# ============================================================


@dataclass(frozen=True)
class CameraAngleResult:
    """机位检测结果（pipeline 出参 + DB 入库前归一化）。"""

    detected_angle: DetectedAngleEnum
    offset_deg: float  # [0, 90]
    confidence: float  # 0-1
    declared_angle: CameraAngleEnum | None  # 用户声明（已 normalize）
    mismatch: bool  # detected != declared 且 confidence > 0.7

    @property
    def effective_angle(self) -> CameraAngleEnum:
        """选套规则（kickoff §3.2 v0.1.1）。"""
        return resolve_effective_angle(
            detected=self.detected_angle,
            declared=self.declared_angle,
            confidence=self.confidence,
        )

    @property
    def should_recommend_retake(self) -> bool:
        """offset > 15° → 强制建议重拍（kickoff §3.3）。"""
        return self.offset_deg > OFFSET_HARD_THRESHOLD


# ============================================================
# enum 规范化（kickoff §3.2.1）
# ============================================================


_FACE_ON_ALIASES: frozenset[str] = frozenset({"face_on", "face-on", "faceon"})
_DTL_ALIASES: frozenset[str] = frozenset(
    {"dtl", "down_the_line", "down-the-line", "downtheline", "DTL"}
)


def normalize_camera_angle(raw: str | None) -> CameraAngleEnum | None:
    """统一三套命名为 API 内部枚举。

    Returns:
        - face_on / down_the_line
        - None（输入为 None / 空字符串 / oblique 中间态）

    Raises:
        ValueError：输入不在已知映射表（防止 typo 进库）
    """
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    low = s.lower()
    if low in _FACE_ON_ALIASES:
        return "face_on"
    if low in _DTL_ALIASES:
        return "down_the_line"
    if low == "oblique":
        return None
    raise ValueError(
        f"未知 camera_angle 别名：{raw!r}；合法值 face_on/down_the_line/dtl/oblique"
    )


# ============================================================
# 选套 fallback（kickoff §4.3）
# ============================================================


def resolve_effective_angle(
    *,
    detected: DetectedAngleEnum,
    declared: CameraAngleEnum | None,
    confidence: float,
) -> CameraAngleEnum:
    """选套规则：
    1. detected 是 face_on / down_the_line 且 confidence >= 0.7 → 用 detected
    2. detected 是 oblique 或 confidence < 0.7 → fallback 到 declared
    3. declared 也缺失 → 兜底 face_on（保守，后续 offset_deg 惩罚 confidence）
    """
    if detected in ("face_on", "down_the_line") and confidence >= DETECTION_CONFIDENCE_FALLBACK:
        return detected  # type: ignore[return-value]
    if declared is not None:
        return declared
    return "face_on"


# ============================================================
# 启发式检测（PoC v0.1，W18 ECS 标定后替换为 CNN）
# ============================================================


@dataclass(frozen=True)
class _PoseSummary:
    """从 PoseResult 抽取的几何摘要，供检测器使用。

    解耦原因：避免 camera_angle.py 直接依赖 numpy / PoseResult，便于纯 Python 单测。
    """

    left_shoulder_x: float
    right_shoulder_x: float
    left_hip_x: float
    right_hip_x: float
    head_x: float
    head_y: float
    valid_frame_ratio: float


def summarize_pose_for_angle(
    *,
    left_shoulder_x: float,
    right_shoulder_x: float,
    left_hip_x: float,
    right_hip_x: float,
    head_x: float,
    head_y: float,
    valid_frame_ratio: float = 1.0,
) -> _PoseSummary:
    """工厂函数：从外部输入（已聚合的关键点）构造 _PoseSummary。"""
    return _PoseSummary(
        left_shoulder_x=left_shoulder_x,
        right_shoulder_x=right_shoulder_x,
        left_hip_x=left_hip_x,
        right_hip_x=right_hip_x,
        head_x=head_x,
        head_y=head_y,
        valid_frame_ratio=valid_frame_ratio,
    )


def detect_camera_angle(summary: _PoseSummary) -> CameraAngleResult:
    """启发式机位检测 PoC。

    判定规则（v0.1，W18 ECS 标定后替换）：
    - 肩宽（|left_shoulder_x - right_shoulder_x|）大 → 正面 face_on
    - 肩宽小（侧身遮挡）→ down_the_line
    - 中间值 → oblique（中间态）

    offset_deg 估算：
    - face_on 标准：肩宽 ≈ 0.20-0.30（MediaPipe 归一化坐标）
    - dtl   标准：肩宽 ≈ 0.04-0.08
    - 偏离标准值按 cosine 拟合估算偏角（PoC，W18 标定）

    confidence：valid_frame_ratio × 肩宽稳定性近似
    """
    shoulder_width = abs(summary.left_shoulder_x - summary.right_shoulder_x)
    hip_width = abs(summary.left_hip_x - summary.right_hip_x)

    # PoC 阈值（W18 标定）
    FACE_ON_MIN_WIDTH = 0.18
    DTL_MAX_WIDTH = 0.09

    if shoulder_width >= FACE_ON_MIN_WIDTH:
        detected: DetectedAngleEnum = "face_on"
        # 偏角：以标准 face_on 肩宽 0.25 为基准，偏离按 cos 反演
        ideal = 0.25
        offset_cos = max(-1.0, min(1.0, shoulder_width / ideal))
        offset_deg = math.degrees(math.acos(offset_cos)) if offset_cos <= 1 else 0.0
    elif shoulder_width <= DTL_MAX_WIDTH:
        detected = "down_the_line"
        ideal = 0.06
        # dtl 时肩宽越大越偏角
        offset_deg = max(0.0, min(45.0, (shoulder_width - ideal) / ideal * 30.0))
    else:
        detected = "oblique"
        # 介于两者之间 → 估算到最近标准机位的偏角
        offset_to_face_on = abs(shoulder_width - 0.25) / 0.25 * 45.0
        offset_to_dtl = abs(shoulder_width - 0.06) / 0.06 * 30.0
        offset_deg = min(offset_to_face_on, offset_to_dtl)

    offset_deg = max(0.0, min(90.0, offset_deg))

    # confidence：valid_frame_ratio 加上 width/hip_width 一致性奖励
    width_consistency = 1.0 - min(
        1.0, abs(shoulder_width - hip_width) / max(shoulder_width, hip_width, 1e-6)
    )
    confidence = max(0.0, min(1.0, summary.valid_frame_ratio * (0.7 + 0.3 * width_consistency)))

    return CameraAngleResult(
        detected_angle=detected,
        offset_deg=offset_deg,
        confidence=confidence,
        declared_angle=None,  # 调用方 attach
        mismatch=False,
    )


def attach_declared(
    result: CameraAngleResult, declared_raw: str | None
) -> CameraAngleResult:
    """把用户声明 attach 到检测结果上 + 计算 mismatch。

    使用 frozen dataclass 的常见替换模式：返回新实例。
    """
    declared = normalize_camera_angle(declared_raw)
    mismatch = bool(
        declared is not None
        and result.detected_angle != declared
        and result.confidence >= DETECTION_CONFIDENCE_FALLBACK
        and result.detected_angle != "oblique"
    )
    return CameraAngleResult(
        detected_angle=result.detected_angle,
        offset_deg=result.offset_deg,
        confidence=result.confidence,
        declared_angle=declared,
        mismatch=mismatch,
    )


# ============================================================
# engine_warnings 生成（M7-02 联动）
# ============================================================


def angle_engine_warnings(result: CameraAngleResult) -> list[EngineWarning]:
    """根据检测结果生成 engine_warnings 条目。

    与 P2-M7-02 engine_warnings 框架对齐：
    - `camera_angle_large_offset`：>15° 偏角（kickoff §3.3 + AC-3）
    - `camera_angle_mismatch`：detected != declared（kickoff R-03）
    """
    warnings: list[EngineWarning] = []
    if result.offset_deg > OFFSET_HARD_THRESHOLD:
        warnings.append(
            EngineWarning(
                code="camera_angle_large_offset",
                level="warn",
                detail=(
                    f"offset_deg={result.offset_deg:.1f} > {OFFSET_HARD_THRESHOLD}; "
                    f"detected={result.detected_angle}"
                ),
            )
        )
    if result.mismatch:
        warnings.append(
            EngineWarning(
                code="camera_angle_mismatch",
                level="info",
                detail=(
                    f"detected={result.detected_angle} != declared={result.declared_angle}; "
                    f"conf={result.confidence:.2f}"
                ),
            )
        )
    return warnings


# ============================================================
# P2-M7-R1 / M7-04-UI · 从 PoseResult 推断机位（upload / pipeline 共用）
# ============================================================


def summarize_pose_result_for_angle(pose) -> _PoseSummary | None:  # PoseResult
    """从完整 PoseResult 聚合肩/髋/头几何，供 detect_camera_angle 使用。"""
    from app.pipeline.pose import (
        LANDMARK_LEFT_HIP,
        LANDMARK_LEFT_SHOULDER,
        LANDMARK_NOSE,
        LANDMARK_RIGHT_HIP,
        LANDMARK_RIGHT_SHOULDER,
    )

    if pose is None or pose.num_frames <= 0 or pose.valid_mask.sum() == 0:
        return None
    kp = pose.keypoints
    mask = pose.valid_mask
    valid = kp[mask]
    try:
        return summarize_pose_for_angle(
            left_shoulder_x=float(valid[:, LANDMARK_LEFT_SHOULDER, 0].mean()),
            right_shoulder_x=float(valid[:, LANDMARK_RIGHT_SHOULDER, 0].mean()),
            left_hip_x=float(valid[:, LANDMARK_LEFT_HIP, 0].mean()),
            right_hip_x=float(valid[:, LANDMARK_RIGHT_HIP, 0].mean()),
            head_x=float(valid[:, LANDMARK_NOSE, 0].mean()),
            head_y=float(valid[:, LANDMARK_NOSE, 1].mean()),
            valid_frame_ratio=float(pose.valid_frame_ratio),
        )
    except Exception:  # noqa: BLE001
        return None


def summarize_pose_address_window(pose, *, max_frames: int = 15) -> _PoseSummary | None:
    """detect-swings 等轻量路径：取视频前段 valid 帧均值（近似 address）。"""
    from app.pipeline.pose import (
        LANDMARK_LEFT_HIP,
        LANDMARK_LEFT_SHOULDER,
        LANDMARK_NOSE,
        LANDMARK_RIGHT_HIP,
        LANDMARK_RIGHT_SHOULDER,
    )

    if pose is None or pose.num_frames <= 0:
        return None
    indices = [i for i in range(min(max_frames, pose.num_frames)) if pose.valid_mask[i]]
    if not indices:
        return summarize_pose_result_for_angle(pose)
    kp = pose.keypoints[indices]
    return summarize_pose_for_angle(
        left_shoulder_x=float(kp[:, LANDMARK_LEFT_SHOULDER, 0].mean()),
        right_shoulder_x=float(kp[:, LANDMARK_RIGHT_SHOULDER, 0].mean()),
        left_hip_x=float(kp[:, LANDMARK_LEFT_HIP, 0].mean()),
        right_hip_x=float(kp[:, LANDMARK_RIGHT_HIP, 0].mean()),
        head_x=float(kp[:, LANDMARK_NOSE, 0].mean()),
        head_y=float(kp[:, LANDMARK_NOSE, 1].mean()),
        valid_frame_ratio=float(pose.valid_frame_ratio),
    )


def _detect_setup_angle(
    pose, setup_window: tuple[int, int], frame_aspect: float | None
) -> CameraAngleResult | None:
    """按准备姿势估计机位。偏角用于拍摄提示，不代表标定后的相机旋转角。"""
    import numpy as np

    from app.pipeline.pose import (
        LANDMARK_LEFT_HIP,
        LANDMARK_LEFT_SHOULDER,
        LANDMARK_RIGHT_HIP,
        LANDMARK_RIGHT_SHOULDER,
        MIN_PER_FRAME_CONFIDENCE,
    )

    if pose is None or not frame_aspect or not math.isfinite(frame_aspect) or frame_aspect <= 0:
        return None
    start, end = setup_window
    window = slice(max(0, start), min(pose.num_frames, end + 1))
    count = window.stop - window.start
    if count < 3:
        return None

    joints = [LANDMARK_LEFT_SHOULDER, LANDMARK_RIGHT_SHOULDER, LANDMARK_LEFT_HIP, LANDMARK_RIGHT_HIP]
    points = pose.keypoints[window, joints]
    visibility = pose.visibility[window, joints].min(axis=1)
    usable = (
        pose.valid_mask[window]
        & np.isfinite(points).all(axis=(1, 2))
        & np.isfinite(visibility)
        & (visibility >= MIN_PER_FRAME_CONFIDENCE)
    )
    # x、z 以画面宽度为单位，y 以高度为单位。统一尺度后再计算投影比例。
    points = points[usable] * [frame_aspect, 1.0, frame_aspect]
    shoulders = points[:, 0] - points[:, 1]
    hips = points[:, 2] - points[:, 3]
    torso = np.linalg.norm(points[:, :2, :2].mean(axis=1) - points[:, 2:, :2].mean(axis=1), axis=1)
    # 正侧拍时 x 可重合，保留有深度差的肩髋，排除完全退化的点对。
    distinct = (
        (torso > 1e-6)
        & (np.hypot(shoulders[:, 0], shoulders[:, 2]) > 1e-6)
        & (np.hypot(hips[:, 0], hips[:, 2]) > 1e-6)
    )
    if distinct.sum() < 3:
        return None

    # 以正面肩宽、髋宽约为躯干长度的 0.8、0.5 倍作为启发式参考。
    # 每帧独立取绝对宽度，避免镜像或左右标签交换导致相消。
    widths = np.column_stack((shoulders[distinct, 0], hips[distinct, 0]))
    ratios = np.abs(widths) / torso[distinct, None] / [0.8, 0.5]
    projected = np.minimum(ratios, 1.0)
    # 肩髋方向冲突或躯干严重缩短时，不把该帧作为机位证据。
    agree = (ratios.max(axis=1) <= 2.0) & (np.abs(projected[:, 0] - projected[:, 1]) <= 0.3)
    if agree.sum() < 3:
        return None
    values = projected[agree].mean(axis=1)
    projection = float(np.median(values))
    stable = np.abs(values - projection) <= 0.15
    confidence = float(visibility[usable][distinct][agree][stable].sum()) / count
    if confidence < DETECTION_CONFIDENCE_FALLBACK:
        return None

    # 投影从 0（侧面）连续过渡到 1（正面），两端的提示偏角均为 0。
    angle = math.degrees(math.atan2(projection, 1.0 - projection))
    offset = min(angle, 90.0 - angle)
    detected: DetectedAngleEnum = "oblique"
    if offset <= OFFSET_HARD_THRESHOLD:
        detected = "face_on" if angle > 45.0 else "down_the_line"
    return CameraAngleResult(detected, offset, min(confidence, 1.0), None, False)


def infer_camera_angle_from_pose(
    pose,
    *,
    declared_raw: str | None = None,
    use_address_window: bool = False,
    setup_window: tuple[int, int] | None = None,
    frame_aspect: float | None = None,
) -> CameraAngleResult:
    """准备窗口为闭区间，frame_aspect 为转正后的宽/高。未传窗口时兼容旧入口。"""
    if setup_window is not None:
        detected = _detect_setup_angle(pose, setup_window, frame_aspect)
    else:
        summary = summarize_pose_address_window(pose) if use_address_window else summarize_pose_result_for_angle(pose)
        detected = detect_camera_angle(summary) if summary is not None else None
    if detected is None:
        detected = CameraAngleResult("oblique", 0.0, 0.0, None, False)
    return attach_declared(detected, declared_raw)


def suggested_camera_angle_for_upload(result: CameraAngleResult) -> str | None:
    """上传后给客户端的默认机位；低置信或 oblique 时不强行推荐。"""
    if result.confidence < DETECTION_CONFIDENCE_FALLBACK:
        return None
    if result.detected_angle in ("face_on", "down_the_line"):
        return result.detected_angle
    return None
