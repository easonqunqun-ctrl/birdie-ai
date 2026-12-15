"""外部阶段核对仅用合成记录测试，仓库不附源表。"""

import csv
import hashlib
import json
import sys
from copy import deepcopy

import pytest

from app.pipeline.feature_measurability import MEASURABILITY_BY_ANGLE
from app.pipeline.scoring import score_phase
from scripts.audit_external_phase_scores import SCORES, audit, main


def _pair(key="synthetic-id", *, front=False, score=80, group="group-A", knee=150):
    base = dict(zip(SCORES, [score, 71, 72, 73, 74, 75, 76, 77], strict=True))
    base.update(swing_id=key, confidence=4, skill_level="beginner")
    rating = {**base, "camera_angle": "front" if front else "side ", "": "private comment"}
    features = {
        **dict(reversed(base.items())),
        "camera_front": int(front),
        "confidence": "4.0",
        "skill_level": "Beginner",
        "player_group": group,
        "address_spine_angle": -30,
        "address_lead_knee_flex": knee,
    }
    return rating, features


def _tables(tmp_path, *pairs):
    paths = tmp_path / "ratings", tmp_path / "features"
    for path, rows in zip(paths, zip(*pairs, strict=True), strict=True):
        with path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerow({})
            writer.writerows(rows)
    return paths


def test_named_columns_real_setup_signed_errors_and_no_global_mutation(tmp_path):
    paths = _tables(tmp_path, _pair(), _pair("skip", front=True), _pair("other", score=99, group="group-B", knee=179))
    before = deepcopy(MEASURABILITY_BY_ANGLE)
    report = audit(*paths)
    assert MEASURABILITY_BY_ANGLE == before
    assert report["ratings"]["rows"] == report["matched"] == 3
    assert report["skipped_front"] == 1
    assert report["ratings"]["sha256"] == hashlib.sha256(paths[0].read_bytes()).hexdigest()
    e1, e2 = [
        score_phase({"spine_angle_setup": 30, "knee_flexion_setup": knee}, "setup", camera_angle="down_the_line")
        - score
        for knee, score in [(150, 80), (179, 99)]
    ]
    assert report["overall"]["n"] == 2
    assert report["overall"]["current"] == {"mae": (abs(e1) + abs(e2)) / 2, "bias": (e1 + e2) / 2, "pearson_r": -1}
    group = report["by_player_group"]["group-B"]
    assert group["n"] == 1
    assert group["current"] == {"mae": abs(e2), "bias": e2, "pearson_r": None}
    assert group["spine_at_threshold"]["bias"] > e2  # 有符号的 -30° 映射为前倾 30°
    assert all(s not in json.dumps(report) for s in ("synthetic-id", "private comment"))


@pytest.mark.parametrize(
    "column,value",
    [
        ("camera_front", 1),
        ("skill_level", "pro"),
        ("confidence", 3),
        ("address_score", 99),
        ("impact_score", 74),
    ],
)
def test_cross_table_conflicts_including_unused_phases(tmp_path, column, value):
    rating, features = _pair()
    features[column] = value
    report = audit(*_tables(tmp_path, (rating, features)))
    assert report["conflicts"] == 1
    assert report["matched"] == report["overall"]["n"] == 0
    assert all(value is None for value in report["overall"]["current"].values())


def test_reject_all_duplicates_including_invalid_siblings_and_bad_cells(tmp_path):
    pairs = [_pair(str(i)) for i in range(9)]
    pairs[1][0].update(swing_id=" 0 ", finish_score="")
    pairs[3][1].update(swing_id="2")
    pairs[4][0].update(impact_score=101)
    pairs[5][0].update(finish_score="nan")
    pairs[6][1].update(address_spine_angle="-inf")
    pairs[7][1].update(address_lead_knee_flex=181)
    pairs[8][1].update(player_group="  ")
    report = audit(*_tables(tmp_path, *pairs))
    assert report["ratings"]["rejected"] == {"duplicate": 2, "out_of_range": 1, "nonfinite": 1}
    assert report["features"]["rejected"] == {"duplicate": 2, "nonfinite": 1, "out_of_range": 1, "missing": 1}
    assert report["matched"] == 0
    json.dumps(report, allow_nan=False)


def test_reject_unpinned_or_ambiguous_input(tmp_path):
    paths = _tables(tmp_path, _pair())
    with pytest.raises(ValueError, match="SHA256"):
        audit(*paths, verify_source=True)
    header = paths[1].read_text(encoding="utf-8-sig").splitlines()[0]
    for invalid in (header.replace("address_lead_knee_flex", "unknown"), header + ",impact_score"):
        paths[1].write_text(invalid)
        with pytest.raises(ValueError, match="列"):
            audit(*paths)


def test_cli_constant_scores_and_empty_dtl(tmp_path, monkeypatch, capsys):
    ratings, features = _tables(tmp_path, _pair(), _pair("second", knee=175), _pair("third", knee=172))
    monkeypatch.setattr(sys, "argv", ["audit", "--ratings", str(ratings), "--features", str(features)])
    assert main() == 0
    assert json.loads(capsys.readouterr().out)["overall"]["current"]["pearson_r"] is None
    _tables(tmp_path, _pair(front=True))
    assert main() == 1
    assert json.loads(capsys.readouterr().out)["overall"]["n"] == 0
