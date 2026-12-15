"""诊断项对训练、教练与分享的可见性。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.models.analysis import AnalysisIssue


def is_visible_issue(issue: AnalysisIssue | dict) -> bool:
    """引擎原始结果与已入库诊断使用同一规则，旧报告缺少分级时继续可用。"""
    tier = issue.get("confidence_tier") if isinstance(issue, dict) else getattr(issue, "confidence_tier", None)
    return tier != "hidden"
