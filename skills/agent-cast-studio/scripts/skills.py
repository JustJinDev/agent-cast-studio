"""
Skills 的安装位置、版本和切换。

版本就是上游仓库里改动过这个 Skill 的每次提交；装在本机的按文件内容比对，不需要额外的版本号。
切换前总是把现有的整个移到备份目录，从不删除，所以随时能退回去。
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict

SOURCES: dict[str, dict[str, str]] = {
    "agent-cast": {
        "label": "原版（卡兹克）",
        "url": "https://github.com/KKKKhazix/khazix-skills.git",
        "page": "https://github.com/KKKKhazix/khazix-skills/tree/main/agent-cast",
        "path": "agent-cast",
    },
    "agent-cast-studio": {
        "label": "Agent Cast Studio（本项目）",
        "url": "https://github.com/JustJinDev/agent-cast-studio.git",
        "page": "https://github.com/JustJinDev/agent-cast-studio",
        "path": "skills/agent-cast-studio",
    },
}
# 位置 -> (显示名, 应用目录, Skills 目录)
PLACES = {
    "claude": ("Claude Code", ".claude", ".claude/skills"),
    "codex": ("Codex", ".codex", ".codex/skills"),
    "agents": ("通用目录", ".agents", ".agents/skills"),
    "antigravity": ("Antigravity", ".gemini/antigravity", ".gemini/antigravity/skills"),
}
JUNK = {".git", ".DS_Store", "__pycache__"}
Files = Dict[str, str]  # 相对路径 -> 内容的 Git 哈希


class SkillError(Exception):
    """可以直接给用户看的错误。"""


def git(repo: Path | None, *args: str, timeout: float = 20) -> bytes:
    where = ["-C", str(repo)] if repo else []
    # 都是公开仓库：不用任何已保存的登录信息，也不弹窗要密码
    command = ["git", "-c", "credential.helper=", "-c", "core.quotePath=false", *where, *args]
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
    try:
        done = subprocess.run(command, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL, env=env)
    except subprocess.TimeoutExpired:
        raise SkillError("连接上游超时") from None
    except OSError:
        raise SkillError("没找到 git 命令") from None
    if done.returncode:
        lines = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise SkillError(lines[-1][:200] if lines else "git 出错")
    return done.stdout


def local_files(folder: Path) -> Files:
    """按 Git 的算法算每个文件的哈希，好和上游直接比。"""
    found = {}
    for base, dirs, names in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in JUNK]
        for name in names:
            path = Path(base) / name
            if name in JUNK or not path.is_file():
                continue
            data = path.read_bytes()
            found[path.relative_to(folder).as_posix()] = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
    return found


def describe(skill_file: Path) -> str:
    try:
        head = skill_file.read_text(encoding="utf-8", errors="replace")[:4000]
    except OSError:
        return ""
    m = re.search(r"^description:[^\S\n]*[\"']?(.+?)[\"']?\s*$", head, re.M)
    return m.group(1)[:200] if m else ""


class Shelf:
    def __init__(self, home: Path, sources: dict[str, dict[str, str]] | None = None, checkout: Path | None = None) -> None:
        self.home = home
        self.sources = SOURCES if sources is None else sources
        self.store = home / ".local" / "share" / "agent-cast" / "skills"
        # 从仓库里直接运行时，Studio 以本地仓库为准，没推送的提交也能选
        # （整个应用目录本身被 Git 管着时不算，那是安装位置，不是上游）
        installs = {os.path.realpath(home / folder) for _, _, folder in PLACES.values()}
        usable = checkout and (checkout / ".git").exists() and os.path.realpath(checkout / "skills") not in installs
        self.checkout = checkout if usable else None
        self.lock = threading.Lock()
        self.trees: dict[tuple[str, str], Files] = {}

    # ---------- 上游 ----------

    def repo(self, skill: str) -> tuple[Path, bool]:
        if self.checkout and (self.checkout / self.sources[skill]["path"] / "SKILL.md").is_file():
            return self.checkout, True
        return self.store / "upstream" / f"{skill}.git", False

    def check(self) -> dict[str, str]:
        """联网更新上游记录，返回各自的错误。"""
        errors = {}
        with self.lock:
            for skill, source in self.sources.items():
                repo, local = self.repo(skill)
                if local:
                    continue
                try:
                    if repo.is_dir():
                        git(repo, "fetch", "-q", "--prune", "origin", "+refs/heads/*:refs/heads/*", timeout=60)
                    else:
                        repo.parent.mkdir(parents=True, exist_ok=True)
                        with tempfile.TemporaryDirectory(dir=repo.parent) as tmp:
                            git(None, "clone", "-q", "--bare", source["url"], f"{tmp}/repo", timeout=60)
                            os.rename(f"{tmp}/repo", repo)
                    (repo / "agent-cast-checked").touch()
                except SkillError as error:
                    errors[skill] = str(error)
        return errors

    def versions(self, skill: str) -> list[dict[str, Any]]:
        """改动过这个 Skill 的提交，新的在前。"""
        repo, _ = self.repo(skill)
        if not repo.is_dir():
            return []
        log = git(repo, "log", "-50", "--format=%H%x1f%ct%x1f%s", "HEAD", "--", self.sources[skill]["path"]).decode("utf-8", "replace")
        found = []
        for line in log.splitlines():
            commit, at, note = line.split("\x1f", 2)
            if "SKILL.md" in self.tree(skill, commit):  # 跳过删掉它的那次提交
                found.append({"id": commit[:10], "commit": commit, "time": int(at), "note": note})
        return found

    def tree(self, skill: str, commit: str) -> Files:
        if (skill, commit) not in self.trees:
            files = {}
            listing = git(self.repo(skill)[0], "ls-tree", "-r", "-z", f"{commit}:{self.sources[skill]['path']}")
            for entry in listing.decode("utf-8", "replace").split("\0"):
                if entry:
                    meta, name = entry.split("\t", 1)
                    files[name] = meta.split()[2]
            self.trees[skill, commit] = files
        return self.trees[skill, commit]

    # ---------- 本机 ----------

    def folders(self) -> dict[str, Path]:
        """本机有哪些 Skills 目录；几个位置链接到同一处时只算一次。"""
        found: dict[str, Path] = {}
        seen = set()
        for place, (_, app, folder) in PLACES.items():
            real = os.path.realpath(self.home / folder)
            if (self.home / app).is_dir() and real not in seen:
                seen.add(real)
                found[place] = self.home / folder
        return found

    def identify(self, skill: str, folder: Path, versions: list[dict[str, Any]]) -> dict[str, Any]:
        """装的是哪个版本；对不上时给出最接近的版本和差了几个文件。"""
        if not (folder / "SKILL.md").is_file():
            return {"status": "broken"}
        if not versions:
            return {"status": "unchecked"}
        mine = local_files(folder)
        best: tuple[int, int] | None = None
        for i, version in enumerate(versions):
            theirs = self.tree(skill, version["commit"])
            changed = sum(mine.get(name) != theirs.get(name) for name in {*mine, *theirs})
            if best is None or changed < best[0]:
                best = (changed, i)
        assert best is not None
        changed, behind = best
        status = "modified" if changed else "behind" if behind else "latest"
        return {"status": status, "version": versions[behind]["id"], "behind": behind, "changed": changed}

    def backups(self, skill: str, place: str) -> list[dict[str, Any]]:
        found = []
        for path in (self.store / "backups" / skill).glob(f"{place}-*"):
            m = re.fullmatch(rf"{place}-(\d{{8}}-\d{{6}})(-\d+)?", path.name)
            if m:
                link = os.readlink(path) if path.is_symlink() else ""
                found.append({"id": f"backup:{path.name}", "time": datetime.strptime(m.group(1), "%Y%m%d-%H%M%S").timestamp(), "link": link})
        return sorted(found, key=lambda b: (b["time"], b["id"]), reverse=True)

    def report(self) -> dict[str, Any]:
        folders = self.folders()
        tracked = []
        for skill, source in self.sources.items():
            repo, local = self.repo(skill)
            error = ""
            try:
                versions = self.versions(skill)
            except SkillError as problem:
                versions, error = [], str(problem)
            places = []
            for place, base in folders.items():
                target = base / skill
                row = {"place": place, "label": PLACES[place][0], "path": str(target), "link": "", "status": "none", "backups": self.backups(skill, place)}
                if os.path.lexists(target):
                    row["link"] = os.path.realpath(target) if target.is_symlink() else ""
                    row.update(self.identify(skill, target, versions))
                places.append(row)
            mark = repo / "agent-cast-checked"
            tracked.append({
                "name": skill, "label": source["label"], "page": source["page"], "local": str(repo) if local else "",
                "checked": mark.stat().st_mtime if mark.exists() else None, "error": error,
                "versions": [{k: v[k] for k in ("id", "time", "note")} for v in versions], "places": places,
            })
        others: dict[str, dict[str, Any]] = {}
        for place, base in folders.items():
            for path in sorted(base.glob("*/SKILL.md")):
                name = path.parent.name
                if name not in self.sources and not name.startswith("."):
                    row = others.setdefault(name, {"name": name, "about": describe(path), "places": []})
                    row["places"].append(PLACES[place][0])
        return {"tracked": tracked, "others": sorted(others.values(), key=lambda o: o["name"])}

    # ---------- 切换 ----------

    def _stash(self, skill: str, place: str, target: Path) -> Path | None:
        """把现有的移到备份目录；软链只移链接本身，不碰它指向的内容。"""
        if not os.path.lexists(target):
            return None
        folder = self.store / "backups" / skill
        folder.mkdir(parents=True, exist_ok=True)
        base = folder / f"{place}-{time.strftime('%Y%m%d-%H%M%S')}"
        backup, n = base, 1
        while os.path.lexists(backup):
            n += 1
            backup = Path(f"{base}-{n}")
        os.rename(target, backup)
        return backup

    def _target(self, skill: str, place: str) -> Path:
        folders = self.folders()
        if skill not in self.sources or place not in folders:
            raise SkillError("没有这个 Skill 或位置")
        return folders[place] / skill

    def _write(self, skill: str, commit: str, folder: Path) -> None:
        repo, path = self.repo(skill)[0], self.sources[skill]["path"]
        listing = git(repo, "ls-tree", "-r", "-z", f"{commit}:{path}").decode("utf-8")
        folder.mkdir()
        for entry in filter(None, listing.split("\0")):
            meta, name = entry.split("\t", 1)
            mode, kind, sha = meta.split()
            if kind != "blob" or mode == "120000" or ".." in Path(name).parts or Path(name).is_absolute():
                raise SkillError(f"这个版本里有不能安装的内容：{name}")
            file = folder / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(git(repo, "cat-file", "blob", sha))
            file.chmod(0o755 if mode == "100755" else 0o644)
        if local_files(folder) != self.tree(skill, commit):
            raise SkillError("写出的文件和上游对不上，没有切换")

    def use(self, skill: str, place: str, version: str) -> None:
        """换成某个上游版本或备份。先准备好新的，再移走旧的；中途失败会放回去。"""
        with self.lock:
            target = self._target(skill, place)
            self.store.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=self.store) as tmp:
                ready = Path(tmp) / skill
                if any(b["id"] == version for b in self.backups(skill, place)):
                    saved = self.store / "backups" / skill / version.split(":", 1)[1]
                    if saved.is_symlink():
                        os.symlink(os.readlink(saved), ready)
                    else:
                        shutil.copytree(saved, ready, symlinks=True)
                else:
                    commit = next((v["commit"] for v in self.versions(skill) if v["id"] == version), None)
                    if commit is None:
                        raise SkillError("没有这个版本")
                    self._write(skill, commit, ready)
                target.parent.mkdir(parents=True, exist_ok=True)
                backup = self._stash(skill, place, target)
                try:
                    os.rename(ready, target)
                except OSError:
                    if backup:
                        os.rename(backup, target)
                    raise

    def remove(self, skill: str, place: str) -> None:
        with self.lock:
            if self._stash(skill, place, self._target(skill, place)) is None:
                raise SkillError("这里本来就没装")
