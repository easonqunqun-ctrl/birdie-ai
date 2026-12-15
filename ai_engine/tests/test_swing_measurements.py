"""挥杆轨迹尺度、三维关键点对齐及关键瞬间遮挡。"""

from __future__ import annotations

import sys
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

from app.pipeline.feature_confidence_map import compute_feature_confidences
from app.pipeline.multi_swing import segment_phases_with_multi_swing
from app.pipeline.pose import estimate_poses
from app.pipeline.pose_denoise import denoise_pose_result
from app.pipeline.pose_refine import refine_pose_result
from app.pipeline.pose_scale import body_scaled_pose, timing_coordinates
from tests.test_real_pipeline_v2_enrich_precise import _make_pose, _phases_right_handed


@pytest.mark.parametrize("aspect,zoom", [(9/16, 0.75), (1, 1), (16/9, 0.8)])
def test_reference_framing_does_not_change_motion(synthetic_pose_result, aspect, zoom):
    original = synthetic_pose_result
    raw = original.keypoints.copy()
    scaled = body_scaled_pose(original, 9/16)
    transformed = raw.copy()
    transformed[..., 0] = (transformed[..., 0] - 0.5) * zoom * (9/16) / aspect + 0.5
    transformed[..., 1] = (transformed[..., 1] - 0.5) * zoom + 0.5
    variant = body_scaled_pose(replace(original, keypoints=transformed), aspect)
    assert variant is not None and scaled is not None
    np.testing.assert_allclose(np.diff(variant.keypoints, axis=0), np.diff(scaled.keypoints, axis=0), atol=1e-6)
    assert segment_phases_with_multi_swing(timing_coordinates(variant))[0] == (
        segment_phases_with_multi_swing(timing_coordinates(scaled))[0]
    )
    np.testing.assert_array_equal(original.keypoints, raw)


def test_scale_uses_visible_ankle_and_rejects_missing_reference(synthetic_pose_result):
    p = synthetic_pose_result
    p.visibility[:, 27] = 0
    p.keypoints[:, 27, 1] = np.nan
    p.keypoints[0] = 0
    p.valid_mask[0] = False
    p.keypoints[1, 28, 1] = 0.3
    scaled = body_scaled_pose(p, 1)
    assert scaled is not None and not scaled.keypoints[0].any()
    assert np.median(scaled.keypoints[:, 28, 1] - scaled.keypoints[:, 0, 1]) == pytest.approx(0.5)
    assert body_scaled_pose(p, None) is None
    p.visibility[:, 28] = 0
    assert body_scaled_pose(p, 1) is None


def test_obscured_elbow_and_wrist_excluded_at_required_instants():
    p, phases = _make_pose(), _phases_right_handed()
    readings = {"wrist_release_timing": 0.3}
    p.visibility[phases.impact_frame, 15] = 0
    conf = compute_feature_confidences(p, phases, readings)
    assert conf["wrist_release_angle"] == 0
    assert conf["wrist_release_timing"] == 0.9
    p.visibility[phases.top_frame + 1, 13] = 0
    assert compute_feature_confidences(p, phases, readings)["wrist_release_timing"] == 0
    p.visibility[phases.top_frame, 13] = 0
    conf = compute_feature_confidences(p, phases, readings)
    assert conf["left_arm_straightness"] == 0 and conf["top_wrist_position"] == 0.9


@pytest.mark.parametrize("side_padding", [0, 20], ids=["full-frame", "padded"])
@pytest.mark.parametrize("mirror", [False, True], ids=["original", "mirrored"])
def test_world_rows_stay_aligned_when_detector_misses_a_frame(monkeypatch, tmp_path, side_padding, mirror):
    from contextlib import nullcontext

    def landmarks(x):
        return SimpleNamespace(landmark=[
            SimpleNamespace(x=x + i / 1000, y=0.4 + i / 100, z=0.1 - i / 100, visibility=0.6 + i / 100)
            for i in range(33)
        ])

    outputs = iter([
        SimpleNamespace(pose_landmarks=landmarks(0.3), pose_world_landmarks=landmarks(0.7)),
        SimpleNamespace(pose_landmarks=None),
        SimpleNamespace(pose_landmarks=landmarks(0.4)),
        SimpleNamespace(pose_landmarks=landmarks(0.5), pose_world_landmarks=landmarks(0.9)),
    ])
    width = 100 - 2 * side_padding
    # 每列不同，既检查输入画幅，也检查左右边界是否按原像素裁取。
    content = np.broadcast_to(np.arange(1, width + 1, dtype=np.uint8)[None, :, None], (60, width, 3))
    frame = np.pad(content, ((0, 0), (side_padding, side_padding), (0, 0)))
    stream = iter([(True, frame.copy()) for _ in range(4)] + [(False, None)])
    video = SimpleNamespace(
        isOpened=lambda: True, get=lambda prop: 30, read=lambda: next(stream), release=lambda: None,
    )
    received = []

    def process(rgb):
        received.append(rgb.copy())
        return next(outputs)

    detector = SimpleNamespace(process=process)
    mock_pose = SimpleNamespace(Pose=lambda **kwargs: nullcontext(detector))
    cv2 = SimpleNamespace(
        VideoCapture=lambda path: video, CAP_PROP_FPS=1, CAP_PROP_FRAME_COUNT=2,
        COLOR_BGR2RGB=0, cvtColor=lambda frame, *_: frame,
    )
    monkeypatch.setitem(sys.modules, "cv2", cv2)
    monkeypatch.setitem(sys.modules, "mediapipe", SimpleNamespace(solutions=SimpleNamespace(pose=mock_pose)))
    path = tmp_path / "test.mp4"
    path.touch()
    options = {"side_padding": side_padding} if side_padding else {}
    if mirror:
        options["mirror_for_pose"] = True
    pose = estimate_poses(path, **options)
    assert len(received) == 4
    for rgb in received:
        np.testing.assert_array_equal(rgb, content[:, ::-1] if mirror else content)
    assert pose.valid_mask.tolist() == [True, False, True, True]
    assert not pose.keypoints[1].any() and not pose.visibility[1].any()
    # 原片每个下标对应的模型输出。鼻尖不换，左右眼各三个点，其余逐对互换。
    i = np.array([
        0, 4, 5, 6, 1, 2, 3, 8, 7, 10, 9, 12, 11, 14, 13, 16, 15,
        18, 17, 20, 19, 22, 21, 24, 23, 26, 25, 28, 27, 30, 29, 32, 31,
    ]) if mirror else np.arange(33)
    y, z = 0.4 + i / 100, 0.1 - i / 100
    for index, x in [(0, 0.3), (2, 0.4), (3, 0.5)]:
        u = x + i / 1000
        original_x = ((1 - u if mirror else u) * width + side_padding) / 100
        expected = np.column_stack((original_x, y, z * width / 100))
        np.testing.assert_allclose(pose.keypoints[index], expected, atol=1e-7)
        np.testing.assert_allclose(pose.visibility[index], 0.6 + i / 100)
    for result in (pose, denoise_pose_result(pose), refine_pose_result(pose)):
        assert np.isnan(result.world_keypoints[1:3]).all()
        for index, x in [(0, 0.7), (3, 0.9)]:
            world_x = (x + i / 1000) * (-1 if mirror else 1)
            np.testing.assert_allclose(result.world_keypoints[index], np.column_stack((world_x, y, z)))
