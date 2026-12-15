"""本地逐杆对照。用法见 docs/release-notes/swing-coach-blind-review.md。"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import tempfile
from pathlib import Path

from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main() -> int:
    parser = argparse.ArgumentParser(description="用本地 V2 全挥杆管线对照已封存的教练盲评")
    parser.add_argument("manifest", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-only", action="store_true", help="仅核验清单与原片哈希")
    mode.add_argument("--predict-unreviewed", action="store_true", help="额外推理尚无评价的原片，仅供内部封存")
    parser.add_argument("--split", choices=["calibration", "validation"], help="仅运行指定组，仍核对全局隔离")
    args = parser.parse_args()

    # 在独立 CLI 进程首次导入应用前关闭上传、Redis 和 URL 改写，强制本地真引擎。
    os.environ.update(
        AI_ENGINE_MOCK_MODE="false", AI_ENGINE_DERIVED_ASSETS_ENABLED="false",
        REDIS_URL="", M7_V2_REDIS_URL="", EXTRA_INTERNAL_URL_REWRITES="", MINIO_PUBLIC_ENDPOINT="",
    )
    from app.ecs.coach_comparison import Manifest, compare

    try:
        manifest = Manifest.model_validate_json(args.manifest.read_bytes())
    except ValidationError as exc:
        for e in exc.errors(include_input=False, include_url=False):
            print(".".join(map(str, e["loc"])), e["msg"], file=sys.stderr)
        return 2
    except OSError:
        print("无法读取本地清单", file=sys.stderr)
        return 2

    analyze = None
    if not args.check_only:
        logging.disable(logging.CRITICAL)  # 引擎日志含原片完整路径，标准输出只写 JSON。
        from app.config import settings
        from app.main import analyze
        from app.storage import get_storage

        if settings.AI_ENGINE_MOCK_MODE or get_storage().enabled:
            parser.error("请在独立进程中关闭模拟分析和衍生产物上传")
    with tempfile.TemporaryDirectory(prefix="golf-coach-") as tmp:
        tempfile.tempdir = tmp  # 转码失败或无有效挥杆时，一并清理临时文件。
        report = asyncio.run(compare(
            manifest, args.manifest.resolve().parent, analyze,
            split=args.split, predict_unreviewed=args.predict_unreviewed,
        ))
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    return int(any(r["status"] in {"failed", "mismatch"} for r in report["rows"]))


if __name__ == "__main__":
    raise SystemExit(main())
