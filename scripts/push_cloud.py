"""一键更新云端站点：打包 -> 覆盖部署目录 -> 提交 -> 推送。

由 scripts/push_cloud.bat 调用。设计要点：
1. bat 保持纯 ASCII（cmd 解析中文会错位），中文全部由本脚本 print；
2. 用 SetConsoleOutputCP(65001) 打开控制台 UTF-8，避免乱码；
3. 所有外部命令流式回显，每一步立刻打印，不会长时间静默。
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "dist" / "cloud-app-deploy"
ZIP = ROOT / "dist" / "cloud-app.zip"
LOG_DIR = ROOT / "logs"
REPO = "https://github.com/Maye-Hu/astock-radar.git"


def _init_console() -> None:
    try:
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
    except Exception:
        pass
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


_LOG_PATH = ROOT / "logs" / "push_cloud.log"
_log_fh = None


def emit(text: str = "") -> None:
    """同时打到屏幕和日志文件，任何一步失败都能回看。"""
    print(text, flush=True)
    global _log_fh
    try:
        if _log_fh is None:
            _LOG_PATH.parent.mkdir(exist_ok=True)
            _log_fh = open(_LOG_PATH, "w", encoding="utf-8", errors="replace")
        _log_fh.write(text + "\n")
        _log_fh.flush()
    except Exception:
        pass


def step(text: str) -> None:
    emit(f"\n{text}")


def info(text: str) -> None:
    emit(f"    {text}")


def bad(text: str) -> None:
    emit(f"    ! {text}")


def run(cmd: list[str], cwd: Path | None = None, quiet: bool = False) -> int:
    """流式执行外部命令，边跑边打印。"""
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip("\r\n")
        if not line.strip():
            continue
        if quiet and line.strip().startswith(("Cloning into", "remote:", "warning:")):
            continue
        emit(f"    {line}")
    proc.wait()
    return proc.returncode


def human(n: int) -> str:
    for unit in ("B", "KB", "MB"):
        if n < 1024:
            return f"{n:.0f}{unit}"
        n = n / 1024  # type: ignore[assignment]
    return f"{n:.1f}GB"


def main() -> int:
    _init_console()
    started = time.time()

    emit("=" * 56)
    emit("  一键更新云端站点")
    emit("=" * 56)

    LOG_DIR.mkdir(exist_ok=True)

    # ---------- 1/4 打包 ----------
    step("[1/4] 正在打包（把当前数据库做成种子库）...")
    py = ROOT / ".venv" / "Scripts" / "python.exe"
    if not py.exists():
        bad(f"找不到 Python：{py}")
        bad("请确认项目根目录下存在 .venv 虚拟环境。")
        return 1

    if run([str(py), "scripts/build_hf_bundle.py"], cwd=ROOT) != 0:
        bad("打包失败，错误见上方。")
        return 1

    src = ROOT / "dist" / "hf-space.zip"
    if not src.exists():
        bad(f"打包后没有找到 {src}")
        return 1
    shutil.copyfile(src, ZIP)
    info(f"打包完成：dist/cloud-app.zip（{human(ZIP.stat().st_size)}）")

    # ---------- 2/4 准备部署目录 ----------
    step("[2/4] 准备部署目录...")
    has_git = (DEPLOY / ".git").exists()
    if has_git:
        info("已有 git 仓库，保留 .git，只覆盖文件")
        for item in DEPLOY.iterdir():
            if item.name == ".git":
                continue
            if item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
            else:
                try:
                    item.unlink()
                except OSError:
                    pass
    else:
        info("首次运行：正在从 GitHub 拉取仓库（需要联网，最多 60 秒）...")
        if DEPLOY.exists():
            shutil.rmtree(DEPLOY, ignore_errors=True)
        code = run(["git", "clone", "--depth", "1", REPO, str(DEPLOY)], quiet=True)
        if code != 0 or not (DEPLOY / ".git").exists():
            bad("拉取仓库失败。常见原因：")
            bad("  1) 网络连不上 GitHub —— 开代理后重试")
            bad("  2) 提示 Authentication failed —— 会弹窗要你登录 GitHub，登录即可")
            return 1

    info("正在解压覆盖...")
    with zipfile.ZipFile(ZIP) as zf:
        zf.extractall(DEPLOY)
    info("文件已更新为最新版本")

    # ---------- 3/4 提交 ----------
    step("[3/4] 提交到本地仓库...")
    run(["git", "add", "-A"], cwd=DEPLOY)
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(DEPLOY),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    ).stdout.strip()
    if status:
        msg = time.strftime("更新：%Y-%m-%d %H:%M")
        code = run(
            [
                "git",
                "-c",
                "user.name=Maye-Hu",
                "-c",
                "user.email=Maye-Hu@users.noreply.github.com",
                "commit",
                "-m",
                msg,
            ],
            cwd=DEPLOY,
        )
        if code != 0:
            bad("提交失败，错误见上方。")
            return 1
    else:
        info("没有需要提交的改动（内容与线上一致）")

    # ---------- 4/4 推送 ----------
    step("[4/4] 推送到 GitHub（首次需要输入一次凭据）...")
    # wincred 会把凭据存进 Windows 凭据管理器，第二次开始无需再输入
    code = run(["git", "-c", "credential.helper=wincred", "push", "origin", "main"], cwd=DEPLOY)
    if code != 0:
        # 本机 schannel 偶尔整体失效（git/curl 都报 SEC_E_NO_CREDENTIALS），
        # 这时 git 传输协议走不通，改用 REST API 直接提交同样的文件内容
        info("git push 失败，改用 GitHub API 推送（绕开本机 schannel）...")
        code = run([sys.executable, str(ROOT / "scripts" / "push_via_github_api.py"), str(DEPLOY)])
    if code != 0:
        bad("推送失败。按提示处理：")
        bad("  - 提示 could not read Username / No such device：请改用 scripts\\push_once.bat 手动输入一次")
        bad("  - 提示 Authentication failed：GitHub 不收登录密码，密码处要粘贴 Personal Access Token")
        bad("  - 提示 no upstream branch：git push -u origin main")
        bad("  - 提示网络超时：开代理后重试")
        return 1

    emit()
    emit("=" * 56)
    emit("  推送成功！")
    emit(f"  用时 {time.time() - started:.1f} 秒")
    emit("  Render 会在 5-10 分钟内自动重新部署")
    emit("  网址：https://astock-radar.onrender.com")
    emit("=" * 56)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        emit("\n已取消")
        sys.exit(1)
    except Exception as exc:  # noqa: BLE001
        emit(f"\n! 意外错误：{type(exc).__name__}: {exc}")
        sys.exit(1)
