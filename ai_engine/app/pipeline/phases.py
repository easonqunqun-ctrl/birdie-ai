"""W6-T2：挥杆阶段分割（rule-based）。

输入 `PoseResult`，输出六阶段的起止帧 + 关键帧 + 挥杆方向（左撇子/右撇子）。

算法（docs/05 §2.4 · MVP 规则引擎）
-----------------------------------
1. **挥杆活跃区间检测**：以 **lead_wrist**（主手腕）的帧间位移速度做"起势 / 收势"判定，
   速度首次超过 MIN_MOTION_SPEED 的帧 = swing_start；此后速度连续低于阈值一段时间 =
   swing_end（避免把握杆前的小抖动当成起势）
2. **Impact 帧**：可见腕部在上杆和收杆两个高位之间经过的低点，近似击球区。
3. **Top 帧**：在击球前找腕部最高点，有平台时取停顿末端，避免把高收杆当成顶点。
4. **Setup 帧**：挥杆区间开始前最近的"静止窗"结束位置（取 swing_start 前一帧即可，MVP 简化）
5. **Follow-through 帧**：swing_end
6. Backswing = [setup, top)；Downswing = [top, impact)；Follow-through = [impact, follow_end]

Handedness（左右手）
-------------------
- 分段按每只腕可见时的运动范围选择跟踪腕，确定候选后只在该段内比较。
- V2 正面机位再用选中杆的准备位和上杆方向校正。右手挥杆前导侧为左，反之为右。

退化 & 鲁棒性
-----------
- 视频太短（< 1.5s）或无明显速度峰 → 抛 `NoSwingError`
- 关键点 visibility 差的帧用 **valid_mask 屏蔽**，速度计算跳过它们
- 多杆探测要求同一手腕在相邻帧可见且有足够运动，避免仅由遮挡跳点生成挥杆。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

import numpy as np

from app.errors import NoSwingError
from app.pipeline.constants import PHASE_ORDER
from app.pipeline.pose import (
    LANDMARK_LEFT_SHOULDER,
    LANDMARK_LEFT_WRIST,
    LANDMARK_RIGHT_SHOULDER,
    LANDMARK_RIGHT_WRIST,
    MIN_PER_FRAME_CONFIDENCE,
    MOTION_REFERENCE_FPS,
    PoseResult,
)

log = logging.getLogger("ai_engine.phases")


# ==================== 阈值 ====================

# 1/30 秒等效位移速度阈值（归一化坐标）
MIN_MOTION_SPEED = 0.008

# 速度跌破阈值持续多少帧视为挥杆结束
SWING_END_IDLE_FRAMES = 8

# 挥杆最小帧数（0.5s @30fps；低于这个视频里大概率不是挥杆）
MIN_SWING_FRAMES = 15


# ==================== 数据结构 ====================


@dataclass
class PhaseInfo:
    """单个阶段的时间区间。

    Attributes:
        start_frame: 起始帧号（包含）
        end_frame: 结束帧号（包含）
        key_frame: 阶段的"代表帧"（用于抓取关键帧图用）
    """

    start_frame: int
    end_frame: int
    key_frame: int

    def start_time(self, fps: float) -> float:
        return self.start_frame / fps

    def end_time(self, fps: float) -> float:
        return self.end_frame / fps


@dataclass
class PhaseSegmentResult:
    """六阶段分割输出。

    Attributes:
        phases: dict[phase_key, PhaseInfo]；key 与 `PHASE_ORDER` 一致
        swing_start / swing_end: 挥杆活跃区间（不含 setup 前置和 follow 后置）
        top_frame / impact_frame: 关键帧
        handedness: "right"（右撇子）/ "left"
        lead_wrist_idx / lead_shoulder_idx: 前导侧的关键点编号
        fps: 帧率，便于调用方转秒
    """

    phases: dict[str, PhaseInfo]
    swing_start: int
    swing_end: int
    top_frame: int
    impact_frame: int
    handedness: Literal["right", "left"]
    lead_wrist_idx: int
    lead_shoulder_idx: int
    fps: float


# ==================== 辅助函数 ====================


def _wrist_speed(pose: PoseResult, wrist_idx: int) -> np.ndarray:
    """优先跟踪腕，仅在相邻两帧内同一腕都可见时取其位移。"""
    seen = _visible_wrists(pose)
    xy = pose.keypoints[:, [LANDMARK_LEFT_WRIST, LANDMARK_RIGHT_WRIST], :2]
    # 两腕各自差分后再选择，避免遮挡切换时把两手之间的距离当作运动。
    steps = np.diff(np.where(seen[..., None], xy, 0.0), axis=0)
    both = seen[1:] & seen[:-1]
    primary = 0 if wrist_idx == LANDMARK_LEFT_WRIST else 1
    distance = np.where(both, np.linalg.norm(steps, axis=2), 0.0)
    speeds = np.zeros(pose.num_frames, dtype=np.float32)
    step = np.where(both[:, primary], distance[:, primary], distance[:, 1 - primary])
    speeds[1:] = step * (pose.fps / MOTION_REFERENCE_FPS)
    return speeds


def _visible_wrists(pose: PoseResult, frames: slice = slice(None)) -> np.ndarray:
    """整帧有效不代表双腕都可见。范围比较、运动证据与高度计算共用此口径。"""
    wrists = [LANDMARK_LEFT_WRIST, LANDMARK_RIGHT_WRIST]
    xy = pose.keypoints[frames, wrists, :2]
    vis = pose.visibility[frames, wrists]
    return (
        pose.valid_mask[frames, None]
        & np.isfinite(vis)
        & (vis >= MIN_PER_FRAME_CONFIDENCE)
        & np.isfinite(xy).all(axis=2)
        & (xy != 0).any(axis=2)
    )


def _choose_lead_side(
    pose: PoseResult, window: tuple[int, int] | None = None
) -> tuple[Literal["right", "left"], int, int]:
    """按可见轨迹选择跟踪腕。手别只是初值，正面 V2 会按选中杆复核。"""
    frames = slice(None) if window is None else slice(window[0], window[1] + 1)
    seen = _visible_wrists(pose, frames)
    spans = []
    for side, wrist in enumerate((LANDMARK_LEFT_WRIST, LANDMARK_RIGHT_WRIST)):
        xy = pose.keypoints[frames, wrist, :2][seen[:, side]]
        spans.append(float(np.linalg.norm(np.ptp(xy, axis=0))) if len(xy) >= 2 else 0.0)
    if spans[0] >= spans[1]:
        return "right", LANDMARK_LEFT_WRIST, LANDMARK_LEFT_SHOULDER
    return "left", LANDMARK_RIGHT_WRIST, LANDMARK_RIGHT_SHOULDER


def _find_active_window(speeds: np.ndarray) -> tuple[int, int]:
    """在速度序列里找挥杆活跃区间。

    算法：
    - swing_start：速度首次超过 MIN_MOTION_SPEED 的帧
    - swing_end：之后最后一个速度 > MIN_MOTION_SPEED 的帧（允许中间波谷，因为顶点瞬间速度会接近 0）
    - 要求 swing_end - swing_start >= MIN_SWING_FRAMES

    Returns:
        (swing_start, swing_end)；失败返回 (-1, -1)
    """
    active = speeds > MIN_MOTION_SPEED
    if not active.any():
        return -1, -1

    active_indices = np.where(active)[0]
    start = int(active_indices[0])
    end = int(active_indices[-1])

    if end - start < MIN_SWING_FRAMES:
        return -1, -1
    return start, end


def _visible_wrist_y(pose: PoseResult) -> np.ndarray:
    """双手同握一根杆，侧拍常只能看清其中一只。缺测处不补造高度。"""
    wrists = [LANDMARK_LEFT_WRIST, LANDMARK_RIGHT_WRIST]
    y = pose.keypoints[:, wrists, 1]
    vis = pose.visibility[:, wrists]
    usable = _visible_wrists(pose)
    weights = np.where(usable, vis, 0.0)
    total = weights.sum(axis=1)
    return np.divide(
        (np.where(usable, y, 0.0) * weights).sum(axis=1),
        total,
        out=np.full(len(y), np.nan),
        where=total > 0,
    )


def sustained_top_window(pose: PoseResult, phases: PhaseSegmentResult) -> slice | None:
    """同一只可见腕在高位横纵都稳定。顶点略晚时向前找，绝不跨到下杆。"""
    top = phases.top_frame
    if not 0 <= phases.swing_start < top < phases.impact_frame < pose.num_frames:
        return None
    wrists = [LANDMARK_LEFT_WRIST, LANDMARK_RIGHT_WRIST]
    xy = pose.keypoints[:, wrists, :2]
    valid = pose.valid_mask[:, None] & (pose.visibility[:, wrists] >= 0.5) & np.isfinite(xy).all(axis=2)
    # 优先最近且较长的稳定窗口。交换左右标签不能改变取样区间。
    for end in range(top, top - round(pose.fps / 15) - 1, -1):
        for duration in (0.5, 0.4):
            start = end - max(3, round(pose.fps * duration))
            if start <= phases.swing_start:
                continue
            window = slice(start, end + 1)
            for side in range(2):
                seen = valid[window, side]
                if seen.mean() < 0.8 or not valid[phases.impact_frame, side]:
                    continue
                sample = xy[window, side][seen]
                rise = xy[phases.impact_frame, side, 1] - np.median(sample[:, 1])
                if rise >= 0.08 and np.ptp(sample, axis=0).max() <= 0.15 * rise:
                    return window
    return None


def has_sustained_top_hold(pose: PoseResult, phases: PhaseSegmentResult) -> bool:
    """长时间持顶的练习没有连续节奏。"""
    return sustained_top_window(pose, phases) is not None


def _wrist_turns(y: np.ndarray, start: int, end: int, fps: float) -> tuple[int, int] | None:
    """寻找高位→低位→高位的完整转折。y 向下增加，击球点必须两侧都有高位支撑。"""
    indices = np.flatnonzero(np.isfinite(y[start : end + 1])) + start
    if len(indices) < 7:
        return None
    h = y[indices]
    # 每个候选低点相对于左右两侧高点的落差。选两侧都明显的一处。
    before = np.minimum.accumulate(h)
    after = np.minimum.accumulate(h[::-1])[::-1]
    prominence = h - np.maximum(before, after)
    bottom = int(np.argmax(prominence))
    if prominence[bottom] < 0.06 or bottom < 3 or bottom >= len(h) - 2:
        return None
    peak = int(np.argmin(h[:bottom]))
    if h[0] - h[peak] < 0.06 or bottom - peak < 2:
        return None
    # 顶点长停顿时取转入下杆的一端。短转向仍保留原最高点，避免平移正常顶点。
    delta = h[bottom] - h[peak]
    near_top = np.flatnonzero(h[peak:bottom] <= h[peak] + 0.1 * delta) + peak
    last = int(near_top[-1])
    if indices[last] - indices[peak] >= round(0.4 * fps) and bottom - last >= 2:
        # 持顶时短暂只见一只手，双腕均值会产生小台阶。仍须整体稳定且没有中途落杆。
        excursion = (h[peak : last + 1] - h[peak]) / delta
        if np.mean(excursion <= 0.15) >= 0.9 and np.max(excursion) <= 0.25:
            peak = last
    return int(indices[peak]), int(indices[bottom])


def _event_frames(
    pose: PoseResult, speeds: np.ndarray, wrist: int, start: int, end: int, y: np.ndarray
) -> tuple[int, int]:
    # 主腕高度和速度估计。先检查原始位置，不能让越界保护掩盖高收杆误判。
    window = slice(start, end + 1)
    seen = _visible_wrists(pose, window)[:, 0 if wrist == LANDMARK_LEFT_WRIST else 1]
    h = np.where(seen, pose.keypoints[window, wrist, 1], y[window])
    top = start + int(np.argmin(np.where(np.isfinite(h), h, np.inf)))
    turns = _wrist_turns(y, start, end, pose.fps)
    if turns is not None:
        turn, bottom = turns
        # 两种顶点相符且峰速在下杆区间时保留原标尺。收杆更高、长停顿、
        # 遮挡跳点或峰速落在收杆时，使用双腕可信轨迹确定的顺序。
        peak = top + int(np.argmax(speeds[top : end + 1]))
        if (
            abs(top - turn) > max(1, round(pose.fps * 0.1))
            or not top < peak <= bottom
            or pose.visibility[top, wrist] < 0.5
            or pose.visibility[peak, wrist] < 0.5
        ):
            return turns
    if top <= start:
        top = start + max(1, (end - start) // 3)
    if top >= end - 2:
        top = end - max(2, (end - start) // 5)
    impact = top + int(np.argmax(speeds[top : end + 1]))
    return top, max(top + 1, impact)


# ==================== 主入口 ====================


def segment_phases(
    pose: PoseResult,
    *,
    swing_window: tuple[int, int] | None = None,
) -> PhaseSegmentResult:
    """对姿态时序做六阶段分割。

    Args:
        pose: 来自 ``estimate_poses`` 的 PoseResult
        swing_window: P2-M7-13 多挥识别后注入 ``(swing_start, swing_end)``；``None`` 则自动检测。

    Returns:
        PhaseSegmentResult

    Raises:
        NoSwingError: 无明显挥杆动作（手腕速度全程低于阈值，或活跃区过短）
    """
    fps = pose.fps
    num_frames = pose.num_frames

    if num_frames < MIN_SWING_FRAMES:
        raise NoSwingError(
            f"视频帧数 {num_frames} < 最小挥杆帧数 {MIN_SWING_FRAMES}",
            user_message="视频太短，请录制完整的挥杆动作",
        )

    # 1. 主手选择
    handedness, lead_wrist_idx, lead_shoulder_idx = _choose_lead_side(pose, swing_window)
    log.info(
        "handedness_detected",
        extra={"handedness": handedness, "lead_wrist_idx": lead_wrist_idx},
    )

    # 2. 手腕速度 + 活跃区间
    speeds = _wrist_speed(pose, lead_wrist_idx)
    if swing_window is not None:
        swing_start, swing_end = swing_window
        if swing_end - swing_start < MIN_SWING_FRAMES:
            raise NoSwingError(
                f"指定挥杆窗口过短 {swing_end - swing_start} < {MIN_SWING_FRAMES}",
                user_message="未检测到完整挥杆动作",
            )
    else:
        swing_start, swing_end = _find_active_window(speeds)
    if swing_start < 0:
        raise NoSwingError(
            "未检测到明显挥杆动作（手腕速度全程低于阈值）",
            user_message="未检测到挥杆动作，请确保动作完整",
        )

    top_frame, impact_frame = _event_frames(
        pose, speeds, lead_wrist_idx, swing_start, swing_end, _visible_wrist_y(pose)
    )

    # 5. Setup / Follow 的端点：
    #    swing_start 之前最多取 0.5s（fps*0.5 帧）做 setup 准备帧段
    setup_pre_frames = int(round(fps * 0.5))
    setup_start = max(0, swing_start - setup_pre_frames)
    setup_end = max(setup_start, swing_start - 1)

    follow_post_frames = int(round(fps * 0.5))
    follow_end = min(num_frames - 1, swing_end + follow_post_frames)

    # 6. 组装 PhaseInfo。约定 end_frame 是闭区间末尾；Backswing 止于 top_frame-1 等。
    phases: dict[str, PhaseInfo] = {}
    phases["setup"] = PhaseInfo(
        start_frame=setup_start,
        end_frame=setup_end if setup_end > setup_start else setup_start,
        key_frame=setup_end if setup_end > setup_start else setup_start,
    )
    phases["backswing"] = PhaseInfo(
        start_frame=swing_start,
        end_frame=max(swing_start, top_frame - 1),
        key_frame=(swing_start + top_frame) // 2,
    )
    phases["top"] = PhaseInfo(
        start_frame=top_frame,
        end_frame=top_frame,
        key_frame=top_frame,
    )
    phases["downswing"] = PhaseInfo(
        start_frame=min(top_frame + 1, impact_frame),
        end_frame=max(top_frame + 1, impact_frame - 1),
        key_frame=(top_frame + impact_frame) // 2,
    )
    phases["impact"] = PhaseInfo(
        start_frame=impact_frame,
        end_frame=impact_frame,
        key_frame=impact_frame,
    )
    phases["follow_through"] = PhaseInfo(
        start_frame=min(impact_frame + 1, swing_end),
        end_frame=follow_end,
        key_frame=min(impact_frame + 1 + (follow_end - impact_frame) // 2, follow_end),
    )

    # sanity check
    assert set(phases.keys()) == set(PHASE_ORDER), "phases 键集与 PHASE_ORDER 不匹配"

    log.info(
        "phases_done",
        extra={
            "swing_start": swing_start,
            "swing_end": swing_end,
            "top_frame": top_frame,
            "impact_frame": impact_frame,
            "handedness": handedness,
            "fps": fps,
        },
    )

    return PhaseSegmentResult(
        phases=phases,
        swing_start=swing_start,
        swing_end=swing_end,
        top_frame=top_frame,
        impact_frame=impact_frame,
        handedness=handedness,
        lead_wrist_idx=lead_wrist_idx,
        lead_shoulder_idx=lead_shoulder_idx,
        fps=fps,
    )
