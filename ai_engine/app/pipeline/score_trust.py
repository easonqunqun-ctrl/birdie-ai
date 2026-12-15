"""可信度量与 overall 校准：拉开「可测好挥杆」与「低可信噪音片」的分差。"""

from __future__ import annotations

from dataclasses import dataclass

from app.pipeline.constants import FEATURES, FEATURES_BY_PHASE
from app.pipeline.feature_measurability import (
    MIN_MEASURABILITY_TO_SCORE,
    WARN_ANGLE_LIMITED_SCORING,
    WARN_ROTATION_SANITY,
    measurability,
)

WARN_SCORE_LOW_TRUST = "score_low_trust"
LOW_TRUST_THRESHOLD = 0.52

# 计分时低于此 confidence 的特征不参与（与 measurability 并列）
MIN_FEATURE_CONFIDENCE_TO_SCORE = 0.42
CORE_TRUST_THRESHOLD = 0.50
COVERAGE_THRESHOLD = 0.45

CORE_PHASES = ("downswing", "impact")
CORE_FEATURES = (
    "downswing_sequence",
    "wrist_release_timing",
    "wrist_release_angle",
    "spine_angle_impact_delta",
    "tempo_ratio",
)


@dataclass(frozen=True)
class TrustMetrics:
    core_confidence: float
    measurable_ratio: float
    scored_feature_count: int
    core_evidence: float
    weaker_core_phase: float


def _supported(name: str, camera_angle: str | None) -> bool:
    # 在真实 V2 中，正面不提取矢状面站位角度。
    if camera_angle == "face_on" and name in {"spine_angle_setup", "knee_flexion_setup"}:
        return False
    return measurability(name, camera_angle) >= MIN_MEASURABILITY_TO_SCORE


def supported_confidences(
    feature_confidences: dict[str, float], camera_angle: str | None
) -> dict[str, float]:
    """仅排除机位本身不支持的维度。看不清的可测项仍以其实际置信度计入。"""
    return {
        name: value for name, value in feature_confidences.items()
        if _supported(name, camera_angle)
    }


def confidence_warnings(warnings: list[str], camera_angle: str | None) -> list[str]:
    """仅供计算整片可信度。报告仍保留机位提示，正面转体异常仍扣可信度。"""
    ignored = {WARN_ANGLE_LIMITED_SCORING}
    if camera_angle == "down_the_line":
        ignored.add(WARN_ROTATION_SANITY)
    return [warning for warning in warnings if warning not in ignored]


def compute_trust_metrics(
    feature_confidences: dict[str, float] | None,
    *,
    camera_angle: str | None,
) -> TrustMetrics:
    possible = [f["name"] for f in FEATURES if _supported(f["name"], camera_angle)]
    if feature_confidences is None:
        return TrustMetrics(0.75, 1.0, len(possible), 4.0, 0.75)

    supported = supported_confidences(feature_confidences, camera_angle)
    core_vals = [supported[n] for n in CORE_FEATURES if n in supported]
    values = [supported.get(name, 0.0) for name in possible]
    core_phases = [
        [supported.get(f["name"], 0.0) for f in FEATURES_BY_PHASE[phase]]
        for phase in CORE_PHASES
    ]
    return TrustMetrics(
        core_confidence=sum(core_vals) / len(core_vals) if core_vals else 0.0,
        measurable_ratio=sum(feature_support(v) for v in values) / len(possible) if possible else 0.0,
        scored_feature_count=sum(v >= MIN_FEATURE_CONFIDENCE_TO_SCORE for v in values),
        core_evidence=sum(feature_support(v) for phase in core_phases for v in phase),
        weaker_core_phase=min(max(phase) for phase in core_phases),
    )


def _ramp(value: float, start: float, end: float) -> float:
    return max(0.0, min(1.0, (value - start) / (end - start)))


def feature_support(confidence: float) -> float:
    """V2 置信度保留三位。第一个合格档只给一个档位的权重，避免一帧改变整段分数。"""
    if confidence < MIN_FEATURE_CONFIDENCE_TO_SCORE:
        return 0.0
    return _ramp(confidence, MIN_FEATURE_CONFIDENCE_TO_SCORE - 0.001, CORE_TRUST_THRESHOLD)


def calibrate_trusted_overall(
    overall: int,
    phase_scores: dict[str, int],
    *,
    feature_confidences: dict[str, float] | None,
    analysis_confidence: float,
    quality_warnings: list[str],
    camera_angle: str | None,
) -> tuple[int, list[str]]:
    """根据可测性 + 核心阶段表现校准 overall；返回 (新分, 额外 warnings)。"""
    extra: list[str] = []
    metrics = compute_trust_metrics(feature_confidences, camera_angle=camera_angle)

    # 缺少任一核心阶段时，不根据另一项或兼容占位值推断核心表现。
    core_phase_avg = (
        sum(phase_scores[p] for p in CORE_PHASES) / len(CORE_PHASES)
        if all(p in phase_scores for p in CORE_PHASES)
        else None
    )

    core = metrics.core_confidence
    ratio = metrics.measurable_ratio
    has_evidence = len(phase_scores) >= 2 and any(p in phase_scores for p in CORE_PHASES)
    # 警告门槛不变。保护、轻微回归和核心奖励均在门槛两侧连续。
    support = min(
        _ramp(analysis_confidence, MIN_FEATURE_CONFIDENCE_TO_SCORE, LOW_TRUST_THRESHOLD),
        _ramp(core, MIN_FEATURE_CONFIDENCE_TO_SCORE, CORE_TRUST_THRESHOLD),
        _ramp(ratio, COVERAGE_THRESHOLD / 2, COVERAGE_THRESHOLD),
        min(1.0, metrics.core_evidence / 2),
    ) if has_evidence else 0.0
    if support < 1 and WARN_SCORE_LOW_TRUST not in quality_warnings:
        extra.append(WARN_SCORE_LOW_TRUST)

    conservative = min(overall * (0.72 + 0.28 * max(analysis_confidence, core)), 52.0)
    reliability = min(_ramp(core, CORE_TRUST_THRESHOLD, 0.58), _ramp(ratio, COVERAGE_THRESHOLD, 0.50))
    regression = 0.12 * (1 - reliability)
    adjusted = overall + (50.0 - overall) * regression
    if core_phase_avg is not None:
        strength = min(
            _ramp(analysis_confidence, LOW_TRUST_THRESHOLD, 0.58),
            _ramp(min(core, metrics.weaker_core_phase), CORE_TRUST_THRESHOLD, 0.62),
            _ramp(ratio, COVERAGE_THRESHOLD, 0.50),
        )
        adjusted += strength * min(14.0, max(0.0, (core_phase_avg - 68.0) * 0.38))

    adjusted = conservative + support * (adjusted - conservative)
    return int(round(max(0.0, min(100.0, adjusted)))), extra
