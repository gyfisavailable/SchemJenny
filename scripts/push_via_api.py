"""通过 GitHub REST API 推送本地仓库（绕开被封锁的 github.com:443）

为什么需要这个：某些受限网络只放行 api.github.com，封掉了 github.com 的
CONNECT 隧道，导致 git push 完全不可用。此时可以用 Git Data API 做等价操作：

    blob（每个文件） → tree → commit → 更新 ref

用法（推荐用环境变量，避免 token 进 shell 历史）：
    GITHUB_TOKEN=xxx python push_via_api.py [--dry-run]
    python push_via_api.py <token> [--dry-run]

token 需要 `Contents: Read and write` 权限（fine-grained）或 `repo` 权限（classic）。
用完请及时在 GitHub 设置里撤销。
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

OWNER = "gyfisavailable"
REPO = "SchemJenny"
API = "https://api.github.com"
BRANCH = "main"


def api(method: str, path: str, token: str, body: dict | None = None):
    url = f"{API}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"message": raw[:200]}
    except Exception as exc:  # 网络层错误
        return 0, {"message": str(exc)}


def tracked_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files"], capture_output=True, text=True, check=True
    ).stdout
    return [ln for ln in out.split("\n") if ln.strip()]


def head_info() -> tuple[str, str]:
    msg = subprocess.run(
        ["git", "log", "-1", "--pretty=%B"], capture_output=True, text=True, check=True
    ).stdout.strip()
    # 作者与时间沿用本地提交，保持历史真实
    meta = subprocess.run(
        ["git", "log", "-1", "--pretty=%an%n%ae%n%aI%n%cn%n%ce%n%cI"],
        capture_output=True, text=True, check=True,
    ).stdout.strip().split("\n")
    return msg, meta


def main() -> int:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not token and args:
        token = args[0].strip()
    if not token:
        print(__doc__)
        return 2
    dry = "--dry-run" in sys.argv

    # 连通性与权限自检
    status, me = api("GET", "/user", token)
    if status != 200:
        print(f"令牌无效或不可用：{status} {me}")
        return 1
    print(f"已认证：{me.get('login')}")

    files = tracked_files()
    print(f"待推送文件：{len(files)} 个")
    if dry:
        for f in files[:5]:
            print("  ", f)
        print("  …")
        return 0

    # 1) 逐个文件建 blob
    blobs: list[dict] = []
    for idx, path in enumerate(files, 1):
        with open(path, "rb") as fh:
            content = fh.read()
        status, data = api(
            "POST",
            f"/repos/{OWNER}/{REPO}/git/blobs",
            token,
            {"content": base64.b64encode(content).decode(), "encoding": "base64"},
        )
        if status != 201:
            print(f"  [失败] {path}: {status} {data}")
            return 1
        blobs.append({"path": path.replace("\\", "/"), "mode": "100644",
                      "type": "blob", "sha": data["sha"]})
        if idx % 10 == 0 or idx == len(files):
            print(f"  blob {idx}/{len(files)}")

    # 2) 建 tree
    status, tree = api(
        "POST", f"/repos/{OWNER}/{REPO}/git/trees", token, {"tree": blobs}
    )
    if status != 201:
        print(f"建 tree 失败：{status} {tree}")
        return 1
    print(f"tree: {tree['sha'][:12]}")

    # 3) 建 commit（沿用本地提交信息与时间）
    msg, meta = head_info()
    author = {"name": meta[0], "email": meta[1], "date": meta[2]}
    committer = {"name": meta[3], "email": meta[4], "date": meta[5]}
    status, commit = api(
        "POST",
        f"/repos/{OWNER}/{REPO}/git/commits",
        token,
        {"message": msg, "tree": tree["sha"], "author": author, "committer": committer},
    )
    if status != 201:
        print(f"建 commit 失败：{status} {commit}")
        return 1
    print(f"commit: {commit['sha'][:12]}")

    # 4) 更新或创建 ref
    status, ref = api(
        "PATCH", f"/repos/{OWNER}/{REPO}/git/refs/heads/{BRANCH}", token,
        {"sha": commit["sha"], "force": False},
    )
    if status not in (200, 201):
        status, ref = api(
            "POST", f"/repos/{OWNER}/{REPO}/git/refs", token,
            {"ref": f"refs/heads/{BRANCH}", "sha": commit["sha"]},
        )
    if status not in (200, 201):
        print(f"更新分支失败：{status} {ref}")
        return 1

    print(f"\n推送完成：https://github.com/{OWNER}/{REPO}")
    print(f"  文件 {len(files)} 个 / commit {commit['sha'][:12]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
