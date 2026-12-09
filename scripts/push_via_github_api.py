"""本机 schannel 坏了（git/curl 都报 SEC_E_NO_CREDENTIALS），改用 GitHub REST API
提交文件：blobs -> tree(base_tree 增量) -> commit -> 更新 ref。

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


def git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=repo, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE)
    if out.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} 失败：{out.stderr.decode('utf8', 'replace')}")
    return out.stdout.decode("utf8", "replace")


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
    user, token = credential()
    s = requests.Session()
    s.auth = (user, token)
    s.headers.update({"Accept": "application/vnd.github+json",
                      "X-GitHub-Api-Version": "2022-11-28"})

    remote = s.get(f"{API}/git/ref/heads/main", timeout=30)
    if remote.status_code != 200:
        raise SystemExit(f"取远端 ref 失败 {remote.status_code}: {remote.text[:200]}")
    cur = remote.json()["object"]["sha"]
    base_tree = s.get(f"{API}/git/commits/{cur}", timeout=30).json()["tree"]["sha"]
    head = git(repo, "rev-parse", "HEAD").strip()
    print(f"远端 main = {cur}\n本地 HEAD = {head}")
    if cur == head:
        print("两边一致，无需推送")
        return 0

    diff = git(repo, "diff", "--name-status", cur, head).strip().splitlines()
    if not diff:
        raise SystemExit("没有文件差异（可能只用空提交）")

    tree_entries: list[dict] = []
    for line in diff:
        parts = line.split("\t")
        status, path = parts[0], parts[-1]
        if status.startswith("D"):
            tree_entries.append({"path": path, "mode": "100644", "type": "blob", "sha": None})
            print(f"  删除 {path}")
            continue
        data = (repo / path).read_bytes()
        blob = s.post(f"{API}/git/blobs", json={
            "content": base64.b64encode(data).decode(),
            "encoding": "base64",
        }, timeout=120)
        if blob.status_code not in (200, 201):
            raise SystemExit(f"上传 blob 失败 {path} {blob.status_code}: {blob.text[:200]}")
        mode = "100755" if (repo / path).stat().st_mode & 0o111 else "100644"
        tree_entries.append({"path": path, "mode": mode, "type": "blob",
                             "sha": blob.json()["sha"]})
        print(f"  {status} {path}  ({len(data) / 1024:.0f} KB)")

    tree = s.post(f"{API}/git/trees", json={"base_tree": base_tree, "tree": tree_entries},
                  timeout=120)
    if tree.status_code not in (200, 201):
        raise SystemExit(f"建 tree 失败 {tree.status_code}: {tree.text[:300]}")

    msg = git(repo, "log", "-1", "--pretty=%s").strip()
    commit = s.post(f"{API}/git/commits", json={
        "message": msg, "tree": tree.json()["sha"], "parents": [cur],
    }, timeout=60)
    if commit.status_code not in (200, 201):
        raise SystemExit(f"建 commit 失败 {commit.status_code}: {commit.text[:300]}")
    sha = commit.json()["sha"]

    upd = s.patch(f"{API}/git/refs/heads/main", json={"sha": sha, "force": False}, timeout=60)
    if upd.status_code != 200:
        raise SystemExit(f"更新 ref 失败 {upd.status_code}: {upd.text[:300]}")
    print(f"推送成功：{sha}  ({msg})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
