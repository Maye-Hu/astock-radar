"""手动回填估值快照（用于「近一月」趋势视图）。

线上部署时 app/main.py 会在首次访问 /api/daily 且历史不足时后台自动跑一次；
这个脚本用于本机手动补数或调试。

用法：
    python scripts/backfill_daily.py            # 默认 30 个交易日
    python scripts/backfill_daily.py --days 60
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from app.backfill import backfill  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30)
    args = ap.parse_args()
    backfill(args.days, verbose=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
