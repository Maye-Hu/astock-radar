"""Render 控制台：让 agent（或我自己）直接管这台线上服务。

对应 Render 那封邮件里说的「把 coding agent 接到 Render 上」——
邮件推荐装官方 MCP，但那个要 MCP 客户端支持；这里用同一套 REST API 实现
deploy / logs / status / health 四件事，命令行直接可用，也能被 push_cloud.py 调用。

用法：
    python scripts/render_agent.py status            # 最近一次部署状态
    python scripts/render_agent.py deploy [--wait]   # 触发部署（可选等到上线）
    python scripts/render_agent.py logs [--deploy d] # 拉某次部署的日志
    python scripts/render_agent.py health            # 探测线上接口
    python scripts/render_agent.py services          # 列出账号下的服务（确认 service id）

凭据：
    RENDER_API_KEY  写到项目根 .env 里。获取方式：Render Dashboard
                    右上头像 → Account Settings → API Keys → Create API Key。
    没有 key 时，status / logs / services 会提示怎么拿；deploy / health 照常工作
    （前者用 .deploy_hook，后者只发 HTTP 请求）。

服务名与区域取自 render.yaml，默认 astock-radar。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
HOOK_FILE = ROOT / ".deploy_hook"

API = "https://api.render.com/v1"
SERVICE_NAME = "astock-radar"
PUBLIC_URL = "https://astock-radar.onrender.com"
HEALTH_PATH = "/api/overview"

# 本机 curl 走 schannel 会 SEC_E_NO_CREDENTIALS，统一用 urllib + 系统证书；
# 有 HTTPS_PROXY 时 urllib 会自动带上，不必手写。
TIMEOUT = 30


# ── 基础 ────────────────────────────────────────────────────────────────
def load_env() -> dict[str, str]:
    """读 .env（KEY=VALUE，忽略注释与空行）。已存在的环境变量优先。"""
    data: dict[str, str] = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            data[k.strip()] = v.strip().strip('"').strip("'")
    data.update({k: v for k, v in os.environ.items() if k in data or k.startswith("RENDER_")})
    return data


def api_key() -> str:
    return load_env().get("RENDER_API_KEY", "").strip()


def call(method: str, path: str, body: dict | None = None, key: str | None = None) -> tuple[int, dict | list | str]:
    """调 Render REST API。返回 (status, 解析后的内容)。"""
    key = key if key is not None else api_key()
    if not key:
        raise SystemExit(
            "缺少 RENDER_API_KEY。\n"
            "  1) 打开 https://dashboard.render.com/u/settings#api-keys\n"
            "  2) Create API Key，复制 rnd_ 开头的那串\n"
            "  3) 写进项目根目录 .env：RENDER_API_KEY=rnd_xxx\n"
            "  4) 重跑本命令"
        )
    url = f"{API}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {key}")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            raw = r.read().decode("utf-8", "replace")
            try:
                return r.status, json.loads(raw)
            except json.JSONDecodeError:
                return r.status, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except json.JSONDecodeError:
            return e.code, raw


def resolve_service(key: str = "") -> str:
    """按名字找 service id（可用 RENDER_SERVICE_ID 直接指定）。"""
    env = load_env()
    if env.get("RENDER_SERVICE_ID"):
        return env["RENDER_SERVICE_ID"]
    status, data = call("GET", "/services?limit=100", key=key or None)
    if status != 200 or not isinstance(data, list):
        raise SystemExit(f"列服务失败（HTTP {status}）：{str(data)[:300]}")
    for item in data:
        svc = item.get("service") or item
        if svc.get("name") == SERVICE_NAME:
            return svc["id"]
    names = [(item.get("service") or item).get("name") for item in data]
    raise SystemExit(f"没找到名为 {SERVICE_NAME} 的服务。账号下的服务：{names}")


def fmt_deploy(d: dict) -> str:
    dep = d.get("deploy") or d
    c = dep.get("commit") or {}
    return (
        f"{dep.get('id')}  {dep.get('status')}  "
        f"{str(dep.get('finishedAt') or dep.get('createdAt') or '')[:19]}  "
        f"{(c.get('message') or '').splitlines()[0][:60]}"
    )


# ── 子命令 ──────────────────────────────────────────────────────────────
def cmd_services(_args) -> int:
    status, data = call("GET", "/services?limit=100")
    if status != 200:
        print(f"HTTP {status}: {str(data)[:300]}")
        return 1
    for item in data:
        svc = item.get("service") or item
        print(f"{svc.get('id')}  {svc.get('name'):<24} {svc.get('type','')}  {svc.get('region','')}  {svc.get('suspended','')}")
    return 0


def cmd_status(_args) -> int:
    sid = resolve_service()
    status, data = call("GET", f"/services/{sid}/deploys?limit=5")
    if status != 200:
        print(f"HTTP {status}: {str(data)[:300]}")
        return 1
    print(f"service {sid}  最近 5 次部署：")
    for item in data:
        print("  " + fmt_deploy(item))
    return 0


def trigger_hook() -> str:
    """用 deploy hook 触发一次部署（不需要 API key）。"""
    if not HOOK_FILE.exists():
        return "未找到 .deploy_hook，跳过。"
    url = HOOK_FILE.read_text(encoding="utf-8").strip()
    req = urllib.request.Request(url, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            body = r.read().decode("utf-8", "replace")
            try:
                dep = json.loads(body).get("deploy", {})
                return f"已触发部署 {dep.get('id','')}（HTTP {r.status}）"
            except json.JSONDecodeError:
                return f"已触发部署（HTTP {r.status}）"
    except urllib.error.HTTPError as e:
        return f"触发失败 HTTP {e.code}：{e.read().decode('utf-8','replace')[:200]}"
    except Exception as e:  # noqa: BLE001
        return f"触发失败：{type(e).__name__} {e}"


def probe_version() -> tuple[str, dict]:
    """取线上版本指纹。返回 (状态, {commit, started_at, pid})。"""
    import base64

    env = load_env()
    url = f"{PUBLIC_URL}/api/version"
    req = urllib.request.Request(url, method="GET")
    user, pwd = env.get("WEB_AUTH_USER", ""), env.get("WEB_AUTH_PASS", "")
    if user and pwd:
        tok = base64.b64encode(f"{user}:{pwd}".encode()).decode()
        req.add_header("Authorization", f"Basic {tok}")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return f"HTTP {r.status}", json.loads(r.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code}", {}
    except Exception as e:  # noqa: BLE001
        return f"{type(e).__name__}: {e}", {}


def local_head() -> str:
    """本机（部署目录）当前提交 SHA。"""
    deploy_dir = ROOT / "dist" / "cloud-app-deploy"
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=deploy_dir, capture_output=True, text=True, timeout=20
        )
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception:  # noqa: BLE001
        return ""


def probe_health() -> tuple[bool, str]:
    """只打 HTTP，不走 API key：确认线上真的在跑。"""
    import base64

    env = load_env()
    url = f"{PUBLIC_URL}{HEALTH_PATH}"
    req = urllib.request.Request(url, method="GET")
    user, pwd = env.get("WEB_AUTH_USER", ""), env.get("WEB_AUTH_PASS", "")
    if user and pwd:
        tok = base64.b64encode(f"{user}:{pwd}".encode()).decode()
        req.add_header("Authorization", f"Basic {tok}")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.status == 200, f"HTTP {r.status}  {len(r.read())} bytes"
    except urllib.error.HTTPError as e:
        return e.code == 200, f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


# ── 部署状态判定 ────────────────────────────────────────────────────────
# Render 的 deploy.status 取值。区分「还在正常推进」和「已经死了」，是判断
# “等了很久到底是构建慢还是出问题”的唯一可靠依据——光看 HTTP 探测做不到，
# 因为构建期间旧实例一直健康返回 200，看起来和卡死一模一样。
ACTIVE_STATUS = {
    "created",
    "build_in_progress",
    "update_in_progress",
    "pre_deploy_in_progress",
    "pre_deploy_in_progress",
}
DEAD_STATUS = {"build_failed", "canceled", "deactivated", "pre_deploy_failed"}


def latest_deploy(sid: str, key: str) -> dict:
    """最近一次部署对象（含 id/status/commit）。失败返回 {}。"""
    try:
        status, data = call("GET", f"/services/{sid}/deploys?limit=1", key=key)
    except SystemExit:
        return {}
    if status != 200 or not isinstance(data, list) or not data:
        return {}
    item = data[0]
    dep = item.get("deploy") or item
    return dep if isinstance(dep, dict) else {}


def cancel_deploy(sid: str, deploy_id: str, key: str) -> str:
    """取消一次进行中的部署（判断为卡死时用）。"""
    try:
        status, body = call("POST", f"/services/{sid}/deploys/{deploy_id}/cancel", key=key)
        return f"HTTP {status} {str(body)[:120]}"
    except SystemExit:
        return "缺少 API key"


def wait_online(
    limit_sec: int = 900,
    interval: int = 15,
    prev_commit: str | None = None,
    expect_commit: str | None = None,
    prev_deploy_id: str = "",
    stall_limit: int = 600,
    auto_cancel: bool = True,
) -> bool:
    """轮询直到线上换成新代码；顺手判断“是构建慢还是出了 bug”。

    判据分三层，任一层给出结论就退出，不做无意义的干等：
      1. 有 API key → 直接读部署对象 status。build_failed/canceled 立刻判死；
         处于 created/build_in_progress/update_in_progress 则确认在正常推进。
      2. 没有 key → 看三个“进展信号”：线上 start 时间变化（容器重启过）、
         HTTP 非 200（实例在切换）、部署状态变化。有信号就继续等。
      3. 连续 stall_limit 秒没有任何信号、且线上始终是旧版本 → 判定卡死
         （hook 没生效或构建早就失败了），自动取消该次部署并返回失败。

    比对本机 `git rev-parse HEAD` 是错的：push 走 GitHub Contents API 兜底时
    远端会重新生成 SHA，和本地永远不同。基准只能是“触发前读到的线上 commit”。
    """
    base = (prev_commit or "").strip()[:12]
    want = (expect_commit or "").strip()[:12]
    key = api_key()
    sid = ""
    if key:
        try:
            sid = resolve_service(key)
        except SystemExit:
            sid = ""
    if not key:
        print("  （未配 RENDER_API_KEY：只能靠 HTTP 探测，判断不了构建是慢还是挂了）")

    t0 = time.time()
    last_signal = t0
    seen_started = ""
    seen_status = ""
    last_note = "启动"
    while time.time() - t0 < limit_sec:
        elapsed = int(time.time() - t0)

        # 1) 权威进度（有 key 才有）
        dep: dict = {}
        if key and sid:
            dep = latest_deploy(sid, key)
        dstat = str(dep.get("status", "") or "")
        did = str(dep.get("id", "") or "")

        if dstat in DEAD_STATUS:
            print(f"  ✗ 部署已失败：status={dstat}  deploy={did}")
            print(f"    看原因：python scripts/render_agent.py logs --deploy {did}")
            return False

        # 新部署已 live 就算完成。这条优先于 commit 比对：重新部署同一个 commit 时
        # （no-op deploy），RENDER_GIT_COMMIT 和容器 start 时间都不变，只有 deploy id 会换。
        if dstat == "live" and did and did != prev_deploy_id:
            ok2, info2 = probe_health()
            print(f"  部署已 live（用时 {elapsed}s）：{did}  {info2 if ok2 else '健康检查未通过'}")
            return bool(ok2)

        # 2) HTTP 探测
        ok, info = probe_health()
        _, ver = probe_version()
        got = str(ver.get("commit", "") or "").strip()
        started = str(ver.get("started_at", "") or "").strip()

        if got and (got[:12] == want or (not want and got[:12] != base)):
            print(f"  线上已就绪（用时 {elapsed}s）：commit={got[:12]} started={started}")
            return True

        # 3) 进展信号
        if not ok:
            last_signal = time.time()
        if started and started != seen_started:
            seen_started = started
            last_signal = time.time()
        if dstat and dstat != seen_status:
            seen_status = dstat
            last_signal = time.time()
        # 只要部署对象说“正在推进”，就算有进展——它可能在这个状态上停好几分钟
        if dstat in ACTIVE_STATUS:
            last_signal = time.time()

        idle = int(time.time() - last_signal)
        if dstat:
            last_note = f"部署 {dstat}"
        elif ok:
            last_note = "旧版本仍健康"
        else:
            last_note = info
        print(f"  …{elapsed}s  无进展 {idle}s  {last_note}  commit={got[:12] or '未知'}")

        # 4) 卡死判定
        if idle >= stall_limit:
            print(f"  ✗ 连续 {idle}s 没有任何进展：没有重启、没有状态变化、线上始终是旧版本")
            print("    结论：这已经不是构建慢，是构建没起来 / 早就失败了 / deploy hook 没生效")
            if auto_cancel and key and sid and did:
                print(f"    取消这次部署：{cancel_deploy(sid, did, key)}")
            print(f"    复查：python scripts/render_agent.py status；日志：logs --deploy {did}")
            return False

        time.sleep(interval)

    print(f"  {limit_sec}s 到点仍未上线（最后状态：{last_note}），请 status/logs 复查")
    return False


def cmd_deploy(args) -> int:
    # 部署前先记录基准：线上 commit + 当前最新 deploy id。
    # 只记 commit 是不够的——重新部署同一个 commit 时 commit 不会变，
    # 只有 deploy id 会换成新的。
    prev, prev_dep = "", ""
    key = api_key()
    try:
        prev = str(probe_version()[1].get("commit", "") or "")
    except Exception:  # noqa: BLE001
        prev = ""
    if key:
        try:
            prev_dep = str(latest_deploy(resolve_service(key), key).get("id", "") or "")
        except SystemExit:
            prev_dep = ""
    print(f"部署前：commit={prev[:12] or '未知'}  deploy={prev_dep or '未知'}")
    print(trigger_hook())
    if args.wait:
        print("等待 online…（有 key 时会显示部署阶段，失败会立即判死）")
        return 0 if wait_online(args.timeout, prev_commit=prev, prev_deploy_id=prev_dep) else 1
    return 0


def cmd_logs(args) -> int:
    sid = resolve_service()
    dep_id = args.deploy
    if not dep_id:
        status, data = call("GET", f"/services/{sid}/deploys?limit=1")
        if status != 200 or not data:
            print(f"取最近部署失败 HTTP {status}")
            return 1
        dep_id = (data[0].get("deploy") or data[0]).get("id")
    status, data = call("GET", f"/services/{sid}/deploys/{dep_id}/logs")
    if status != 200:
        print(f"HTTP {status}: {str(data)[:300]}")
        return 1
    logs = data.get("logs") if isinstance(data, dict) else data
    if not logs:
        print("（这次部署没有返回日志）")
        return 0
    for entry in logs:
        print(entry.get("message", "").rstrip() if isinstance(entry, dict) else str(entry))
    return 0


def cmd_health(_args) -> int:
    ok, info = probe_health()
    print(("OK   " if ok else "FAIL ") + PUBLIC_URL + HEALTH_PATH + "  " + info)
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Render 线上服务控制台")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("services", help="列出账号下的服务").set_defaults(func=cmd_services)
    sub.add_parser("status", help="最近几次部署状态").set_defaults(func=cmd_status)

    d = sub.add_parser("deploy", help="触发一次部署")
    d.add_argument("--wait", action="store_true", help="触发后轮询到线上就绪")
    d.add_argument("--timeout", type=int, default=600, help="等待上限（秒），默认 600")
    d.set_defaults(func=cmd_deploy)

    g = sub.add_parser("logs", help="拉部署日志")
    g.add_argument("--deploy", default="", help="部署 id，默认最近一次")
    g.set_defaults(func=cmd_logs)

    sub.add_parser("health", help="探测线上接口").set_defaults(func=cmd_health)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
