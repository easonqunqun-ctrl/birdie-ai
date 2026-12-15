"""实拍逐帧复核。参考区间基于本地这两份视频 30fps 正向归一化后的画面，帧号从零起算。

不由姿态模型反推标签。正面球被护栏遮住，只能标注杆身经过击球区，
不能将它解释为确认触球或教练判定。球杆类别来自画面和素材说明。
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest
from httpx import ASGITransport, AsyncClient

from app.config import settings
from app.main import app
from app.pipeline import camera_angle, real_pipeline, rotation_track
from app.pipeline.pose import LANDMARK_LEFT_ANKLE, LANDMARK_LEFT_WRIST, LANDMARK_NOSE, LANDMARK_RIGHT_WRIST
from app.pipeline.real_pipeline_v2 import run_real_analysis_v2
from app.schemas import AnalyzeRequest, AnalyzeResult
from tests.conftest import REAL_DIR

# 文件名可被开发者复用，哈希不同的影片不能复用原先的参考帧。
_CLIPS = [
    pytest.param(
        "face_on_iron_01.mp4",
        "722246aecfe2103726ed672c96188c1869a6239c46341dae7c088cf752a887b3",
        "face_on",
        "iron_7",
        (109, 111),
        (118, 120),
        id="front-long-hold",
    ),
    pytest.param(
        "dtl_iron_01.mp4",
        "eb936f40a4eb92264f0a971fd5675a7bb5f4fb5e581b50f6e769743a92d93863",
        "down_the_line",
        "driver",
        (137, 141),
        (148, 149),
        id="dtl-high-finish",
    ),
]


def _transform_normalized_frames(cv2, filename, *, padding=0, mirror=False):
    """解码后补黑边或镜像，避免再次有损编码。质量扫描与 MediaPipe 读取完全相同的帧。"""
    capture = cv2.VideoCapture

    def open_video(path):
        stream = capture(path)
        if Path(path).name != filename:
            return stream

        def read():
            ok, frame = stream.read()
            if ok and frame is not None:
                if mirror:
                    frame = cv2.flip(frame, 1)
                if padding:
                    frame = cv2.copyMakeBorder(frame, 0, 0, padding, padding, cv2.BORDER_CONSTANT, value=0)
            return ok, frame

        padded = Mock(wraps=stream)
        padded.read.side_effect = read
        padded.get.side_effect = lambda prop: stream.get(prop) + (2 * padding if prop == cv2.CAP_PROP_FRAME_WIDTH else 0)
        return padded

    return open_video


@pytest.mark.asyncio
@pytest.mark.parametrize(("filename", "digest", "angle", "club", "top_ref", "impact_ref"), _CLIPS)
async def test_real_swing_timing(monkeypatch, filename, digest, angle, club, top_ref, impact_ref):
    path = REAL_DIR / filename
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        pytest.skip(f"没有与逐帧参考对应的原始样本 {filename}")
    pytest.importorskip("mediapipe", reason="实拍标定需要 MediaPipe")
    cv2 = pytest.importorskip("cv2", reason="实拍标定需要 OpenCV")
    monkeypatch.setattr(settings, "AI_ENGINE_MOCK_MODE", False)
    monkeypatch.setattr(settings, "AI_ENGINE_DERIVED_ASSETS_ENABLED", False)
    monkeypatch.setattr(settings, "M7_VIDEO_READER_V2_ENABLED", False)
    # 旁路记录实际检测结果。声明与预期相同，不能仅用 effective 判断是否识别正确。
    observed = []
    infer = camera_angle.infer_camera_angle_from_pose

    def capture(*a, **kw):
        detection = infer(*a, **kw)
        observed.append(detection)
        return detection

    monkeypatch.setattr(camera_angle, "infer_camera_angle_from_pose", capture)
    # 原片、补黑边和镜像画面分别推理。其余变换复用原片轨迹，隔离计分环节的差异。
    prepared, poses, tracks = [], [], []
    preprocess = real_pipeline.preprocess_for_pipeline
    estimate = real_pipeline.estimate_poses
    rotate = rotation_track.apply_rotation_track

    def record_pre(*a, **kw):
        prepared.append(preprocess(*a, **kw))
        return prepared[-1]

    def record_pose(*a, **kw):
        poses.append(estimate(*a, **kw))
        return poses[-1]

    def record_rotation(features, points, phases, **kw):
        out = rotate(features, points, phases, **kw)
        tracks.append((phases.handedness, kw["track_result_out"][0]))
        return out

    monkeypatch.setattr(real_pipeline, "preprocess_for_pipeline", record_pre)
    monkeypatch.setattr(real_pipeline, "estimate_poses", record_pose)
    monkeypatch.setattr(rotation_track, "apply_rotation_track", record_rotation)
    request = AnalyzeRequest(
        analysis_id=f"timing-{angle}",
        video_url=str(path.resolve()),
        camera_angle=angle,
        club_type=club,
        force_engine_version="v2",
    )
    # 通过实际路由取原始响应，覆盖版本写回和 JSON 序列化，不触发公网请求。
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/analyze", json=request.model_dump(mode="json"))
    response.raise_for_status()
    result = AnalyzeResult.model_validate_json(response.content)
    assert result.engine_version == "v2"
    assert result.status == "completed" and result.overall_score is not None
    assert not any(w["code"] == "fallback_to_v1" for w in result.engine_warnings)
    assert len(result.swing_candidates) <= 1, "同一杆的顶点停顿被识别成多次挥杆"
    ts = result.phase_timestamps
    assert ts is not None
    top = round(ts.top["start"] * 30)
    impact = round(ts.impact["start"] * 30)
    print(f"{filename} 上杆转折 {top} 帧，击球区 {impact} 帧（30fps）")
    assert top < impact
    (detected,) = observed
    scores = {k: ps.score if ps.is_measured else None for k, ps in result.phase_scores.items()}
    print(
        f"机位 {detected.detected_angle}，机位置信度 {detected.confidence:.3f}，"
        f"总分 {result.overall_score}，分析置信度 {result.analysis_confidence:.3f}，"
        f"实测阶段 {scores}，提示 {result.quality_warnings}，"
        f"诊断 {[(i.type, i.confidence_tier) for i in result.issues]}"
    )
    assert detected.detected_angle == angle and not detected.should_recommend_retake
    assert result.feature_confidences.get("downswing_sequence", 0.0) == 0.0
    assert "over_the_top" not in {i.type for i in result.issues}
    assert not any(w["code"].startswith("camera_angle_") for w in result.engine_warnings)
    assert not {"chicken_wing", "open_stance", "sway_lead", "reverse_spine"} & {i.type for i in result.issues}
    if angle == "face_on":
        assert scores["setup"] is None
        assert "sway_slide" not in {i.type for i in result.issues}
    else:
        assert scores["backswing"] is None
        assert "top_frame_mismatch" not in result.quality_warnings
    for event, frame, (lo, hi) in (("top", top, top_ref), ("impact", impact, impact_ref)):
        distance = max(lo - frame, frame - hi, 0)
        assert distance < 3, f"{event} 第 {frame} 帧，参考 {lo}–{hi} 帧，偏差 {distance} 帧"

    (pre, warnings, reader), = prepared
    (pose,) = poses
    (hand, track), = tracks
    assert pose.world_keypoints is not None
    assert np.isfinite(pose.world_keypoints[pose.valid_mask, 11:13]).any()
    print(
        f"手别 {hand}，转体来源 {track.source}，肩 {track.shoulder_rotation_top}，"
        f"髋 {track.hip_rotation_top}，转体置信度 {track.rotation_confidence:.3f}"
    )
    if angle == "down_the_line":
        assert track.shoulder_rotation_top is track.hip_rotation_top is None
    else:
        assert track.source == "world"
        assert track.shoulder_rotation_top is not None and np.isfinite(track.shoulder_rotation_top)
        assert track.hip_rotation_top is not None and np.isfinite(track.hip_rotation_top)

    padding = (pre.height - pre.width) // 2
    assert padding > 0 and not pre.side_padding
    with monkeypatch.context() as square:
        square.setattr(cv2, "VideoCapture", _transform_normalized_frames(
            cv2, pre.normalized_video_path.name, padding=padding,
        ))
        padded = await run_real_analysis_v2(request)
    assert prepared[-1][0].side_padding == padding and len(poses) == 2
    assert padded.status == "completed" and observed[-1].detected_angle == angle
    assert not any(w["code"] == "fallback_to_v1" for w in padded.engine_warnings)
    assert padded.phase_timestamps == ts and padded.overall_score == result.overall_score
    assert padded.phase_scores == result.phase_scores
    assert [(i.type, i.confidence_tier) for i in padded.issues] == [(i.type, i.confidence_tier) for i in result.issues]
    print(f"{filename} 补黑边后重新推理，单侧 {padding}px，总分 {padded.overall_score}，分段与诊断分级一致")

    with monkeypatch.context() as flip:
        flip.setattr(cv2, "VideoCapture", _transform_normalized_frames(
            cv2, pre.normalized_video_path.name, mirror=True,
        ))
        reflected = await run_real_analysis_v2(request)
    assert len(poses) == 3 and prepared[-1][0].mirror_for_pose != pre.mirror_for_pose
    assert reflected.status == "completed" and observed[-1].detected_angle == angle
    assert not any(w["code"] == "fallback_to_v1" for w in reflected.engine_warnings)
    assert reflected.phase_timestamps == ts and reflected.overall_score == result.overall_score
    assert reflected.phase_scores == result.phase_scores and tracks[-1][0] != hand
    assert [(i.type, i.confidence_tier) for i in reflected.issues] == [(i.type, i.confidence_tier) for i in result.issues]
    # 骨架必须贴回原片。也检查世界坐标横轴和左右标签，不能只把分数做成相同。
    actual = poses[-1]
    indices, opposite = [0, 11, 12, 15, 16, 23, 24, 27, 28], [0, 12, 11, 16, 15, 24, 23, 28, 27]
    np.testing.assert_array_equal(actual.valid_mask, pose.valid_mask)
    np.testing.assert_allclose(actual.visibility[:, indices], pose.visibility[:, opposite], atol=1e-6)
    expected = pose.keypoints[:, opposite].copy()
    present = pose.visibility.any(axis=1)
    expected[present, :, 0] = 1 - expected[present, :, 0]
    np.testing.assert_allclose(actual.keypoints[:, indices], expected, atol=1e-6)
    expected_world = pose.world_keypoints[:, opposite].copy()
    expected_world[..., 0] *= -1
    np.testing.assert_allclose(actual.world_keypoints[:, indices], expected_world, atol=1e-6, equal_nan=True)
    print(f"{filename} 镜像后重新推理，总分 {reflected.overall_score}，分段、诊断分级与骨架回放一致")

    # 同一普通帧率原片，两套读取器都应在原有时间轴上重新识别。
    with monkeypatch.context() as enhanced_reader:
        enhanced_reader.setattr(settings, "M7_VIDEO_READER_V2_ENABLED", True)
        enhanced = await run_real_analysis_v2(request)
    assert reader == "v1" and prepared[-1][2] == "v2" and len(poses) == 4
    assert prepared[-1][0].fps == pre.fps == 30
    assert enhanced.status == "completed" and observed[-1].detected_angle == angle
    assert not {"fps_upsampled", "fps_downsampled", "fallback_to_v1"} & {w["code"] for w in enhanced.engine_warnings}
    assert enhanced.phase_timestamps == ts and enhanced.overall_score == result.overall_score
    assert enhanced.phase_scores == result.phase_scores
    assert [(i.type, i.confidence_tier) for i in enhanced.issues] == [(i.type, i.confidence_tier) for i in result.issues]
    print(f"{filename} 增强读取器重新转码与推理，{pre.fps:g} fps，总分 {enhanced.overall_score}，分段与诊断分级一致")

    async def replay_pose(variant, meta):
        monkeypatch.setattr(real_pipeline, "preprocess_for_pipeline", lambda *a, **kw: (meta, warnings, reader))
        monkeypatch.setattr(real_pipeline, "estimate_poses", lambda _, **kw: variant)
        replay = await run_real_analysis_v2(request)
        assert replay.status == "completed"
        assert not any(w["code"] == "fallback_to_v1" for w in replay.engine_warnings)
        assert observed[-1].detected_angle == angle
        return replay

    async def check_replay(variant, meta, description):
        replay = await replay_pose(variant, meta)
        assert replay.phase_timestamps == ts
        assert len(replay.swing_candidates) == len(result.swing_candidates)
        assert tracks[-1][0] == hand and tracks[-1][1].source == track.source
        assert {k: ps.score if ps.is_measured else None for k, ps in replay.phase_scores.items()} == scores
        assert abs(replay.overall_score - result.overall_score) <= 1
        assert [i.type for i in replay.issues] == [i.type for i in result.issues]
        print(f"{filename} 轨迹复测，{description}，总分 {replay.overall_score}")

    for zoom, width in [(0.75, pre.width), (1.0, pre.height), (0.8, round(pre.height * 16 / 9))]:
        keypoints = pose.keypoints.copy()
        x_scale = pre.width / width * zoom
        keypoints[..., 0] = (keypoints[..., 0] - 0.5) * x_scale + 0.5
        keypoints[..., 1] = (keypoints[..., 1] - 0.5) * zoom + 0.5
        keypoints[..., 2] *= x_scale
        keypoints[~pose.visibility.any(axis=1)] = 0
        await check_replay(replace(pose, keypoints=keypoints), replace(pre, width=width), f"缩放 {zoom}，画宽 {width}")

    # 同一轨迹镜像，保留解剖标签和缺测点。相机坐标和世界坐标的原点不同。
    mirrored = pose.keypoints.copy()
    present = (mirrored[..., :2] != 0).any(axis=2)
    mirrored[..., 0][present] = 1 - mirrored[..., 0][present]
    world = pose.world_keypoints.copy()
    world[..., 0] *= -1
    await check_replay(replace(pose, keypoints=mirrored, world_keypoints=world), pre, "水平镜像")

    points, visibility = pose.keypoints.copy(), pose.visibility.copy()
    if angle == "face_on":
        # 上杆途中连续遮挡，跳点不应导致侧移误报。
        points[65:72, LANDMARK_NOSE, 0] += 0.25
        visibility[65:72, LANDMARK_NOSE] = 0.01
    else:
        # 远早于准备位的遮挡不应改变实际跟踪的手腕。
        points[8:13, LANDMARK_LEFT_WRIST, :2] = 0.02
        visibility[8:13, LANDMARK_LEFT_WRIST] = 0.01
    await check_replay(replace(pose, keypoints=points, visibility=visibility), pre, "模拟局部遮挡")

    # 上杆途中遮挡，被挡手腕接近可见度阈值时也不能把跳点带到相邻采样。
    window, joint = (slice(84, 89), LANDMARK_LEFT_WRIST) if angle == "face_on" else (
        slice(129, 132), LANDMARK_RIGHT_WRIST,
    )
    for region, idx in [(window, joint), (slice(-4, None), LANDMARK_LEFT_ANKLE)]:
        visibility = pose.visibility.copy()
        visibility[region, idx] = 0.49
        with_gap = replace(pose, visibility=visibility)
        control = await replay_pose(with_gap, pre)
        points = pose.keypoints.copy()
        points[region, idx, :2] = 0.02
        corrupted = replace(with_gap, keypoints=points)
        replay = await replay_pose(corrupted, pre)
        assert replay.phase_timestamps == control.phase_timestamps == ts
        assert len(replay.swing_candidates) == len(result.swing_candidates)
        assert control.phase_scores == replay.phase_scores and control.overall_score == replay.overall_score
        assert [i.type for i in control.issues] == [i.type for i in replay.issues] == [i.type for i in result.issues]
        if idx == joint:
            assert replay.phase_scores == result.phase_scores
        print(f"{filename} 轨迹复测，遮挡关节 {idx}，注入跳点前后总分均为 {replay.overall_score}")

    # 帧率倍增不会增加观测信息，不应使原本不可测的肩髋时序变成肯定诊断。
    for factor in (2, 4):
        meta = replace(pre, fps=pre.fps * factor, num_frames=pre.num_frames * factor)
        repeated = replace(
            pose, fps=meta.fps, num_frames=pose.num_frames * factor,
            keypoints=pose.keypoints.repeat(factor, axis=0),
            visibility=pose.visibility.repeat(factor, axis=0),
            valid_mask=pose.valid_mask.repeat(factor),
            world_keypoints=pose.world_keypoints.repeat(factor, axis=0),
        )
        replay = await replay_pose(repeated, meta)
        times = replay.phase_timestamps
        assert times is not None and len(replay.swing_candidates) == len(result.swing_candidates)
        for original, resampled in [(ts.top, times.top), (ts.impact, times.impact)]:
            assert abs(original["start"] - resampled["start"]) <= 1 / 30
        assert abs(replay.overall_score - result.overall_score) <= 1
        assert replay.feature_confidences.get("downswing_sequence", 0.0) == 0.0
        assert [i.type for i in replay.issues] == [i.type for i in result.issues]
        print(f"{filename} 轨迹复测，{meta.fps:g} fps 重采样，总分 {replay.overall_score}")

    if report_dir := os.getenv("SWING_REPORT_DIR"):
        (Path(report_dir) / f"{angle}.json").write_bytes(response.content)
