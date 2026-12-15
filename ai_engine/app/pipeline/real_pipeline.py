"""W6-T2：串联六阶段的真实分析管线。

调用链
------
AnalyzeRequest
  ├─ preprocess (T1)：下载视频 → ffmpeg 转码 → 质量门
  ├─ estimate_poses (T1)：MediaPipe 33 点
  ├─ segment_phases (T2)：六阶段
  ├─ extract_features (T2)：15 个特征
  ├─ scoring        (T2)：feature/phase/overall 分 + weakest
  ├─ diagnose       (T2)：15 条 rule → issues
  ├─ recommend      (T2)：issue → drill，最多 3 条
  └─ 组装 AnalyzeResult（skeleton_*_url 占位，T3 接 MinIO）

错误处理
--------
任何 PipelineError 往上抛；main.py 的 analyze 路由统一捕获转成 `AnalyzeResult(status="failed",
error_code=..., error_message=...)`。

性能预算（docs/14 §5）
---------------------
- 10s @30fps 视频：E2E < 30s（含下载），其中 pose 3-8s，phases/features/scoring/diagnose
  总和 < 2s（都在 O(F) 或 O(F×几个 landmarks)）
"""

from __future__ import annotations

import logging
import shutil
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from app.config import settings
from app.errors import KeypointMissingError
from app.pipeline.camera_angle import CameraAngleResult, suggested_camera_angle_for_upload
from app.pipeline.confidence import ANALYSIS_LOW_THRESHOLD
from app.pipeline.constants import PHASE_LABELS
from app.pipeline.diagnose import DiagnosedIssue, diagnose
from app.pipeline.features import extract_features
from app.pipeline.phases import PhaseSegmentResult
from app.pipeline.pose import PoseResult, estimate_poses, quality_warnings_from_pose
from app.pipeline.pose_scale import SCALE_DEPENDENT_FEATURES, body_scaled_pose, timing_coordinates
from app.pipeline.club_profiles import to_club_category
from app.pipeline.preprocess import quality_warnings_from_preprocess
from app.pipeline.preprocess_router import preprocess_for_pipeline
from app.pipeline.recommend import recommend_with_phase_fallback
from app.pipeline.score_trust import MIN_FEATURE_CONFIDENCE_TO_SCORE, WARN_SCORE_LOW_TRUST, calibrate_trusted_overall
from app.pipeline.scoring import (
    collect_skipped_features_for_scoring,
    measured_phase_scores,
    phase_evidence_coverage,
    score_all_phases,
    score_overall,
    weakest_phase,
)
from app.pipeline.scoring_narrative import build_phase_highlights
from app.pipeline.visualize import (
    dump_pose_parquet,
    extract_issue_keyframes,
    make_artifacts_tmpdir,
    render_skeleton_video,
)
from app.schemas import (
    AnalyzeRequest,
    AnalyzeResult,
    IssueItem,
    PhaseScore,
    PhaseTimestamps,
    SwingCandidateItem,
)
from app.storage import get_storage

# P2-W5：诊断函数协议。V1 默认 ``diagnose``；V2 灰度桶传 ``diagnose_v2``。
DiagnoseFn = Callable[[dict[str, float], PhaseSegmentResult], list[DiagnosedIssue]]


@dataclass(frozen=True)
class PipelineCtx:
    """P2-W7 ENG-B · 流水线中间态快照，供 V2 ``enrichment_fn`` 算 confidence / warnings.

    设计：用 frozen dataclass 而非裸 dict，免得 hook 误改导致 V1 行为漂移。
    扩展时直接加字段（向后兼容，旧 hook 只读自己关心的）。

    P2-W13-B：加 ``declared_camera_angle`` 让 V2 enrichment 能调
    ``camera_angle.attach_declared(...)`` 真生成 ``camera_angle_mismatch`` warning。
    向后兼容：默认 None；旧 hook（如 W7 _enrich_v2 在 W12 之前）不读不受影响。
    """

    pose_result: PoseResult
    phases: PhaseSegmentResult
    features: dict[str, float]
    quality_warnings: list[str]
    fps: float
    declared_camera_angle: str | None = None
    angle_result: CameraAngleResult | None = None
    feature_confidences: dict[str, float] | None = None


