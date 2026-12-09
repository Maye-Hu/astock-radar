"""当 git push 因本机 schannel 凭据故障（SEC_E_NO_CREDENTIALS）失败时，
用 HTTP smart 协议手工推送：自己打 pack + pkt-line，requests 走系统代理。

用法：python scripts/push_via_api.py [仓库目录]
凭据从 git credential（wincred）里取，不写死 token。
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import requests

PUSH_URL = "https://github.com/Maye-Hu/astock-radar.git/git-receive-pack"
REFS_URL = "https://github.com/Maye-Hu/astock-radar.git/info/refs?service=git-receive-pack"


def git(repo: Path, *args: str, stdin: bytes | None = None) -> bytes:
    out = subprocess.run(
        ["git", *args], cwd=repo, input=stdin,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if out.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} 失败：\n{out.stderr.decode('utf8', 'replace')}")
    return out.stdout


def pkt(data: bytes) -> bytes:
    return f"{len(data) + 4:04x}".encode() + data


def credential() -> tuple[str, str]:
    out = subprocess.run(
        ["git", "-c", "credential.helper=wincred", "credential", "fill"],
        input=b"protocol=https\nhost=github.com\n\n",
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ).stdout.decode()
    kv = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    if "password" not in kv:
        raise SystemExit("wincred 里没有 github.com 的凭据")
    return kv.get("username", ""), kv["password"]


def main() -> int:
    repo = Path(sys.argv[1] if len(sys.argv) > 1 else "dist/cloud-app-deploy").resolve()
    new_sha = git(repo, "rev-parse", "HEAD").decode().strip()

    user, token = credential()
    auth = (user, token)

    refs = requests.get(REFS_URL, auth=auth, timeout=60)
    if refs.status_code != 200:
        raise SystemExit(f"取远端 refs 失败：{refs.status_code}")
    # 响应是 pkt-line：先是 "# service=..."，flush，然后 "<sha> refs/heads/main\0caps"
    text = refs.content.decode("utf8", "replace")
    old_sha = ""
    for line in text.splitlines():
        line = line.lstrip("\x00")
        m = re.search(r"([0-9a-f]{40}) refs/heads/main", line)
        if m:
            old_sha = m.group(1)
            break
    print(f"远端 main = {old_sha or '(空)'}")
    print(f"本地 HEAD = {new_sha}")
    if old_sha == new_sha:
        print("两边一致，无需推送")
        return 0

    if old_sha and subprocess.run(["git", "cat-file", "-e", old_sha], cwd=repo,
                                  stderr=subprocess.DEVNULL).returncode != 0:
        # 远端有本地没有的提交：浅克隆补回来再推
        print("本地缺远端提交，先 fetch...")
        git(repo, "fetch", "origin", "main")
        old_sha = git(repo, "rev-parse", "FETCH_HEAD").decode().strip()

    base = old_sha or "0" * 40
    revs = f"{new_sha}\n^{old_sha}\n".encode() if old_sha else f"{new_sha}\n".encode()
    pack = git(repo, "pack-objects", "--stdout", "--revs", "--thin",
               "--delta-base-offset", "-q", stdin=revs)
    print(f"pack = {len(pack) / 1024:.0f} KB")

    body = pkt(f"{base} {new_sha} refs/heads/main\0 report-status side-band-64k\n".encode())
    body += pkt(b"") + pack

    resp = requests.post(
        PUSH_URL, data=body, auth=auth, timeout=300,
        headers={"Content-Type": "application/x-git-receive-pack-request",
                 "Accept": "application/x-git-receive-pack-result"},
    )
    print(f"HTTP {resp.status_code}")
    ok = b"unpack ok" in resp.content
    print("推送成功" if ok and resp.status_code == 200 else "推送返回异常，原始响应前 300 字节：")
    if not (ok and resp.status_code == 200):
        print(resp.content[:300])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
