"""业绩报表快照：把全市场业绩报表落盘，让关键词选股在秒级返回。

为什么需要它：
- 关键词选股依赖 `ak.stock_yjbb_em()`，一次要取全市场 5800+ 行；
  本机 3~5 秒，但云端免费容器（0.1 CPU、新加坡机房回连东财）常要 60 秒以上，
  用户点「先看看能选出谁」会一直转圈，超时后前端直接报错。
- 业绩报表本身一天只变一次（且收盘后才更新），没必要每个请求都去拉。

策略：请求时只读内存/磁盘快照（毫秒级），网络刷新放到后台线程，
失败了保留旧快照继续可用 —— 这条链路永远不会因为东财抖动而让页面打不开。
"""

from __future__ import annotations

import gzip
import json
import threading
import time
from pathlib import Path
from typing import Any

# 只保留选股真正用到的列，5800 行压缩后约 150~250 KB
KEEP_COLUMNS = (
    "股票代码",
    "股票简称",
    "所处行业",
    "净资产收益率",
    "净利润-同比增长",
    "营业总收入-同比增长",
    "销售毛利率",
    "营业总收入-营业总收入",
    "每股收益",
)

SNAPSHOT_NAME = "industry_report.json.gz"

_lock = threading.Lock()
_refreshing = False


def candidate_paths() -> list[Path]:
    """快照的查找顺序：运行时数据目录 -> 系统临时目录 -> 仓库 seed 目录（随镜像分发）。

    容器里 `/app/data` 有时不可写（非 root 用户 + 只读挂载），
    刷新就会退到 /tmp 落盘，仍能撑到下一次重启。
    """
    import tempfile

    from app.config import BASE_DIR, DATA_DIR

    return [
        DATA_DIR / SNAPSHOT_NAME,
        Path(tempfile.gettempdir()) / f"astock_{SNAPSHOT_NAME}",
        BASE_DIR / "seed" / SNAPSHOT_NAME,
    ]


def _shrink(df: Any) -> list[dict[str, Any]]:
    """把 DataFrame 压成只含必要列的 list[dict]，同时把 NaN 换成 None。"""
    cols = [c for c in KEEP_COLUMNS if c in df.columns]
    if not cols:
        return []
    rows: list[dict[str, Any]] = []
    for rec in df[cols].to_dict("records"):
        clean: dict[str, Any] = {}
        for k, v in rec.items():
            if v is None:
                clean[k] = None
                continue
            if isinstance(v, float) and v != v:  # NaN
                clean[k] = None
                continue
            if hasattr(v, "item"):  # numpy 标量
                try:
                    v = v.item()
                except Exception:
                    v = str(v)
            if isinstance(v, float):
                v = round(v, 4)
            clean[k] = v
        rows.append(clean)
    return rows


def save(df: Any, period: str, path: Path | None = None) -> Path | None:
    """把报表写成 gzip JSON。返回实际写入路径，失败返回 None。"""
    rows = _shrink(df)
    if not rows:
        return None
    payload = {"period": period, "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"), "rows": rows}
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    # 默认落到第一个「写得进去」的位置：data/ 不可写时退到系统临时目录
    targets = [path] if path is not None else candidate_paths()[:-1]
    for target in targets:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(target.suffix + ".tmp")
            with gzip.open(tmp, "wb", compresslevel=6) as f:
                f.write(raw)
            tmp.replace(target)
            return target
        except Exception:
            continue
    return None


def load() -> tuple[Any, str, float]:
    """读快照，返回 (DataFrame, period, 快照年龄秒)。没有快照时返回 (None, "", -1)。"""
    for p in candidate_paths():
        if not p.exists():
            continue
        try:
            with gzip.open(p, "rb") as f:
                payload = json.loads(f.read().decode("utf-8"))
            rows = payload.get("rows") or []
            if not rows:
                continue
            import pandas as pd

            df = pd.DataFrame(rows)
            age = max(0.0, time.time() - p.stat().st_mtime)
            return df, str(payload.get("period") or ""), age
        except Exception:
            continue
    return None, "", -1.0


def refresh_from_network(period: str | None = None, quiet: bool = True) -> dict[str, Any]:
    """从东财拉一次最新报表并落盘。供后台线程 / 脚本调用，不要在请求主路径里直接调。"""
    global _refreshing
    with _lock:
        if _refreshing:
            return {"ok": False, "reason": "already_running"}
        _refreshing = True
    try:
        from app.fetchers import screener

        periods = screener.period_fallbacks(period or screener.latest_report_period())
        for p in periods:
            try:
                import akshare as ak

                df = ak.stock_yjbb_em(date=p)
            except Exception as exc:  # 网络/限流都走这里
                if not quiet:
                    print(f"[snapshot] {p} 拉取失败: {exc}")
                continue
            if df is None or getattr(df, "empty", True):
                continue
            path = save(df, p)
            if path:
                return {"ok": True, "period": p, "rows": len(df), "path": str(path)}
        return {"ok": False, "reason": "all_periods_failed"}
    finally:
        with _lock:
            _refreshing = False


def refresh_async(period: str | None = None) -> None:
    """后台刷新，调用即返回，绝不阻塞请求。"""
    with _lock:
        if _refreshing:
            return

    def _run() -> None:
        try:
            refresh_from_network(period, quiet=True)
        except Exception:
            pass

    threading.Thread(target=_run, name="report-snapshot-refresh", daemon=True).start()