# P2-W7 ENG-B：enrichment hook。V1 默认 None 不调用，保持行为冻结；
# V2 注入 ``_enrich_v2`` 在 result 组装完后填三层 confidence + engine_warnings。
EnrichmentFn = Callable[[AnalyzeResult, PipelineCtx], None]

log = logging.getLogger("ai_engine.real_pipeline")


async def run_real_analysis(
    req: AnalyzeRequest,
    *,
    diagnose_fn: DiagnoseFn | None = None,
    enrichment_fn: EnrichmentFn | None = None,
    club_aware_scoring: bool = False,
    use_preprocess_v2: bool = False,
) -> AnalyzeResult:
    """真实分析主入口（替换 mock_pipeline.run_mock_analysis）。

    该函数是 `async def` 以保持与 main.py 的签名兼容，但内部是同步 CPU/IO 密集工作；
    T5 如果需要可以包 `asyncio.to_thread`。MVP 期单进程单任务，阻塞 event loop 也没事
    （Celery worker 一次只处理一个分析）。

    P2-W5：``diagnose_fn`` 可注入。V1 默认走 ``diagnose``；
    ``real_pipeline_v2.run_real_analysis_v2`` 注入 ``diagnose_v2`` 走 YAML RuleEngine。

    P2-W7：``enrichment_fn`` 可注入。在 ``AnalyzeResult`` 组装完后被调用一次，
    收到 ``(result, ctx)``，可原地修改 result（如填 ``analysis_confidence``、
    ``feature_confidences``、``IssueItem.confidence`` 等）。V1 默认 None → 行为冻结。
    """
    diagnose_impl: DiagnoseFn = diagnose_fn or diagnose
    t0 = time.perf_counter()
    log.info(
        "real_analysis_start",
        extra={"analysis_id": req.analysis_id, "video_url": req.video_url},
    )

    # 1. 预处理（下载 + 转码 + 质量门）
    pre, preprocess_engine_warnings, preprocess_reader = preprocess_for_pipeline(
        req.video_url,
        use_v2=use_preprocess_v2,
    )
    fps = pre.fps
    log.info(
        "preprocess_done",
        extra={
            "frames": pre.num_frames,
            "fps": fps,
            "duration_sec": pre.duration_sec,
            "clarity": round(pre.clarity_score, 2),
            "preprocess_reader": preprocess_reader,
        },
    )

    # 2. 姿态估计 + 关键点时域降噪（减少单帧跳变污染特征）
    selected = getattr(req, "selected_swing_index", None)
    use_selection_geometry = club_aware_scoring or selected is not None
    raw_pose = estimate_poses(
        pre.normalized_video_path,
        side_padding=pre.side_padding if use_selection_geometry else 0,
        mirror_for_pose=use_selection_geometry and pre.mirror_for_pose,
    )
    from app.pipeline.pose_denoise import denoise_pose_result

    # V2 的分段、读数和回放必须是同一时刻。单向滤波只移动部分关节，
    # 在快速下杆时会把前几帧的手腕和当前帧的肘部拼成一条不存在的前臂。
    timing_pose = denoise_pose_result(raw_pose, filter_occluded_positions=use_selection_geometry)
    geometry = None
    aspect = pre.width / pre.height if pre.height > 0 and pre.width > 0 else None
    # 上传时尚未确定引擎版本，显式选杆也需使用与预览一致的候选坐标。
    scaled = body_scaled_pose(timing_pose, aspect) if use_selection_geometry else None
    motion_pose = timing_coordinates(scaled) if scaled is not None else timing_pose
    if club_aware_scoring:
        from app.pipeline.features import geometry_keypoints
        from app.pipeline.pose_refine import apply_bone_length_visibility_penalty

        geometry = geometry_keypoints(timing_pose.keypoints, aspect or 1.0)
        pose_result = replace(
            timing_pose,
            visibility=apply_bone_length_visibility_penalty(geometry, timing_pose.visibility, fps=timing_pose.fps),
        )
    else:
        from app.pipeline.pose_refine import refine_pose_result

        pose_result = refine_pose_result(timing_pose)
    quality_warnings = _merge_quality_warnings(
        quality_warnings_from_preprocess(pre),
        quality_warnings_from_pose(pose_result),
    )
    log.info(
        "pose_done",
        extra={
            "valid_ratio": round(pose_result.valid_frame_ratio, 3),
            "num_frames": pose_result.num_frames,
        },
    )

    # 3. 阶段分割（P2-M7-13：full_swing 多挥识别 + 试挥过滤）
    swing_candidates_out: list[SwingCandidateItem] = []
    selected_idx: int | None = None
    ms_warning: dict | None = None
    from app.pipeline.multi_swing import (
        multi_swing_engine_warning,
        segment_phases_with_multi_swing,
    )

    phases, raw_candidates, selected_idx = segment_phases_with_multi_swing(
        motion_pose, selected_swing_index=selected,
    )
    swing_candidates_out = [
        SwingCandidateItem(**c.to_dict(fps)) for c in raw_candidates
    ]
    ms_warning = multi_swing_engine_warning(raw_candidates, selected_idx, fps)

    # 4. 特征抽取 + 机位推断（须在 rotation_track 之前，B2 DTL 门控）
    from app.pipeline.camera_angle import infer_camera_angle_from_pose

    setup = phases.phases["setup"]
    # 机位有自己的准备期中位数滤波，不让窗口外的上杆或试挥参与。
    angle_result = infer_camera_angle_from_pose(
        raw_pose if club_aware_scoring else pose_result,
        declared_raw=req.camera_angle,
        setup_window=(setup.start_frame, setup.end_frame) if club_aware_scoring else None,
        frame_aspect=aspect,
    )
    effective_camera_angle = angle_result.effective_angle
    # 用户声明和低置信回退机位都不足以校正手别或启用三维估计。
    front_view = (
        club_aware_scoring
        and isinstance(angle_result, CameraAngleResult)
        and suggested_camera_angle_for_upload(angle_result) == "face_on"
        and not angle_result.should_recommend_retake
    )
    if front_view:
        from app.pipeline.handedness import refine_handedness

        phases = refine_handedness(timing_pose, phases, camera_angle="face_on")
    features = extract_features(
        scaled.keypoints if club_aware_scoring and scaled is not None else pose_result.keypoints,
        phases,
        geometry=geometry,
    )
    if club_aware_scoring:
        from app.pipeline.phases import has_sustained_top_hold

        if scaled is None:
            for name in SCALE_DEPENDENT_FEATURES:
                features.pop(name, None)
        if effective_camera_angle == "face_on":
            # 正面肩髋线与垂直线的夹角是侧倾，不能与向前弯腰的标尺比较。
            features.pop("spine_angle_setup", None)
            features.pop("knee_flexion_setup", None)
        if "tempo_ratio" in features and has_sustained_top_hold(motion_pose, phases):
            features.pop("tempo_ratio")

    rotation_track_meta: list = []
    from app.pipeline.rotation_track import apply_rotation_track

    features = apply_rotation_track(
        features,
        geometry if geometry is not None else pose_result.keypoints,
        phases,
        visibility=pose_result.visibility,
        camera_angle=effective_camera_angle,  # type: ignore[arg-type]
        track_result_out=rotation_track_meta,
        depth_pose=motion_pose if front_view else None,
    )
    if rotation_track_meta and rotation_track_meta[0].quality_warnings:
        quality_warnings = _merge_quality_warnings(
            quality_warnings, rotation_track_meta[0].quality_warnings
        )

    club_category = (
        to_club_category(getattr(req, "club_type", None)) if club_aware_scoring else None
    )
    # P2-M7-R1：sanitize / 诊断全路径用 effective；计分仅 V2（club_aware）带机位 profile
    scoring_camera_angle = effective_camera_angle if club_aware_scoring else None
    from app.pipeline.feature_measurability import (
        MIN_MEASURABILITY_TO_DIAGNOSE,
        WARN_ANGLE_LIMITED_SCORING,
        measurability,
        sanitize_features,
        scoring_quality_warnings,
    )

    features, sanitize_warnings = sanitize_features(
        features, camera_angle=effective_camera_angle  # type: ignore[arg-type]
    )
    quality_warnings = _merge_quality_warnings(quality_warnings, sanitize_warnings)
    # V1 仍用原始量表与权重，但和 V2 一样排除机位无法测量的读数。
    skipped = collect_skipped_features_for_scoring(features, camera_angle=effective_camera_angle)
    quality_warnings = _merge_quality_warnings(
        quality_warnings, scoring_quality_warnings(effective_camera_angle, skipped)
    )
    if sanitize_warnings and (club_aware_scoring or effective_camera_angle == "down_the_line"):
        quality_warnings = _merge_quality_warnings(quality_warnings, [WARN_ANGLE_LIMITED_SCORING])

    # 5. 计分前特征置信度（V2：低置信维度不参与计分）
    feature_confidences_for_score = None
    if club_aware_scoring:
        from app.pipeline.feature_confidence_map import compute_feature_confidences

        confidences = compute_feature_confidences(pose_result, phases, features, geometry)
        # 即使精算降级，关键点清晰也不能代替未提取到的动作读数。
        feature_confidences_for_score = {name: confidences.get(name, 0.0) for name in features}
        if rotation_track_meta:
            track = rotation_track_meta[0]
            confidence = round(track.rotation_confidence, 3)
            # 世界坐标已按两窗的原始可见度和三维骨长筛选。肩线投影缩短不应重复降权。
            if track.source == "world":
                for name in ("shoulder_rotation_top", "hip_rotation_top", "x_factor"):
                    if name in features:
                        feature_confidences_for_score[name] = confidence
            else:
                for name in ("shoulder_rotation_top", "x_factor"):
                    if name in features:
                        feature_confidences_for_score[name] = min(
                            feature_confidences_for_score.get(name, 0.0), confidence
                        )

    # 6. 评分、弱项与诊断使用同一份可用证据。保留完整 features 给可信度计算，
    # 避免因事先剔除低置信指标而将整段视频的可信度抬高。
    scoring_features = {
        name: value
        for name, value in features.items()
        if name not in skipped
        and (
            feature_confidences_for_score is None
            or feature_confidences_for_score.get(name, 0.0) >= MIN_FEATURE_CONFIDENCE_TO_SCORE
        )
    }
    phase_scores_int = score_all_phases(
        scoring_features, club_category=club_category, camera_angle=scoring_camera_angle,
        feature_confidences=feature_confidences_for_score,
        world_rotation=bool(front_view and rotation_track_meta and rotation_track_meta[0].source == "world"),
    )
    measured = measured_phase_scores(phase_scores_int, scoring_features, camera_angle=scoring_camera_angle)
    try:
        overall = score_overall(
            measured, club_category=club_category, camera_angle=scoring_camera_angle,
            coverage=phase_evidence_coverage(
                scoring_features, scoring_camera_angle, feature_confidences=feature_confidences_for_score
            ) if scoring_camera_angle else None,
        )
    except KeypointMissingError:
        _cleanup_normalized_video(pre.normalized_video_path, req.video_url)
        raise
    weakest = weakest_phase(measured) if len(measured) > 1 else None

    # 7. 诊断门槛比计分更严格，在规则互斥和选取 Top N 之前排除不可靠输入。
    diagnostic_features = {
        name: value for name, value in scoring_features.items()
        if measurability(name, effective_camera_angle) >= MIN_MEASURABILITY_TO_DIAGNOSE
    }
    diagnose_guard_warnings: list[str] = []
    diagnosis_options = {}
    if club_aware_scoring and diagnose_fn is not None:
        from app.pipeline.real_pipeline_v2 import diagnose_v2

        if diagnose_fn is diagnose_v2:
            diagnosis_options = {
                "club_category": club_category,
                "feature_confidences": feature_confidences_for_score,
            }
    issues_raw = diagnose_impl(
        diagnostic_features,
        phases,
        camera_angle=effective_camera_angle,  # type: ignore[call-arg]
        guard_warnings_out=diagnose_guard_warnings,  # type: ignore[call-arg]
        **diagnosis_options,
    )
    if diagnose_guard_warnings:
        quality_warnings = _merge_quality_warnings(
            quality_warnings, diagnose_guard_warnings
        )

    # 8. 保留六段时间戳与兼容分数，实测标记决定是否显示数字。
    phase_scores = {
        p: PhaseScore(score=s, label=PHASE_LABELS[p], is_measured=p in measured)
        for p, s in phase_scores_int.items()
    }

    phase_timestamps = PhaseTimestamps(
        setup={
            "start": phases.phases["setup"].start_time(fps),
            "end": phases.phases["setup"].end_time(fps),
        },
        backswing={
            "start": phases.phases["backswing"].start_time(fps),
            "end": phases.phases["backswing"].end_time(fps),
        },
        top={
            "start": phases.phases["top"].start_time(fps),
            "end": phases.phases["top"].end_time(fps),
        },
        downswing={
            "start": phases.phases["downswing"].start_time(fps),
            "end": phases.phases["downswing"].end_time(fps),
        },
        impact={
            "start": phases.phases["impact"].start_time(fps),
            "end": phases.phases["impact"].end_time(fps),
        },
        follow_through={
            "start": phases.phases["follow_through"].start_time(fps),
            "end": phases.phases["follow_through"].end_time(fps),
        },
    )

    # 8. 可视化：缩略图/关键帧/parquet 同步；骨骼默认可 defer（Celery 补）
    derived = _produce_derived_assets(
        analysis_id=req.analysis_id,
        normalized_video_path=Path(pre.normalized_video_path),
        pose_result=pose_result,
        issues_raw=issues_raw,
        fallback_video_url=req.video_url,
    )
    skeleton_url = derived.skeleton_video_url
    thumb_url = derived.thumbnail_url
    skeleton_data_url = derived.skeleton_data_url
    keyframe_urls = derived.keyframe_urls

    issues = [
        IssueItem(
            type=it.type,
            name=it.name,
            severity=it.severity,
            description=it.description,
            key_frame_timestamp=it.key_frame_timestamp,
            key_frame_url=keyframe_urls.get(it.type),
        )
        for it in issues_raw
    ]

    _cleanup_normalized_video(pre.normalized_video_path, req.video_url)

    result = AnalyzeResult(
        analysis_id=req.analysis_id,
        status="completed",
        overall_score=overall,
        phase_scores=phase_scores,
        phase_timestamps=phase_timestamps,
        issues=issues,
        skeleton_video_url=skeleton_url,
        skeleton_data_url=skeleton_data_url,
        thumbnail_url=thumb_url,
        quality_warnings=quality_warnings,
        swing_candidates=swing_candidates_out,
        selected_swing_index=selected_idx if raw_candidates else 0,
        skeleton_pending=derived.skeleton_pending,
        normalized_video_url=derived.normalized_video_url,
    )
    engine_w: list[dict] = []
    if preprocess_engine_warnings:
        engine_w.extend(preprocess_engine_warnings)
    if ms_warning is not None:
        engine_w.append(ms_warning)
    if derived.skeleton_pending:
        engine_w.append(
            {
                "code": "skeleton_pending",
                "level": "info",
                "detail": "skeleton video rendering deferred",
            }
        )
    if engine_w:
        result.engine_warnings = engine_w

    # P2-W7 ENG-B：V2 通过 enrichment_fn 把三层 confidence + engine_warnings 注入 result；
    # V1 默认 enrichment_fn=None → 不调用 → analysis_confidence=1.0 / issues 无 confidence 字段（向后兼容）
    if enrichment_fn is not None:
        ctx = PipelineCtx(
            pose_result=pose_result,
            phases=phases,
            features=features,
            quality_warnings=quality_warnings,
            fps=fps,
            # P2-W13-B：把用户声明的机位透传给 V2 enrichment，让 attach_declared
            # 能算出 mismatch（用户声明 face_on 但 detected dtl 时 warning）
            declared_camera_angle=req.camera_angle,
            angle_result=angle_result,
            feature_confidences=feature_confidences_for_score,
        )
        try:
            enrichment_fn(result, ctx)
        except Exception as exc:  # noqa: BLE001
            # 精算异常不能沿用旧协议默认的满置信度，也不让未分级的判断进入练习。
            log.warning(
                "enrichment_fn_failed",
                extra={"analysis_id": req.analysis_id, "err": repr(exc)},
            )
            result.analysis_confidence = 0.0
            for issue in result.issues:
                issue.confidence_tier = "hidden"
                issue.confidence = 0.0

        if club_aware_scoring:
            calibrated, trust_warnings = calibrate_trusted_overall(
                overall,
                measured,
                feature_confidences=result.feature_confidences or feature_confidences_for_score,
                analysis_confidence=result.analysis_confidence,
                quality_warnings=result.quality_warnings,
                camera_angle=scoring_camera_angle,
            )
            result.overall_score = calibrated
            result.quality_warnings = _merge_quality_warnings(result.quality_warnings, trust_warnings)

    # 9. 先完成可信度分级再生成建议，避免隐藏诊断占据推荐名额。
    low_trust = (
        result.analysis_confidence < ANALYSIS_LOW_THRESHOLD
        or WARN_SCORE_LOW_TRUST in result.quality_warnings
    )
    if low_trust or len(measured) == 1:
        result.quality_warnings = _merge_quality_warnings(result.quality_warnings, [WARN_SCORE_LOW_TRUST])
        weakest = None
    else:
        result.phase_highlights = build_phase_highlights(measured, quality_warnings=result.quality_warnings)
    if weakest is not None and result.phase_scores:
        result.phase_scores[weakest].is_weakest = True
    result.recommendations = recommend_with_phase_fallback(
        result.issues,
        phase_scores=measured,
        overall_score=result.overall_score,
        weakest_phase=weakest,
        sequence_only=club_aware_scoring,
    )
    result.duration_ms = int((time.perf_counter() - t0) * 1000)
    log.info(
        "real_analysis_done",
        extra={
            "analysis_id": req.analysis_id,
            "overall_score": result.overall_score,
            "weakest": weakest,
            "num_issues": len(result.issues),
            "num_recommendations": len(result.recommendations),
            "duration_ms": result.duration_ms,
        },
    )
    return result


