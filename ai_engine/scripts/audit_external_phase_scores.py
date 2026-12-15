"""只读核对 DataStorm 的两份本地 CSV。仅作 DTL 站位特征级对照，不训练或保存逐杆数据。"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.pipeline.constants import FEATURES_BY_PHASE
from app.pipeline.feature_measurability import (
    MIN_MEASURABILITY_TO_SCORE,
    PHASE_NEUTRAL_SCORE,
    PHASE_SCORE_FLOOR,
    measurability,
)
from app.pipeline.score_profiles import resolve_ideal
from app.pipeline.scoring import score_feature, score_phase

SOURCE_SHA256 = {
    "ratings": "983feb7ffca69c99775f6e64e5bc534263b0879adc66eba186fb44ed9ce8e06f",
    "features": "c3b910014863d3c2a477a354f467a42ae81bfc6c5fe095e558bc8c6862ac8aee",
}
# 两表的 mid_downswing 和 impact 列位置相反，必须按列名核对。
SCORES = (
    "address_score",
    "take_away_score",
    "mid_backswing_score",
    "top_score",
    "mid_downswing_score",
    "impact_score",
    "follow_through_score",
    "finish_score",
)
EXTRA_COLUMNS = {
    "ratings": {"camera_angle"},
    "features": {"player_group", "camera_front", "address_spine_angle", "address_lead_knee_flex"},
}


@dataclass(frozen=True)
class Rating:
    scores: tuple[float, ...]
    camera: str
    skill: str
    confidence: float


def _number(raw: str, low: float, high: float) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise ValueError("invalid") from None
    if not math.isfinite(value):
        raise ValueError("nonfinite")
    if not low <= value <= high:
        raise ValueError("out_of_range")
    return value


def _parse(row: dict[str, str], table: str) -> tuple[Rating, str, dict[str, float]]:
    scores = tuple(_number(row[key], 0, 100) for key in SCORES)
    skill = row["skill_level"].casefold()
    confidence = _number(row["confidence"], 1, 5)
    if skill not in {"beginner", "intermediate", "pro"} or not confidence.is_integer():
        raise ValueError("invalid")
    if table == "ratings":
        camera = row["camera_angle"].casefold()
        if camera not in {"front", "side"}:
            raise ValueError("invalid")
        return Rating(scores, camera, skill, confidence), "", {}

    front = _number(row["camera_front"], 0, 1)
    if not front.is_integer():
        raise ValueError("invalid")
    camera = "front" if front else "side"
    # 外表的躯干角相对竖直方向有符号。正面样本仅核对标签，不参与评分。
    limit = 180 if front else 90
    features = {
        "spine_angle_setup": abs(_number(row["address_spine_angle"], -limit, limit)),
        "knee_flexion_setup": _number(row["address_lead_knee_flex"], 0, 180),
    }
    return Rating(scores, camera, skill, confidence), row["player_group"], features


def _read(path: Path, table: str, verify_source: bool) -> tuple[dict, dict]:
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if verify_source and digest != SOURCE_SHA256[table]:
        raise ValueError(f"{table} SHA256 不匹配")
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    header = reader.fieldnames or []
    required = {"swing_id", "skill_level", "confidence", *SCORES} | EXTRA_COLUMNS[table]
    if len(set(header)) != len(header) or not required.issubset(header):
        raise ValueError(f"{table} 缺少必需列或列名重复")

    rows = [row for row in reader if None in row or any((v or "").strip() for v in row.values())]
    # 先查重再校验内容。即便同一 ID 只有一行通过校验，也不能据此选中该行。
    ids = Counter((r["swing_id"] or "").strip() for r in rows)
    valid, rejected = {}, Counter()
    for row in rows:
        key = (row["swing_id"] or "").strip()
        if key and ids[key] > 1:
            rejected["duplicate"] += 1
        elif None in row or None in row.values():
            rejected["malformed"] += 1
        elif any(not row[k].strip() for k in required):
            rejected["missing"] += 1
        else:
            try:
                valid[key] = _parse({k: row[k].strip() for k in required}, table)
            except ValueError as exc:
                rejected[str(exc)] += 1
    return valid, {"sha256": digest, "rows": len(rows), "valid": len(valid), "rejected": dict(rejected)}


def _spine_at_threshold(features: dict[str, float]) -> int:
    """固定假设，仅把站位躯干角的可测性置于门槛，沿用原特征权重，不改生产配置。"""
    total = weight = 0.0
    for meta in FEATURES_BY_PHASE["setup"]:
        name = meta["name"]
        quality = MIN_MEASURABILITY_TO_SCORE if name == "spine_angle_setup" else measurability(name, "down_the_line")
        if name not in features or quality < MIN_MEASURABILITY_TO_SCORE:
            continue
        w = meta["weight"] * quality
        total += w * score_feature(features[name], *resolve_ideal(name, "down_the_line", None), meta["tolerance"])
        weight += w
    return max(PHASE_SCORE_FLOOR, round(total / weight)) if weight else PHASE_NEUTRAL_SCORE


def _metrics(rows: list[tuple[float, int, int]]) -> dict:
    result = {"n": len(rows)}
    for index, name in enumerate(("current", "spine_at_threshold"), start=1):
        errors = [row[index] - row[0] for row in rows]
        try:
            r = statistics.correlation([row[0] for row in rows], [row[index] for row in rows])
        except statistics.StatisticsError:  # 样本不足或常量列
            r = None
        result[name] = {
            "mae": round(statistics.mean(map(abs, errors)), 2) if errors else None,
            "bias": round(statistics.mean(errors), 2) if errors else None,
            "pearson_r": round(r, 3) if r is not None else None,
        }
    return result


def audit(ratings: Path, features: Path, *, verify_source: bool = False) -> dict:
    labels, rating_stats = _read(ratings, "ratings", verify_source)
    inputs, feature_stats = _read(features, "features", verify_source)
    groups = defaultdict(list)
    common = labels.keys() & inputs.keys()
    conflicts = front = 0
    for key in sorted(common):
        label, group, values = inputs[key]
        if label != labels[key][0]:
            conflicts += 1
        elif label.camera == "front":
            front += 1
        else:
            prediction = score_phase(values, "setup", camera_angle="down_the_line")
            groups[group].append((label.scores[0], prediction, _spine_at_threshold(values)))
    return {
        "scope": "仅侧面站位特征，未指定球杆，缺原片可见度和左右手信息，沿用外表前膝。非视频盲测，非总分验证。",
        "limitations": "bias 为引擎减外部分。组内重复挥杆，player_group 未核实为独立球员，相关性仅作描述。",
        "verified_source": verify_source,
        "ratings": rating_stats,
        "features": feature_stats,
        "matched": len(common) - conflicts,
        "conflicts": conflicts,
        "skipped_front": front,
        "overall": _metrics([row for rows in groups.values() for row in rows]),
        "by_player_group": {group: _metrics(rows) for group, rows in sorted(groups.items())},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ratings", type=Path, required=True)
    parser.add_argument("--features", type=Path, required=True)
    parser.add_argument("--verify-source", action="store_true", help="校验两表的已知 SHA256，版本不符则停止")
    args = parser.parse_args()
    try:
        report = audit(args.ratings, args.features, verify_source=args.verify_source)
    except (OSError, UnicodeError, csv.Error):
        parser.error("无法读取本地 UTF-8 CSV")
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    return int(not report["overall"]["n"])


if __name__ == "__main__":
    raise SystemExit(main())
