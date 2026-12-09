"""轮询 Render 是否已部署新版本：判据 = openapi 里 /api/sectors/preview 出现 get。"""

import sys
import time

import requests

OPENAPI = "https://astock-radar.onrender.com/openapi.json"


def probe() -> tuple[bool, str]:
    r = requests.get(OPENAPI, timeout=90)
    j = r.json()
    methods = sorted((j.get("paths", {}).get("/api/sectors/preview") or {}).keys())
    return ("get" in methods), ",".join(methods)


for i in range(50):
    try:
        ok, methods = probe()
        print(f"[{i:02d}] {time.strftime('%H:%M:%S')} preview methods={methods or '(无)'}", flush=True)
        if ok:
            print("新版本已上线（GET+POST 双入口）", flush=True)
            sys.exit(0)
    except Exception as exc:  # noqa: BLE001
        print(f"[{i:02d}] 异常 {type(exc).__name__}: {str(exc)[:100]}", flush=True)
    time.sleep(25)
print("等待超时：Render 可能没开自动部署，需要在控制台点 Manual Deploy", flush=True)
sys.exit(1)
