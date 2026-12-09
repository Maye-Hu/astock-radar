"""打包成可直接上传 Hugging Face Spaces / Render 的 zip。

产物：dist/hf-space.zip
内含：app/、scripts/、requirements.txt、Dockerfile、README.md（HF 版）、.gitignore
排除：.venv、data、logs、docs、tests、__pycache__、.env、tools

用法：python scripts/build_hf_bundle.py
"""

from __future__ import annotations

import shutil
import sqlite3
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
ZIP_PATH = DIST / "hf-space.zip"
# 种子库直接落在项目根 seed/，本地与容器都用同一路径
SEED_PATH = ROOT / "seed" / "radar.db"
# 演示库里必须清掉的东西：个人持仓、私有 API Key
SEED_PURGE_SETTINGS = ("llm_api_key", "llm_base_url", "llm_model")

INCLUDE_DIRS = ("app", "scripts")
INCLUDE_FILES = ("requirements.txt", "render.yaml")
EXCLUDE_DIR_NAMES = {"__pycache__", ".pytest_cache", ".git", "node_modules"}


def iter_files() -> list[tuple[Path, str]]:
    items: list[tuple[Path, str]] = []
    for name in INCLUDE_DIRS:
        base = ROOT / name
        if not base.exists():
            continue
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            if any(part in EXCLUDE_DIR_NAMES for part in path.parts):
                continue
            if path.suffix in {".pyc", ".pyo"}:
                continue
            items.append((path, str(path.relative_to(ROOT)).replace("\\", "/")))
    for name in INCLUDE_FILES:
        path = ROOT / name
        if path.exists():
            items.append((path, name))
    return items


def build_seed_db() -> Path | None:
    """把本地库复制一份做演示种子库：去掉持仓与 API Key，其余分析结果全保留。"""
    src = ROOT / "data" / "radar.db"
    if not src.exists():
        print("!! 未找到 data/radar.db，将打包成空库版本")
        return None
    SEED_PATH.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(3):
        try:
            if SEED_PATH.exists():
                SEED_PATH.unlink()
            shutil.copy2(src, SEED_PATH)
            break
        except (PermissionError, OSError) as exc:
            if attempt == 2:
                print(f"!! 无法写入种子库（{exc}），请关闭正在运行的看板服务后重试")
                raise SystemExit(1) from exc
            time.sleep(1.0)

    conn = sqlite3.connect(SEED_PATH)
    try:
        try:
            conn.execute("DELETE FROM positions")
        except sqlite3.OperationalError:
            pass
        for key in SEED_PURGE_SETTINGS:
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        conn.commit()
        # VACUUM 只是压缩体积，某些环境（临时目录不可写、被安全软件锁定）会报
        # "unable to open database file"，失败不影响打包，直接跳过即可。
        try:
            conn.execute("VACUUM")
        except sqlite3.OperationalError:
            pass
    finally:
        conn.close()

    size_mb = SEED_PATH.stat().st_size / 1024 / 1024
    print(f"种子库 {SEED_PATH}  ({size_mb:.2f} MB) 已剔除持仓与 API Key")
    return SEED_PATH


def main() -> int:
    DIST.mkdir(parents=True, exist_ok=True)
    if ZIP_PATH.exists():
        ZIP_PATH.unlink()

    with zipfile.ZipFile(ZIP_PATH, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for src, arc in iter_files():
            zf.write(src, arc)
        # 平台专用文件改名到根目录
        dockerfile = ROOT / "deploy" / "Dockerfile"
        if dockerfile.exists():
            zf.write(dockerfile, "Dockerfile")
        hf_readme = ROOT / "deploy" / "HF-SPACES-README.md"
        if hf_readme.exists():
            zf.write(hf_readme, "README.md")

        # 开箱即有数据的种子库：容器启动时复制到 /data/radar.db
        seed = build_seed_db()
        if seed is not None:
            zf.write(seed, "seed/radar.db")

        # 业绩报表快照：容器里第一次「关键词选股」直接读这个文件（毫秒级），
        # 不再现拉全市场 5800+ 行（云端要 60 秒以上）
        report_snap = ROOT / "seed" / "industry_report.json.gz"
        if not report_snap.exists():
            report_snap = ROOT / "data" / "industry_report.json.gz"
        if report_snap.exists():
            zf.write(report_snap, "seed/industry_report.json.gz")
            print(f"     打包业绩快照 {report_snap.name} "
                  f"({report_snap.stat().st_size / 1024:.0f} KB)")
        else:
            print("!! 未找到 industry_report.json.gz，容器首次选股会较慢")
        zf.writestr(
            ".gitignore",
            ".venv/\ndata/\nlogs/\n__pycache__/\n*.pyc\n.env\ntools/\ndocs/\n",
        )
        zf.writestr(
            ".dockerignore",
            ".venv\ndata\nlogs\ndocs\ntests\ntools\n__pycache__\n*.pyc\n.env\n",
        )

    size_mb = ZIP_PATH.stat().st_size / 1024 / 1024
    print(f"已生成 {ZIP_PATH}  ({size_mb:.2f} MB)")
    with zipfile.ZipFile(ZIP_PATH) as zf:
        names = zf.namelist()
    print(f"共 {len(names)} 个文件，前 12 个：")
    for n in names[:12]:
        print("  ", n)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
