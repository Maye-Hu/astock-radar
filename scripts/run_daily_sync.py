"""每日盘后静默抓取与估值重算入口（供 Windows 计划任务调用，或手动批量同步）。"""

from __future__ import annotations

import logging
import sys
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from app.config import LOG_DIR
from app.db import init_db
from app.pipeline import sync_all_active
from app.universe import seed_presets_if_empty


def main() -> int:
    log_file = LOG_DIR / f"daily_sync_{datetime.now().strftime('%Y%m')}.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.FileHandler(log_file, encoding="utf-8")],
    )
    logging.info("开始执行每日盘后全池同步...")
    init_db()
    seed_presets_if_empty()
    result = sync_all_active(trigger_type="scheduled")
    logging.info("同步结束: %s", result)
    return 0 if result["status"] in ("success", "partial") else 1


if __name__ == "__main__":
    raise SystemExit(main())
