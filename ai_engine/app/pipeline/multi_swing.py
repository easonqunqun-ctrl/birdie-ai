"""P2-M7-13 · 试挥 / 多挥杆识别（启发式，纯逻辑）。

基于 lead 腕速度时序切分多段活跃窗口，判别试挥（速度峰低 / follow 不完整），
默认选第一段非试挥；>5 段抛 ``MultiSwingOverflowError``（50122）。

客户端 select-swing UI / 缩略图生成挂 M10（wait-for-triggers）；本模块供
``real_pipeline`` full_swing 路径集成。

详 ``docs/release-notes/p2-m7-13-multi-swing-detection-kickoff.md`` §3。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np

from app.errors import MultiSwingOverflowError, NoSwingError
from app.pipeline.phases import (
    MIN_MOTION_SPEED,
    MIN_SWING_FRAMES,
    SWING_END_IDLE_FRAMES,
    PhaseSegmentResult,
    _choose_lead_side,
    _event_frames,
    _visible_wrist_y,
    _wrist_speed,
    _wrist_turns,
    segment_phases,
)
from app.pipeline.pose import MOTION_REFERENCE_FPS, PoseResult

log = logging.getLogger("ai_engine.multi_swing")

MAX_SWING_CANDIDATES = 5
# 两段之间 idle 少于该帧数 → 视为同一挥杆在顶点波谷被误切（真·多次挥杆间通常 ≥30 帧）
MIN_INTER_SWING_IDLE_FRAMES = 20
# 候选峰速 < 全局峰速 × 此比例 → 试挥（kickoff §3.3 启发式）
PRACTICE_SPEED_RATIO = 0.55
# follow 段长度 < backswing × 此比例 → follow 不完整，倾向试挥
PRACTICE_FOLLOW_RATIO = 0.30
# 候选时长过短（秒）→ 噪声段（常被误标试挥且 UI 显示 0:00–0:00），丢弃
MIN_CANDIDATE_DURATION_SEC = 0.6
# 至少三个不同的帧间速度有可见手腕支撑，单帧跳点最多影响相邻两次位移。
MIN_VISIBLE_MOTION_FRAMES = 3


def _min_candidate_frames(fps: float, min_duration_sec: float = MIN_CANDIDATE_DURATION_SEC) -> int:
    rate = float(fps) if fps and fps > 1e-6 else 30.0
    return max(MIN_SWING_FRAMES, int(min_duration_sec * rate))


def filter_short_candidates(
    candidates: list[SwingCandidate],
    fps: float,
    *,
    min_duration_sec: float = MIN_CANDIDATE_DURATION_SEC,
) -> list[SwingCandidate]:
    """丢掉时长不足的伪段（find_swing_windows 的帧下限在高 fps 下仍可能 < 0.6s）。"""
    min_frames = _min_candidate_frames(fps, min_duration_sec)
    return [c for c in candidates if (c.end_frame - c.start_frame) >= min_frames]


@dataclass
class SwingCandidate:
    """单段挥杆候选（kickoff §3.2）。"""

    start_frame: int
    end_frame: int
    is_practice: bool
    confidence: float
    speed_peak: float
    top_frame: int
    impact_frame: int

    def to_dict(self, fps: float) -> dict:
        return {
            "start_frame": self.start_frame,
            "end_frame": self.end_frame,
            "is_practice": self.is_practice,
            "confidence": round(self.confidence, 3),
            "start_time_sec": round(self.start_frame / fps, 2),
            "end_time_sec": round(self.end_frame / fps, 2),
        }


def find_swing_windows(
    speeds: np.ndarray,
    *,
    min_speed: float = MIN_MOTION_SPEED,
    min_frames: int = MIN_SWING_FRAMES,
    gap_frames: int = SWING_END_IDLE_FRAMES,
) -> list[tuple[int, int]]:
    """从速度序列切分多个活跃窗口（帧间 idle ≥ gap_frames 断开）。"""
    n = len(speeds)
    windows: list[tuple[int, int]] = []
    in_window = False
    start = 0
    gap = 0
    for i in range(n):
        if speeds[i] > min_speed:
            if not in_window:
                start = i
                in_window = True
            gap = 0
        elif in_window:
            gap += 1
            if gap >= gap_frames:
                end = i - gap
                if end - start >= min_frames:
                    windows.append((start, end))
                in_window = False
                gap = 0
    if in_window:
        end = n - 1
        while end > start and speeds[end] <= min_speed:
            end -= 1
        if end - start >= min_frames:
            windows.append((start, end))
    return windows


def merge_intr_swing_split_windows(
    windows: list[tuple[int, int]],
    *,
    min_inter_swing_idle: int = MIN_INTER_SWING_IDLE_FRAMES,
) -> list[tuple[int, int]]:
    """合并因顶点速度波谷误切开的相邻窗口，保留真·多次挥杆间的长 idle 分界。"""
    if len(windows) <= 1:
        return windows
    merged: list[tuple[int, int]] = [windows[0]]
    for start, end in windows[1:]:
        prev_start, prev_end = merged[-1]
        gap = start - prev_end - 1
        if gap < min_inter_swing_idle:
            merged[-1] = (prev_start, end)
        else:
            merged.append((start, end))
    return merged


def _join_top_holds(
    windows: list[tuple[int, int]], y: np.ndarray, fps: float
) -> list[tuple[int, int]]:
    """只连接停在高位的上杆和紧随的下杆。回到准备姿势或已完成一挥时保留分界。"""
    merged = []
    for start, end in windows:
        if merged:
            prev, stop = merged[-1]
            hold = y[stop : start + 1]
            if len(hold) <= round(1.5 * fps) and np.isfinite(hold).mean() >= 0.8:
                high = float(np.nanmedian(hold))
                rise = y[prev] - high
                if (
                    rise >= 0.08
                    and np.nanmax(hold) - np.nanmin(hold) <= 0.25 * rise
                    and _wrist_turns(y, prev, stop, fps) is None
                ):
                    turns = _wrist_turns(y, prev, end, fps)
                    if turns and stop - round(0.15 * fps) <= turns[0] < start + round(0.15 * fps) and turns[1] > start:
                        merged[-1] = (prev, end)
                        continue
        merged.append((start, end))
    return merged


def _analyze_window(
    speeds: np.ndarray,
    pose: PoseResult,
    wrist_y: np.ndarray,
    window: tuple[int, int],
    lead_wrist_idx: int,
    global_peak: float,
) -> SwingCandidate:
    start, end = window
    seg_speeds = speeds[start : end + 1]
    peak = float(np.max(seg_speeds))

    # 候选与最终分段按同一杆选腕，保留全片统一的峰速标尺用于试挥比较。
    _, wrist, _ = _choose_lead_side(pose, window)
    timing_speeds = speeds if wrist == lead_wrist_idx else _wrist_speed(pose, wrist)
    top_frame, impact_frame = _event_frames(pose, timing_speeds, wrist, start, end, wrist_y)

    backswing_len = max(1, top_frame - start)
    follow_len = max(0, end - impact_frame)
    incomplete_follow = follow_len < backswing_len * PRACTICE_FOLLOW_RATIO
    low_peak = peak < global_peak * PRACTICE_SPEED_RATIO
    # 峰速明显低于全局峰 → 试挥；follow 不完整仅在与峰速偏低同时成立时加强判定
    is_practice = low_peak or (incomplete_follow and peak < global_peak * 0.80)

    conf = min(0.95, 0.55 + (peak / (global_peak + 1e-8)) * 0.4)
    if is_practice:
        conf = min(conf, 0.88)

    return SwingCandidate(
        start_frame=start,
        end_frame=end,
        is_practice=is_practice,
        confidence=conf,
        speed_peak=peak,
        top_frame=top_frame,
        impact_frame=impact_frame,
    )


def _detect_with_fallback(
    pose: PoseResult,
) -> tuple[list[SwingCandidate], tuple[int, int] | None]:
    """预览和正式分析共用检测结果。时长不足时，只在同一个有效窗口内回退。"""
    _, lead_wrist_idx, _ = _choose_lead_side(pose)
    speeds = _wrist_speed(pose, lead_wrist_idx)

    # 短暂遮挡可能把上杆切成不足 0.5 秒的前半段。先分别核实运动，再合并检查时长。
    fps = float(pose.fps or MOTION_REFERENCE_FPS)
    scale = fps / MOTION_REFERENCE_FPS
    gap_frames = max(1, round(SWING_END_IDLE_FRAMES * scale))
    active = speeds > MIN_MOTION_SPEED
    supported = [
        (start, end)
        for start, end in find_swing_windows(speeds, min_frames=0, gap_frames=gap_frames)
        if active[start : end + 1].sum() >= MIN_VISIBLE_MOTION_FRAMES
    ]
    if not supported:
        return [], None

    wrist_y = _visible_wrist_y(pose)
    windows = merge_intr_swing_split_windows(
        supported, min_inter_swing_idle=max(1, round(MIN_INTER_SWING_IDLE_FRAMES * scale)),
    )
    merged = _join_top_holds(windows, wrist_y, fps)
    min_duration = _min_candidate_frames(fps)
    windows = [(start, end) for start, end in merged if end - start >= min_duration]
    if not windows:
        # 高帧率下单杆可能满足分段帧数而未达候选时长。不能把相隔很远的跳点拼成一杆。
        start, end = max(merged, key=lambda w: w[1] - w[0])
        return [], (start, end) if end - start >= MIN_SWING_FRAMES else None
    peaks = [float(np.max(speeds[s : e + 1])) for s, e in windows]
    global_peak = max(peaks)

    candidates = [
        _analyze_window(speeds, pose, wrist_y, w, lead_wrist_idx, global_peak) for w in windows
    ]
    log.info(
        "multi_swing_detected",
        extra={"count": len(candidates), "practice": sum(c.is_practice for c in candidates)},
    )
    return candidates, None


def detect_swing_candidates(pose: PoseResult) -> list[SwingCandidate]:
    """检测视频中全部挥杆候选段。"""
    return _detect_with_fallback(pose)[0]


def default_swing_index(candidates: list[SwingCandidate]) -> int:
    """默认选第一段非试挥；全是试挥则选第一段（kickoff R-04）。"""
    for i, c in enumerate(candidates):
        if not c.is_practice:
            return i
    return 0


def resolve_swing_selection(
    candidates: list[SwingCandidate],
    selected_swing_index: int | None,
) -> tuple[int, SwingCandidate]:
    """解析用户选择或默认段；>5 段抛 50122。"""
    if len(candidates) > MAX_SWING_CANDIDATES:
        raise MultiSwingOverflowError(
            f"检测到 {len(candidates)} 段挥杆，超过上限 {MAX_SWING_CANDIDATES}"
        )
    if not candidates:
        raise NoSwingError(
            "未检测到挥杆候选段",
            user_message="未检测到挥杆动作，请确保动作完整",
        )
    if len(candidates) == 1:
        return 0, candidates[0]

    if selected_swing_index is not None:
        if not (0 <= selected_swing_index < len(candidates)):
            idx = default_swing_index(candidates)
            log.warning(
                "selected_swing_index_out_of_range",
                extra={"requested": selected_swing_index, "fallback": idx},
            )
        else:
            idx = selected_swing_index
    else:
        idx = default_swing_index(candidates)

    return idx, candidates[idx]


def segment_phases_with_multi_swing(
    pose: PoseResult,
    *,
    selected_swing_index: int | None = None,
) -> tuple[PhaseSegmentResult, list[SwingCandidate], int]:
    """多挥识别 + 对选中段做六阶段分割。

    Returns:
        (phases, all_candidates, selected_index)
    """
    candidates, fallback = _detect_with_fallback(pose)
    if not candidates:
        if fallback is None and pose.num_frames >= MIN_SWING_FRAMES:
            raise NoSwingError(
                "缺少可见手腕的连续运动证据",
                user_message="未检测到明显挥杆动作，请确保动作完整",
            )
        phases = segment_phases(pose, swing_window=fallback)
        return phases, [], 0

    idx, chosen = resolve_swing_selection(candidates, selected_swing_index)
    phases = segment_phases(
        pose,
        swing_window=(chosen.start_frame, chosen.end_frame),
    )
    return phases, candidates, idx


def multi_swing_engine_warning(
    candidates: list[SwingCandidate], selected_index: int, fps: float
) -> dict | None:
    """多段时生成 engine_warning 文案（单段返回 None）。"""
    if len(candidates) <= 1:
        return None
    n = len(candidates)
    seg_no = selected_index + 1
    practice_n = sum(1 for c in candidates if c.is_practice)
    detail = (
        f"检测到 {n} 段挥杆（{practice_n} 段试挥），"
        f"已自动选择第 {seg_no} 段进行分析"
    )
    return {"code": "multi_swing_auto_selected", "level": "info", "detail": detail}
