"""轮询 Render 线上是否换成新镜像：/openapi.json 里 preview 是否出现 get。

用法：python scripts/_wait_deploy.py [最多分钟数]
"""
from __future__ import annotations

import json
import sys
import time

import requests

BASE = "https://astock-radar.onrender.com"
LIMIT_MIN = int(sys.argv[1]) if len(sys.argv) > 1 else 15


def probe() -> tuple[str, str]:
    """返回 (preview 方法串, healthz 摘要)。"""
    methods = "?"
    health = "?"
    try:
        r = requests.get(f"{BASE}/openapi.json", timeout=20)
        doc = r.json()
        paths = doc.get("paths", {})
        methods = ",".join(sorted(paths.get("/api/sectors/preview", {}).keys())) or "missing"
    except Exception as exc:  # noqa: BLE001 - 诊断脚本
        methods = f"ERR:{type(exc).__name__}"
    try:
        h = requests.get(f"{BASE}/healthz", timeout=20)
        health = f"{h.status_code}:{h.text[:80]}"
    except Exception as exc:  # noqa: BLE001
        health = f"ERR:{type(exc).__name__}"
    return methods, health


def main() -> int:
    deadline = time.time() + LIMIT_MIN * 60
    i = 0
    while time.time() < deadline:
        i += 1
        methods, health = probe()
        stamp = time.strftime("%H:%M:%S")
        print(f"[{i:02d}] {stamp} preview={methods} health={health}", flush=True)
        if "get" in methods:
            print("DEPLOYED: 新镜像已上线", flush=True)
            return 0
        time.sleep(20)
    print("TIMEOUT: 超时未检测到新镜像", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
