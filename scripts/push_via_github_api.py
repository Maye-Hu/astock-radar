"""本机 schannel 坏了（git push / curl 都报 SEC_E_NO_CREDENTIALS），
改用 GitHub REST API 提交：blobs -> tree(基于 base_tree 增量) -> commit -> 更新 ref。

不依赖本地有没有远端 commit 对象：直接比较 **索引里的 blob sha** 与远端 tree 的 sha
（git ls-files -s 给的就是标准对象哈希，换行转换已经由 git 处理好了）。

用法：python scripts/push_via_github_api.py [仓库目录]
"""

from __future__ import annotations

import base64
import subprocess
import sys
from pathlib import Path

import requests

OWNER = "Maye-Hu"
REPO = "astock-radar"
API = f"https://api.github.com/repos/{OWNER}/{REPO}"


def git(repo: Path, *args: str) -> bytes:
    out = subprocess.run(["git", *args], cwd=repo, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE)
    if out.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} 失败：{out.stderr.decode('utf8', 'replace')[:300]}")
    return out.stdout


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


def local_index(repo: Path) -> dict[str, tuple[str, str]]:
    """{path: (mode, blob_sha)}，来自索引，换行已经按 autocrlf 规范化过。"""
    raw = git(repo, "ls-files", "-s").decode("utf8", "replace")
    out: dict[str, tuple[str, str]] = {}
    for line in raw.splitlines():
        meta, path = line.split("\t", 1)
        mode, sha, _stage = meta.split()
        out[path] = (mode, sha)
    return out


def main() -> int:
    repo = Path(sys.argv[1] if len(sys.argv) > 1 else "dist/cloud-app-deploy").resolve()
    user, token = credential()
    s = requests.Session()
    s.auth = (user, token)
    s.headers.update({"Accept": "application/vnd.github+json",
                      "X-GitHub-Api-Version": "2022-11-28"})

    ref = s.get(f"{API}/git/ref/heads/main", timeout=30)
    if ref.status_code != 200:
        raise SystemExit(f"取远端 ref 失败 {ref.status_code}: {ref.text[:200]}")
    cur = ref.json()["object"]["sha"]
    commit = s.get(f"{API}/git/commits/{cur}", timeout=30).json()
    base_tree = commit["tree"]["sha"]
    print(f"远端 main = {cur}")

    tree = s.get(f"{API}/git/trees/{base_tree}", params={"recursive": "1"}, timeout=60).json()
    remote = {e["path"]: e["sha"] for e in tree.get("tree", []) if e["type"] == "blob"}
    local = local_index(repo)

    changed = [p for p, (_m, sha) in local.items() if remote.get(p) != sha]
    removed = [p for p in remote if p not in local]
    print(f"本地 {len(local)} 个文件，需更新 {len(changed)} 个，删除 {len(removed)} 个")
    if not changed and not removed:
        print("远端已是最新内容，无需推送")
        return 0

    entries: list[dict] = []
    for path in changed:
        mode, sha = local[path]
        data = git(repo, "cat-file", "blob", sha)
        up = s.post(f"{API}/git/blobs", json={
            "content": base64.b64encode(data).decode(), "encoding": "base64",
        }, timeout=180)
        if up.status_code not in (200, 201):
            raise SystemExit(f"上传 blob 失败 {path} {up.status_code}: {up.text[:200]}")
        entries.append({"path": path, "mode": mode, "type": "blob", "sha": up.json()["sha"]})
        print(f"  M {path}  ({len(data) / 1024:.0f} KB)")
    for path in removed:
        entries.append({"path": path, "mode": "100644", "type": "blob", "sha": None})
        print(f"  D {path}")

    new_tree = s.post(f"{API}/git/trees",
                      json={"base_tree": base_tree, "tree": entries}, timeout=180)
    if new_tree.status_code not in (200, 201):
        raise SystemExit(f"建 tree 失败 {new_tree.status_code}: {new_tree.text[:300]}")

    msg = git(repo, "log", "-1", "--pretty=%s").decode("utf8", "replace").strip()
    c = s.post(f"{API}/git/commits", json={
        "message": msg, "tree": new_tree.json()["sha"], "parents": [cur],
    }, timeout=60)
    if c.status_code not in (200, 201):
        raise SystemExit(f"建 commit 失败 {c.status_code}: {c.text[:300]}")

    upd = s.patch(f"{API}/git/refs/heads/main",
                  json={"sha": c.json()["sha"], "force": False}, timeout=60)
    if upd.status_code != 200:
        raise SystemExit(f"更新 ref 失败 {upd.status_code}: {upd.text[:300]}")
    print(f"推送成功：{c.json()['sha']}  ({msg})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