def _cleanup_normalized_video(normalized_path: Path, video_url: str) -> None:
    """清理引擎转码生成的临时文件，保留本地原片。"""
    tmp = Path(normalized_path)
    if tmp != Path(video_url):
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            log.warning("normalized_video_cleanup_failed", exc_info=True)


def _merge_quality_warnings(*groups: list[str]) -> list[str]:
    seen: set[str] = set()
    merged: list[str] = []
    for group in groups:
        for code in group:
            c = str(code).strip()
            if not c or c in seen:
                continue
            seen.add(c)
            merged.append(c)
    return merged


# ============================================================
# T3：衍生产物生成 + 上传
# ============================================================


@dataclass
class DerivedAssetsResult:
    """``_produce_derived_assets`` 产物；``skeleton_pending`` 时由 Celery 补骨骼。"""

    skeleton_video_url: str | None
    thumbnail_url: str | None
    skeleton_data_url: str | None
    keyframe_urls: dict[str, str]
    skeleton_pending: bool = False
    normalized_video_url: str | None = None


def _produce_derived_assets(
    *,
    analysis_id: str,
    normalized_video_path: Path,
    pose_result,
    issues_raw,
    fallback_video_url: str,
    defer_skeleton: bool | None = None,
) -> DerivedAssetsResult:
    """生成衍生产物并上传 MinIO。

    ``DEFER_SKELETON_VIDEO``（默认 True）：主路径跳过骨骼编码，先上传归一化视频
    + parquet/缩略图/关键帧，``skeleton_pending=True`` 交 Celery ``/derive-skeleton``。

    任何一步失败：log warning，对应 URL 用占位或 None；从不抛错。
    """
    storage = get_storage()
    tmpdir = make_artifacts_tmpdir()
    skeleton_url: str | None = None
    thumb_url: str | None = None
    skeleton_data_url: str | None = None
    keyframe_urls: dict[str, str] = {}
    skeleton_pending = False
    normalized_video_url: str | None = None
    defer = settings.DEFER_SKELETON_VIDEO if defer_skeleton is None else defer_skeleton

    try:
        # ---------- A. 骨骼叠加视频（可 defer） ----------
        can_defer = bool(defer and storage.enabled)
        if can_defer:
            norm_key = f"{settings.DERIVED_NORMALIZED_PREFIX}/{analysis_id}.mp4"
            normalized_video_url = storage.put_file(
                normalized_video_path, norm_key, content_type="video/mp4"
            )
            if normalized_video_url:
                skeleton_pending = True
                skeleton_url = None
                log.info(
                    "skeleton_deferred",
                    extra={
                        "analysis_id": analysis_id,
                        "normalized_video_url": normalized_video_url,
                    },
                )
            else:
                can_defer = False

        if not can_defer:
            skeleton_path = render_skeleton_video(
                normalized_video_path,
                pose_result,
                tmpdir / "skeleton.mp4",
            )
            if skeleton_path is not None:
                skeleton_key = f"{settings.DERIVED_SKELETON_PREFIX}/{analysis_id}.mp4"
                url = storage.put_file(
                    skeleton_path, skeleton_key, content_type="video/mp4"
                )
                skeleton_url = url or _placeholder_suffix(
                    fallback_video_url, "_skeleton.mp4"
                )
            else:
                skeleton_url = _placeholder_suffix(fallback_video_url, "_skeleton.mp4")

        # ---------- B. 缩略图：取视频前 1/6 处的一帧（接近 setup） ----------
        # 不叠加骨骼，避免封面图被绿色线条干扰
        from app.pipeline.visualize import extract_keyframe  # 局部 import 避免循环

        thumb_frame_idx = max(
            0, min(pose_result.num_frames // 6, pose_result.num_frames - 1)
        )

        thumb_path = extract_keyframe(
            normalized_video_path,
            thumb_frame_idx,
            tmpdir / "thumb.jpg",
            pose_result=None,
            overlay_pose=False,
        )
        if thumb_path is not None:
            thumb_key = f"{settings.DERIVED_KEYFRAME_PREFIX}/{analysis_id}/thumb.jpg"
            url = storage.put_file(thumb_path, thumb_key, content_type="image/jpeg")
            thumb_url = url or _placeholder_suffix(fallback_video_url, "_thumb.jpg")
        else:
            thumb_url = _placeholder_suffix(fallback_video_url, "_thumb.jpg")

        # ---------- C. issue 关键帧图（叠骨骼，便于用户看出问题位置）----------
        keyframes_dir = tmpdir / "keyframes"
        local_kf_paths = extract_issue_keyframes(
            normalized_video_path, issues_raw, pose_result, keyframes_dir
        )
        for issue_type, local_path in local_kf_paths.items():
            kf_key = f"{settings.DERIVED_KEYFRAME_PREFIX}/{analysis_id}/{issue_type}.jpg"
            url = storage.put_file(local_path, kf_key, content_type="image/jpeg")
            if url is not None:
                keyframe_urls[issue_type] = url

        # ---------- D. parquet 骨骼时序 ----------
        parquet_path = dump_pose_parquet(pose_result, tmpdir / "pose.parquet")
        if parquet_path is not None:
            parquet_key = f"{settings.DERIVED_POSE_DATA_PREFIX}/{analysis_id}.parquet"
            skeleton_data_url = storage.put_file(
                parquet_path,
                parquet_key,
                content_type="application/vnd.apache.parquet",
            )
    finally:
        # tmpdir 整体清理；产物已经在 MinIO，本地副本不需要保留
        try:
            shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception:  # pragma: no cover
            pass

    return DerivedAssetsResult(
        skeleton_video_url=skeleton_url,
        thumbnail_url=thumb_url,
        skeleton_data_url=skeleton_data_url,
        keyframe_urls=keyframe_urls,
        skeleton_pending=skeleton_pending,
        normalized_video_url=normalized_video_url,
    )


def _placeholder_suffix(url: str, suffix: str) -> str:
    """把 .mp4 替换成 `_skeleton.mp4` / `_thumb.jpg`；保留 query 参数。"""
    if ".mp4" in url:
        return url.replace(".mp4", suffix, 1)
    if ".mov" in url:
        return url.replace(".mov", suffix, 1)
    return url + suffix
