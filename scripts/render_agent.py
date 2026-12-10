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


def wait_online(
    limit_sec: int = 600,
    interval: int = 15,
    prev_commit: str | None = None,
    expect_commit: str | None = None,
) -> bool:
    """轮询直到线上跑的就是这份新代码。

    只看到 HTTP 200 是不够的——旧实例还在应答同样返回 200。
    默认用 prev_commit（触发部署前读到的线上 commit）作基准：等到它变了才算上线。
    本机 git push 走的是 GitHub Contents API 兜底路径时，远端会重新生成 commit SHA，
    与本地 HEAD 对不上，所以 expect_commit 只在显式传入时才比对。
    """
    base = (prev_commit or "").strip()
    want = (expect_commit or "").strip()[:12]
    start = time.time()
    while time.time() - start < limit_sec:
        ok, info = probe_health()
        vstatus, ver = probe_version()
        got = str(ver.get("commit", "")).strip()
        elapsed = int(time.time() - start)
        changed = bool(got) and got != base
        matched = bool(want) and got[:12] == want
        if ok and (matched or (not want and changed)):
            print(f"  线上已就绪（用时 {elapsed}s）：{info} commit={got[:12] or '未知'}")
            return True
        if not ok:
            print(f"  …等待中 {elapsed}s：{info}")
        elif not got:
            print(f"  …线上在跑但读不到 commit {elapsed}s")
        else:
            print(f"  …旧版本仍在应答 {elapsed}s：commit={got[:12]}，基线 {base[:12] or '无'}")
        time.sleep(interval)
    print(f"  {limit_sec}s 内未就绪，稍后手动 python scripts/render_agent.py health")
    return False


def cmd_deploy(args) -> int:
    print(trigger_hook())
    if args.wait:
        print("等待 online…")
        return 0 if wait_online(args.timeout) else 1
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
