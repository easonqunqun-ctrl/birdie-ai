"""独立教练盲评与 V2 逐杆配对。清单只含原始评价，不接受手填引擎分。"""

from __future__ import annotations

import hashlib
import statistics
from collections import Counter
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.pipeline.club_profiles import is_known_club_type
from app.pipeline.confidence import ANALYSIS_LOW_THRESHOLD
from app.pipeline.score_trust import WARN_SCORE_LOW_TRUST
from app.schemas import AnalyzeRequest, AnalyzeResult

Text = Annotated[str, Field(min_length=1)]
Score = Annotated[float, Field(ge=0, le=100)]
Split = Literal["calibration", "validation"]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True, allow_inf_nan=False)


class Review(_Record):
    coach_id: Text
    blind: bool
    rubric_id: Text
    score: Score | None  # 明确拒评时填 null，不能遗漏或用 0 代替
    reason: Text | None = None

    @model_validator(mode="after")
    def check_review(self) -> Self:
        if not self.blind or (self.score is None and not self.reason):
            raise ValueError("须为独立盲评，拒评须说明原因")
        return self


class Swing(_Record):
    swing_id: Text  # 同一杆的原片、剪辑、镜像和多机位使用同一编号
    player_id: Text
    split: Split
    source: Text
    authorized: bool
    authorization_ref: Text
    video: Text
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    mode: Literal["full_swing"]
    camera_angle: Literal["face_on", "down_the_line"]
    club_type: Text
    swing_count: int = Field(ge=1, le=5)
    swing_index: int = Field(ge=0)
    impact_window_sec: list[float] = Field(min_length=2, max_length=2)
    reviews: list[Review]

    @model_validator(mode="after")
    def check_swing(self) -> Self:
        if not self.authorized:
            raise ValueError("原片和评价须有评估授权")
        if not is_known_club_type(self.club_type) or self.club_type == "putter":
            raise ValueError("须填写已知的全挥杆杆型")
        start, end = self.impact_window_sec
        if self.swing_index >= self.swing_count or not 0 <= start < end:
            raise ValueError("选杆编号或击球区间无效")
        if len({r.coach_id for r in self.reviews}) != len(self.reviews):
            raise ValueError("同杆同一教练只能评一次")
        return self


class Manifest(_Record):
    rubric_id: Text
    scale: Literal["0-100"]
    swings: list[Swing]

    @model_validator(mode="after")
    def check_pairs(self) -> Self:
        splits, videos, ids = {}, {}, set()
        for s in self.swings:
            if s.swing_id in ids:
                raise ValueError("同一杆不能重复统计")
            ids.add(s.swing_id)
            if splits.setdefault(s.player_id, s.split) != s.split:
                raise ValueError("同一球员不能跨校准组和验证组")
            if any(r.rubric_id != self.rubric_id for r in s.reviews):
                raise ValueError("清单中混用了不同评分量表")
            # 同一文件中的不同杆，索引及人工击球时间窗应严格按时间顺序对应。
            siblings = videos.setdefault(s.sha256, [])
            for other in siblings:
                a, b = sorted((s, other), key=lambda x: x.swing_index)
                if (a.player_id, a.camera_angle, a.swing_count) != (b.player_id, b.camera_angle, b.swing_count):
                    raise ValueError("同一原片的球员、机位或杆数不一致")
                if a.swing_index == b.swing_index or a.impact_window_sec[1] >= b.impact_window_sec[0]:
                    raise ValueError("同一原片选杆重复或击球区间冲突")
            siblings.append(s)
        return self


def verified_video(swing: Swing, root: Path) -> Path:
    """仅接收清单目录内的本地普通视频，不读取 source 或授权引用。"""
    path = (root / swing.video).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError("video_unavailable")
    with path.open("rb") as stream:
        header = stream.read(12)
        if header[4:8] != b"ftyp" and not header.startswith(b"\x1a\x45\xdf\xa3"):
            raise ValueError("unsupported_container")
        stream.seek(0)
        if hashlib.file_digest(stream, "sha256").hexdigest() != swing.sha256:
            raise ValueError("hash_mismatch")
    return path


