"""
找出没归档的旧会话和遗留的 Git 工作树，并给出清理命令。只查看，不动任何东西。
"""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

DESKTOP = "Library/Application Support/Claude/claude-code-sessions"


# ---------- 会话 ----------


def desktop_sessions(home: Path) -> dict[str, tuple[str, bool]]:
    """Claude 桌面应用的会话：命令行会话 ID -> (应用里的 ID, 是否已归档)。"""
    found: dict[str, tuple[str, bool]] = {}
    for path in glob.glob(str(home / DESKTOP / "**" / "local_*.json"), recursive=True):
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            sid = data.get("cliSessionId")
        except (OSError, ValueError, AttributeError):
            continue
        if sid:
            found[str(sid)] = (str(data.get("sessionId") or Path(path).stem), bool(data.get("isArchived")))
    return found


def antigravity_archived(home: Path) -> set[str]:
    """Antigravity 标注里已归档的会话 ID。"""
    found: set[str] = set()
    for folder in (".gemini/antigravity", ".gemini/antigravity-cli"):
        for path in glob.glob(str(home / folder / "annotations" / "*.pbtxt")):
            try:
                text = Path(path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if re.search(r"\barchived\s*:\s*true\b", text):
                found.add(Path(path).stem)
    return found


def old_sessions(summaries: list[dict[str, Any]], home: Path, days: int, codex: str) -> list[dict[str, Any]]:
    """归档过的 Codex 会话会被移出 sessions 目录，所以能扫到的都是没归档的。"""
    desktop = desktop_sessions(home)
    archived_agy = antigravity_archived(home)
    limit = time.time() - days * 86400
    rows = []
    for s in summaries:
        if s["kind"] == "sub" or s["updated"] > limit or s["state"] == "running":
            continue
        if s["agent"] == "antigravity" and s["id"] in archived_agy:
            continue
        row = {k: s[k] for k in ("key", "agent", "title", "cwd", "updated")}
        row.update(way="none", command="")
        if s["agent"] == "codex":
            row.update(way="codex", command=f"{shlex.quote(codex)} archive {shlex.quote(s['id'])}")
        elif s["id"] in desktop:
            app_id, archived = desktop[s["id"]]
            if archived:
                continue
            row.update(way="desktop", app=app_id)
        rows.append(row)
    return rows


# ---------- 工作树 ----------


def git(folder: str, *args: str) -> str | None:
    """只读查询；失败返回 None。关掉可选的写锁和仓库自带的监视程序。"""
    command = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", folder, *args]
    try:
        done = subprocess.run(command, capture_output=True, timeout=15, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.decode("utf-8", "replace") if done.returncode == 0 else None


def parse_worktrees(text: str) -> list[dict[str, str]]:
    """解析 git worktree list --porcelain -z，第一项是主目录。"""
    found = []
    for block in text.split("\0\0"):
        fields = dict((line.split(" ", 1) + [""])[:2] for line in block.split("\0") if line)
        if fields.get("worktree"):
            found.append(fields)
    return found


def inspect(main: str, tree: dict[str, str], used: float) -> dict[str, Any]:
    path = tree["worktree"]
    branch = tree.get("branch", "").replace("refs/heads/", "", 1)
    row: dict[str, Any] = {"path": path, "main": main, "branch": branch, "used": used, "changes": 0, "unmerged": 0, "ignored": [], "command": "", "check": ""}
    at_main, at_path = f"git -C {shlex.quote(main)}", f"git -C {shlex.quote(path)}"
    if "locked" in tree:
        return {**row, "state": "locked", "note": tree["locked"]}
    if not os.path.isdir(path):
        return {**row, "state": "gone", "command": f"{at_main} worktree prune -v"}
    status = git(path, "status", "--porcelain", "-z", "--ignored")
    if status is None:
        return {**row, "state": "unknown", "check": f"{at_path} status"}
    lines = []
    parts = iter(status.split("\0"))
    for part in parts:
        if part:
            lines.append(part)
            if part[0] in "RC":  # 改名和复制后面还跟着旧文件名
                next(parts, None)
    row["ignored"] = [line[3:] for line in lines if line.startswith("!! ")]
    row["changes"] = len(lines) - len(row["ignored"])
    row["used"] = max(used, float((git(path, "log", "-1", "--format=%ct") or "0").strip() or 0))
    # 主目录当前分支和远端都没有的提交
    base = (git(main, "rev-parse", "HEAD") or "").strip()
    ahead = git(path, "rev-list", "--count", "HEAD", "--not", *([base] if base else []), "--remotes")
    if ahead is None:
        return {**row, "state": "unknown", "check": f"{at_path} status"}
    row["unmerged"] = int(ahead)
    if row["changes"]:
        return {**row, "state": "dirty", "check": f"{at_path} status"}
    if not branch and row["unmerged"]:  # 没有分支指着这些提交，删了工作树就找不回来
        return {**row, "state": "detached", "check": f"{at_path} log --oneline -{min(row['unmerged'], 20)}"}
    return {**row, "state": "clean", "command": f"{at_main} worktree remove {shlex.quote(path)}"}


def worktrees(summaries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """从各会话用过的目录出发，找到它们的仓库和全部附加工作树。"""
    used: dict[str, float] = {}
    for s in summaries:
        if s["cwd"]:
            folder = os.path.realpath(s["cwd"])
            used[folder] = max(used.get(folder, 0), s["updated"])
    folders = [f for f in used if os.path.isdir(f)]
    with ThreadPoolExecutor(8) as pool:
        repos = {}
        for text in pool.map(lambda f: git(f, "worktree", "list", "--porcelain", "-z"), folders):
            trees = parse_worktrees(text or "")
            if len(trees) > 1:
                repos[trees[0]["worktree"]] = trees[1:]
        jobs = []
        for main, trees in repos.items():
            for tree in trees:
                real = os.path.realpath(tree["worktree"])
                last = max((t for f, t in used.items() if f == real or f.startswith(real + os.sep)), default=0.0)
                jobs.append((main, tree, last))
        rows = list(pool.map(lambda job: inspect(*job), jobs))
    return sorted(rows, key=lambda r: r["used"])


def report(summaries: list[dict[str, Any]], home: Path, days: int, codex: str) -> dict[str, Any]:
    return {"days": days, "sessions": old_sessions(summaries, home, days, codex), "worktrees": worktrees(summaries)}
