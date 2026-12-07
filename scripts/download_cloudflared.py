"""下载 cloudflared 到 tools/（走系统代理，规避 Windows schannel 证书问题）。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

URL = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
DST = Path(__file__).resolve().parent.parent / "tools" / "cloudflared.exe"


def _progress(done: int, total: int) -> None:
    if total:
        pct = done * 100 // total
        sys.stdout.write(f"\r  {done/1024/1024:5.1f} MB / {total/1024/1024:5.1f} MB ({pct}%)")
    else:
        sys.stdout.write(f"\r  {done/1024/1024:5.1f} MB")
    sys.stdout.flush()


def main() -> int:
    import urllib.request

    DST.parent.mkdir(parents=True, exist_ok=True)
    opener = urllib.request.build_opener()
    opener.addheaders = [("User-Agent", "Mozilla/5.0")]
    with opener.open(URL, timeout=60) as resp, open(DST, "wb") as fh:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            fh.write(chunk)
            done += len(chunk)
            _progress(done, total)
    print(f"\n已保存到 {DST}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
