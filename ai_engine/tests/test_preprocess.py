"""preprocess.py 单元测试。

分三层：
  1. 纯逻辑 / 数据结构（任何环境能跑）
  2. 合成视频质量门（需要 ffmpeg + opencv）
  3. 真实视频 happy path（需要 real/*.mp4）
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest

from app.errors import PoorQualityError, PreprocessError
from tests.conftest import needs_cv2, needs_ffmpeg

# ============================================================
# 第 1 层：纯 import / 常量（0 依赖）
# ============================================================


def test_module_importable() -> None:
    """保证 preprocess 模块即便没装 cv2/ffmpeg 也能 import；
    实际调用才会校验工具存在（_require_binary）。"""
    from app.pipeline import preprocess

    assert preprocess.TARGET_FPS == 30
    assert preprocess.TARGET_SHORT_SIDE == 720
    assert preprocess.MIN_DURATION_SEC < preprocess.MAX_DURATION_SEC


def test_preprocess_result_dataclass_shape() -> None:
    """PreprocessResult 的字段必须齐，T2 特征层会直接读这些字段。"""
    from app.pipeline.preprocess import PreprocessResult

    result = PreprocessResult(
        normalized_video_path=Path("/tmp/fake.mp4"),
        fps=30.0,
        num_frames=90,
        width=720,
        height=1280,
        duration_sec=3.0,
        clarity_score=150.0,
        stability_score=0.9,
        frame_loss_ratio=0.0,
        quality_score=0.85,
        low_clarity_frame_ratio=0.0,
    )
    assert result.is_quality_ok is True

    poor = PreprocessResult(
        normalized_video_path=Path("/tmp/x.mp4"),
        fps=30.0,
        num_frames=0,
        width=720,
        height=1280,
        duration_sec=0.0,
        clarity_score=10.0,
        stability_score=0.1,
        frame_loss_ratio=0.5,
        quality_score=0.2,
        low_clarity_frame_ratio=1.0,
    )
    assert poor.is_quality_ok is False


def test_preprocess_missing_file_raises() -> None:
    from app.pipeline.preprocess import preprocess_video

    with pytest.raises(PreprocessError):
        preprocess_video("/does/not/exist.mp4")


def test_prefer_internal_minio_download_url_api_proxy_style() -> None:
    """公网网关 /minio/ 前缀 + path-style bucket/key → 容器内 MINIO_ENDPOINT。"""
    from app.pipeline.preprocess import _prefer_internal_minio_download_url

    out = _prefer_internal_minio_download_url(
        "https://api.birdieai.cn/minio/xiaoniao-videos/uploads/abc/video.mp4",
        bucket="xiaoniao-videos",
        internal_endpoint="http://minio:9000",
    )
    assert out == "http://minio:9000/xiaoniao-videos/uploads/abc/video.mp4"


def test_prefer_internal_minio_download_url_already_path_style_public() -> None:
    """localhost:9000 形式公网占位 → 同样改写到内网。"""
    from app.pipeline.preprocess import _prefer_internal_minio_download_url

    out = _prefer_internal_minio_download_url(
        "http://localhost:9000/xiaoniao-videos/k.mp4",
        bucket="xiaoniao-videos",
        internal_endpoint="http://minio:9000",
    )
    assert out == "http://minio:9000/xiaoniao-videos/k.mp4"


def test_prefer_internal_minio_download_url_presigned_unchanged() -> None:
    """带 query 的预签名 URL 不得改写（否则丢签名）。"""
    from app.pipeline.preprocess import _prefer_internal_minio_download_url

    raw = "https://cdn.example/xiaoniao-videos/obj.mkv?AWSAccessKeyId=x&Signature=y"
    assert _prefer_internal_minio_download_url(raw, bucket="xiaoniao-videos") == raw


def test_prefer_internal_minio_download_url_no_bucket_marker_unchanged() -> None:
    from app.pipeline.preprocess import _prefer_internal_minio_download_url

    raw = "https://example.com/other-bucket/obj.mp4"
    assert (
        _prefer_internal_minio_download_url(raw, bucket="xiaoniao-videos", internal_endpoint="http://minio:9000")
        == raw
    )


def test_quality_warnings_from_scan_codes() -> None:
    from app.pipeline.preprocess import _ScanStats, quality_warnings_from_scan

    stats = _ScanStats(
        fps=30.0,
        num_frames=90,
        width=720,
        height=1280,
        clarity_score=100.0,
        stability_score=0.35,
        frame_loss_ratio=0.0,
        low_clarity_frame_ratio=0.1,
    )
    assert quality_warnings_from_scan(stats) == ["low_light", "camera_shake"]


def test_enforce_quality_gates_delegates_to_shared_helper() -> None:
    from app.pipeline.preprocess import MIN_STABILITY_HARD_BLOCK, _ScanStats, enforce_quality_gates

    stats = _ScanStats(
        fps=30.0,
        num_frames=30,
        width=720,
        height=1280,
        clarity_score=200.0,
        stability_score=MIN_STABILITY_HARD_BLOCK - 0.01,
        frame_loss_ratio=0.0,
        low_clarity_frame_ratio=0.0,
    )
    with pytest.raises(PoorQualityError):
        enforce_quality_gates(stats)


# ============================================================
# 第 2 层：合成视频质量门（需要 ffmpeg + opencv）
# ============================================================


def _scan_frames(monkeypatch: pytest.MonkeyPatch, frames: np.ndarray):
    import cv2

    from app.pipeline.preprocess import _scan_quality

    cap = Mock()
    cap.isOpened.return_value = True
    cap.get.side_effect = {
        cv2.CAP_PROP_FPS: 30, cv2.CAP_PROP_FRAME_COUNT: len(frames),
        cv2.CAP_PROP_FRAME_WIDTH: frames.shape[2], cv2.CAP_PROP_FRAME_HEIGHT: frames.shape[1],
    }.__getitem__
    cap.read.side_effect = [(True, frame) for frame in frames] + [(False, None)]
    monkeypatch.setattr(cv2, "VideoCapture", lambda path: cap)
    return _scan_quality(Path("synthetic.mp4"))


@needs_cv2
@pytest.mark.parametrize(
    ("scene", "expected"),
    [("fixed", 20), ("none", 0), ("one_side", 0), ("unequal", 0), ("changed", 0), ("content", 0), ("dim", 0)],
)
def test_scan_quality_side_padding(monkeypatch: pytest.MonkeyPatch, scene: str, expected: int) -> None:
    """只认全片固定的对称黑边，任意一帧出现有效内容都保留原画幅。"""
    frames = np.zeros((60, 64, 100, 3), dtype=np.uint8)
    frames[:, :, 20:80] = 180
    if scene == "none":
        frames[:] = 180
    elif scene == "one_side":
        frames[:, :, 80:] = 180
    elif scene == "unequal":
        frames[:, :, 80:90] = 180
    elif scene == "changed":
        frames[29, :, 20:26] = frames[29, :, 74:80] = 0
    elif scene == "content":
        frames[29, 16:24, 4:12] = 255
    elif scene == "dim":
        ramp = np.arange(1, 31, dtype=np.uint8)
        frames[:, :, 20:80] = np.concatenate((ramp, ramp[::-1]))[:, None]

    assert _scan_frames(monkeypatch, frames).side_padding == expected


@needs_cv2
@pytest.mark.parametrize(
    "left,right,mirror",
    [(74, 80, True), (78, 80, False), (0, 0, False), (1, 6, False)],
    ids=["asymmetric", "near-symmetric", "static", "weak-motion"],
)
def test_scan_quality_motion_direction(monkeypatch: pytest.MonkeyPatch, left: int, right: int, mirror: bool) -> None:
    """两块运动都偏左，方向由帧差能量的偏度决定。弱运动的全帧均方根仅为 √3.7。"""
    frames = np.full((8, 64, 100, 3), 90, dtype=np.uint8)
    frames[:, :, 5:15] = 20
    frames[1::2, :, 5:15] += left
    frames[1::2, :, 30:40] += right
    assert _scan_frames(monkeypatch, frames).mirror_for_pose is mirror
    assert _scan_frames(monkeypatch, frames[:, :, ::-1].copy()).mirror_for_pose is False


@needs_ffmpeg
@needs_cv2
def test_too_short_video_raises(too_short_video: Path) -> None:
    """时长 < MIN_DURATION_SEC 的视频应该在 ffprobe 阶段就抛 PreprocessError。"""
    from app.pipeline.preprocess import preprocess_video

    with pytest.raises(PreprocessError) as exc_info:
        preprocess_video(str(too_short_video), min_duration=2.0)
    assert exc_info.value.code == 50101


@needs_ffmpeg
@needs_cv2
def test_blackscreen_triggers_poor_quality(blackscreen_video: Path) -> None:
    """纯黑视频应该被 clarity 门拦下（拉普拉斯方差接近 0）。"""
    from app.pipeline.preprocess import preprocess_video

    with pytest.raises(PoorQualityError) as exc_info:
        preprocess_video(str(blackscreen_video))
    assert exc_info.value.code == 50102


@needs_ffmpeg
@needs_cv2
def test_bouncing_box_passes_quality_gate(bouncing_box_video: Path, tmp_path: Path) -> None:
    """testsrc2 合成视频清晰度和稳定性都 OK，应通过质量门（但后续 pose 会检不到人）。

    这条用例验证：**画质好但无人物 ≠ 画质不足**，两个失败维度解耦。
    """
    from app.pipeline.preprocess import preprocess_video

    result = preprocess_video(str(bouncing_box_video), work_dir=tmp_path)
    assert result.num_frames > 60
    assert result.fps > 25  # 目标 30
    assert result.clarity_score >= 80  # 应远高于纯黑
    assert result.is_quality_ok


# ============================================================
# 第 3 层：真实视频 happy path（需要 real/*.mp4）
# ============================================================


@needs_ffmpeg
@needs_cv2
def test_real_video_normalizes_to_30fps_and_720p(real_video_path: Path, tmp_path: Path) -> None:
    """真实挥杆视频预处理后应该：
    - fps 归一化到 ~30
    - 短边不超过 720
    - 质量门通过
    """
    from app.pipeline.preprocess import preprocess_video

    result = preprocess_video(str(real_video_path), work_dir=tmp_path)

    # 帧率在 29-31 之间（ffmpeg `-r 30` 偶有浮点漂移）
    assert 29.0 <= result.fps <= 31.0

    # 短边 ≤ 720
    assert min(result.width, result.height) <= 720

    # 质量门：真实视频应该通过
    assert result.is_quality_ok
    assert result.num_frames >= 30  # 至少 1 秒 × 30fps
