"""V2 全挥杆只对可观察、偏离当前计分标准的动作给出教练提示。"""

from __future__ import annotations

import numpy as np
import pytest

from app.pipeline.club_profiles import FEATURES_IDEAL_OVERRIDE_BY_CATEGORY
from app.pipeline.features import feat_wrist_release_timing
from app.pipeline.pose import LANDMARK_LEFT_ELBOW
from app.pipeline.real_pipeline_v2 import diagnose_v2
from app.pipeline.rotation_issue_copy import get_zh_cn_locale
from tests.test_diagnose import _fake_phases


@pytest.mark.parametrize("club", [None, "iron"])
def test_top_elbow_knee_and_wrist_are_not_direct_evidence(club: str | None) -> None:
    features = {
        "left_arm_straightness": 92.0,
        "knee_flexion_setup": 174.0,
        "top_wrist_position": -0.1,
    }
    assert not diagnose_v2(features, _fake_phases(), camera_angle="face_on", club_category=club)


def test_shoulder_first_describes_timing_only_and_preserves_signed_metric() -> None:
    phases = _fake_phases()
    features = {"downswing_sequence": -4.0}
    (issue,) = diagnose_v2(features, phases, camera_angle="face_on", club_category="iron")
    assert issue.type == "over_the_top"
    assert issue.key_frame_timestamp == phases.phases["downswing"].key_frame / phases.fps
    assert "肩部比髋部早约 133 毫秒" in issue.description
    for unsupported in ("-4", "侧移", "由外到内", "杆头", "杆路", "外侧"):
        assert unsupported not in issue.name + issue.description
    assert issue.metrics == features == {"downswing_sequence": -4.0}


@pytest.mark.parametrize("club,shoulder", [("iron", 62.5), ("wedge", 25.0), ("driver", 35.0)])
def test_profile_ideal_rotation_is_not_a_fault(club: str, shoulder: float) -> None:
    features = {"shoulder_rotation_top": shoulder, "x_factor": 20.0}
    assert not diagnose_v2(features, camera_angle="face_on", club_category=club)


def test_profile_uses_the_selected_club_and_keeps_legacy_rotation_copy_separate() -> None:
    features = {"shoulder_rotation_top": 31.0}
    assert not diagnose_v2(features, camera_angle="face_on", club_category="iron")
    (issue,) = diagnose_v2(features, camera_angle="face_on", club_category="driver")
    assert issue.type == "under_rotation"
    assert "31°" in issue.description and "80°-100°" not in issue.description
    assert "80°-100°" in get_zh_cn_locale()["issues.under_rotation.summary"]
    assert not diagnose_v2(features, camera_angle="down_the_line", club_category="driver")


def test_score_profile_overrides_guard_casting_and_over_rotation(monkeypatch) -> None:
    # 当前 YAML 的触发区间与这两项评分区间不重叠。模拟后续校准，不改全局基线。
    profile = FEATURES_IDEAL_OVERRIDE_BY_CATEGORY["driver"]
    monkeypatch.setitem(profile, "wrist_release_timing", (0.30, 0.80))
    monkeypatch.setitem(profile, "shoulder_rotation_top", (35.0, 108.0))
    features = {"wrist_release_timing": 0.30, "shoulder_rotation_top": 108.0}
    assert not diagnose_v2(features, camera_angle="face_on", club_category="driver")
    issues = diagnose_v2(features, camera_angle="face_on", club_category="iron")
    assert {issue.type for issue in issues} == {"casting", "over_rotation"}
    casting = next(issue for issue in issues if issue.type == "casting")
    assert "前臂" in casting.description and "30%" in casting.description
    for unsupported in ("50%-70%", "右曲", "杆面"):
        assert unsupported not in casting.description


def test_in_range_spine_delta_cannot_suppress_observed_head_motion() -> None:
    features = {"spine_angle_impact_delta": 11.0, "head_lateral_shift": 0.13}
    (issue,) = diagnose_v2(features, camera_angle="face_on", club_category="iron")
    assert issue.type == "sway_slide"
    assert "上杆" in issue.name and "鼻尖到脚踝高度的 13%" in issue.description
    for unsupported in ("cm", "厘米", "重心", "右移", "左移"):
        assert unsupported not in issue.name + issue.description


def test_casting_replay_points_to_observed_forearm_change() -> None:
    phases = _fake_phases()
    keypoints = np.zeros((30, 33, 3))
    keypoints[:, LANDMARK_LEFT_ELBOW, :2] = (0.2, 0.5)
    keypoints[:, phases.lead_wrist_idx, :2] = (0.4, 0.5)
    first_change = phases.top_frame + 2
    keypoints[first_change:, phases.lead_wrist_idx, 1] = 0.6
    timing = feat_wrist_release_timing(keypoints, phases)
    (issue,) = diagnose_v2(
        {"wrist_release_timing": timing}, phases, camera_angle="face_on", club_category="iron"
    )
    assert issue.type == "casting"
    assert issue.key_frame_timestamp == round(first_change / phases.fps, 2)


def test_impact_uses_club_override_before_camera_range() -> None:
    features = {"spine_angle_impact_delta": 22.0}
    assert not diagnose_v2(features, camera_angle="face_on", club_category="driver")
    (issue,) = diagnose_v2(features, camera_angle="face_on", club_category="iron")
    assert issue.type == "early_extension"
    assert "22.0°" in issue.description
    assert "≤5°" not in issue.description and "髋部" not in issue.description


@pytest.mark.parametrize(
    "feature,value,observation",
    [("finish_balance", 0.05, "脚踝"), ("x_factor", 61.0, "分离度"), ("x_factor", 18.0, "分离度")],
)
def test_no_weight_or_swing_plane_inference(feature: str, value: float, observation: str) -> None:
    (issue,) = diagnose_v2({feature: value}, camera_angle="face_on", club_category="iron")
    assert observation in issue.name
    for unsupported in ("重心", "肩平面", "路径"):
        assert unsupported not in issue.name + issue.description