def _outcome(s: Swing, result: AnalyzeResult) -> tuple[str, str | None]:
    warnings = {w.get("code") for w in result.engine_warnings}
    if result.engine_version != "v2" or result.analysis_mode != s.mode or "fallback_to_v1" in warnings:
        return "failed", "not_real_v2"
    if result.status != "completed":
        declined = result.error_code in {50102, 50103, 50104, *range(50106, 50118), 50122}
        return ("engine_declined" if declined else "failed"), str(result.error_code or "pipeline_error")
    if result.analysis_id != s.swing_id or result.selected_swing_index != s.swing_index:
        return "mismatch", "wrong_swing"
    if max(1, len(result.swing_candidates)) != s.swing_count:
        return "mismatch", "wrong_count"
    impact = result.phase_timestamps.impact.get("start") if result.phase_timestamps else None
    if impact is None or not s.impact_window_sec[0] <= impact <= s.impact_window_sec[1]:
        return "mismatch", "impact_outside_window"
    if warnings & {"camera_angle_mismatch", "camera_angle_large_offset"}:
        return "mismatch", "camera_angle"
    if WARN_SCORE_LOW_TRUST in result.quality_warnings or result.analysis_confidence < ANALYSIS_LOW_THRESHOLD:
        return "engine_declined", "low_trust"
    if result.overall_score is None or not 0 <= result.overall_score <= 100:
        return "failed", "missing_or_invalid_score"
    return "compared", None


def _summary(rows: list[dict]) -> dict:
    counts = Counter(row["status"] for row in rows)
    paired = [row for row in rows if row["status"] == "compared"]
    players = len({r["player_id"] for r in paired})
    stats = {
        "swings": len(rows), "players": len({r["player_id"] for r in rows}),
        "compared": len(paired), "compared_players": players,
        "unreviewed": sum(not r["coach_count"] and not r["declined_reviews"] for r in rows),
        "not_compared": len(rows) - len(paired), "status_counts": dict(counts),
        "declined_reviews": sum(r["declined_reviews"] for r in rows),
    }
    # 跨机位或球杆只汇报计数，禁止把不同比较组拼成一个相关系数。
    if not paired or len({(r["camera_angle"], r["club_type"]) for r in paired}) != 1:
        return stats
    coach = [r["coach_score"] for r in paired]
    engine = [r["engine_score"] for r in paired]
    errors = [y - x for x, y in zip(coach, engine, strict=True)]
    stats.update(mae=statistics.fmean(map(abs, errors)), bias=statistics.fmean(errors))
    if players >= 3 and len(set(coach)) > 1 and len(set(engine)) > 1:
        stats["pearson_r"] = statistics.correlation(coach, engine)
    return stats


async def compare(
    manifest: Manifest, root: Path, analyze: Callable[[AnalyzeRequest], Awaitable[AnalyzeResult]] | None,
    *, split: Split | None = None, predict_unreviewed: bool = False,
) -> dict:
    """调用者传入本地真实入口。analyze=None 只做清单、文件核验。"""
    rows = []
    for s in manifest.swings:
        if split and s.split != split:
            continue
        scores = [r.score for r in s.reviews if r.score is not None]
        row = {
            "swing_id": s.swing_id, "player_id": s.player_id, "split": s.split, "sha256": s.sha256,
            "camera_angle": s.camera_angle, "club_type": s.club_type, "swing_index": s.swing_index,
            "coach_count": len(scores), "declined_reviews": len(s.reviews) - len(scores),
            "coach_score": statistics.fmean(scores) if scores else None,
        }
        rows.append(row)
        try:
            path = verified_video(s, root)
        except (ValueError, OSError) as exc:
            row.update(status="failed", reason=str(exc) if isinstance(exc, ValueError) else "video_unavailable")
            continue
        if not scores and (s.reviews or not predict_unreviewed):
            row["status"] = "coach_declined" if s.reviews else "unreviewed"
            continue
        if analyze is None:
            row["status"] = "verified"
            continue
        req = AnalyzeRequest(
            analysis_id=s.swing_id, video_url=str(path), camera_angle=s.camera_angle, club_type=s.club_type,
            selected_swing_index=s.swing_index, force_engine_version="v2", mode=s.mode,
        )
        try:
            result = await analyze(req)
            row["status"], row["reason"] = _outcome(s, result)
            if row["status"] == "compared":
                row.update(
                    engine_score=result.overall_score, engine_version=result.engine_version,
                    analysis_confidence=result.analysis_confidence, impact_sec=result.phase_timestamps.impact["start"],
                )
                if scores:
                    row["error"] = result.overall_score - row["coach_score"]
                else:
                    row["status"] = "unreviewed"
        except Exception as exc:
            # 单杆失败保留在分母中，错误文本可能包含完整路径，不随报告传出。
            row.update(status="failed", reason=type(exc).__name__)

    groups = {}
    for name in (split,) if split else ("calibration", "validation"):
        part = [r for r in rows if r["split"] == name]
        group = groups[name] = _summary(part)
        group["by_view_club"] = {
            f"{angle}/{club}": _summary([r for r in part if (r["camera_angle"], r["club_type"]) == (angle, club)])
            for angle, club in sorted({(r["camera_angle"], r["club_type"]) for r in part})
        }
    return {
        "rubric_id": manifest.rubric_id, "scale": manifest.scale, "check_only": analyze is None,
        "splits": groups, "rows": rows,
    }
