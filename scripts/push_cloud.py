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
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "dist" / "cloud-app-deploy"
ZIP = ROOT / "dist" / "cloud-app.zip"
LOG_DIR = ROOT / "logs"
REPO = "https://github.com/Maye-Hu/astock-radar.git"

# Render 的 Deploy Hook 属于凭据：只存在本机 ROOT/.deploy_hook（已在 .gitignore），
# 绝不提交、绝不打进 dist/cloud-app-deploy。
HOOK_FILE = ROOT / ".deploy_hook"


def trigger_deploy() -> str:
    """调 Render Deploy Hook 触发一次部署；返回一行给用户看的说明。

    该仓库没有安装 GitHub webhook，push 之后 Render 不会自己动，
    所以每轮推送都由这里显式触发一次。
    """
    try:
        url = HOOK_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return "未找到 .deploy_hook，已跳过自动部署（请到 Render 控制台手动 Deploy）"
    if not url:
        return " .deploy_hook 为空，已跳过自动部署"
    try:
        req = urllib.request.Request(url, method="POST")
        with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310 - 固定官方域名
            body = resp.read(200).decode("utf-8", "replace")
        return f"已触发 Render 部署（HTTP {resp.status}）：{body.strip() or '{}'}，约 2-5 分钟生效"
    except Exception as exc:  # noqa: BLE001 - 部署失败不该抹掉推送成功的结论
        bad(f"Deploy Hook 调用失败：{type(exc).__name__}: {exc}")
        return "推送成功，但自动部署触发失败，请到 Render 控制台手动 Deploy"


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

    # ---------- 5/5 触发 Render 部署 ----------
    want_wait = "--wait" in sys.argv
    prev_commit = ""
    prev_dep = ""
    if want_wait:
        try:
            sys.path.insert(0, str(ROOT / "scripts"))
            from render_agent import api_key, latest_deploy, probe_version, resolve_service  # noqa: PLC0415

            prev_commit = str(probe_version()[1].get("commit", "") or "")
            k = api_key()
            if k:
                prev_dep = str(latest_deploy(resolve_service(k), k).get("id", "") or "")
            emit(f"  部署前：commit={prev_commit[:12] or '未知'}  deploy={prev_dep or '未知'}")
        except Exception as exc:  # noqa: BLE001
            emit(f"  ! 读线上版本失败（继续）：{type(exc).__name__}: {exc}")

    deploy_note = trigger_deploy()
    emit(f"  {deploy_note}")
    emit("  网址：https://astock-radar.onrender.com")

    # ---------- 6/6 可选：等到线上真的换成新版本 ----------
    if want_wait:
        emit("  等待线上就绪（Render 一般 2-5 分钟）…")
        try:
            sys.path.insert(0, str(ROOT / "scripts"))
            from render_agent import wait_online  # noqa: PLC0415

            wait_online(limit_sec=600, interval=15, prev_commit=prev_commit, prev_deploy_id=prev_dep)
        except Exception as exc:  # noqa: BLE001
            emit(f"  ! 等待过程出错（不影响已完成的推送）：{type(exc).__name__}: {exc}")
    else:
        emit("  想等它上线再退出：python scripts/render_agent.py deploy --wait")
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
