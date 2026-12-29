#!/usr/bin/env python3
"""
派单前看对方还有没有额度：python3 quota.py codex|claude|antigravity

- 订阅：输出 5 小时和每周窗口的剩余百分比；任一窗口用到 90% 就不建议派单（退出码 3）
- 按量计费、查不到：照常派单（退出码 0）

Codex 问它自带的本地服务，不消耗额度。Claude Code 没有查询命令，只能用最便宜的模型发一句短请求。
不读取任何凭据。
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

CODEX_APP_CLI = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
FULL_PERCENT = 90
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "agent-cast"
NAMES = {"codex": "Codex", "claude": "Claude Code", "antigravity": "Antigravity"}


def codex_binary() -> str | None:
    # PATH 里的 codex 可能很旧，优先用 ChatGPT 应用自带的
    return CODEX_APP_CLI if os.access(CODEX_APP_CLI, os.X_OK) else shutil.which("codex")


def agy_binary() -> str | None:
    found = shutil.which("agy")
    if found:
        return found
    local = Path.home() / ".local" / "bin" / "agy"
    return str(local) if os.access(local, os.X_OK) else None


def result(agent: str, mode: str, windows: list[dict[str, Any]] | None = None, note: str = "") -> dict[str, Any]:
    """mode: plan 订阅 | api 按量计费 | unknown 查不到"""
    windows = [w for w in windows or [] if w["resets"] is None or w["resets"] > time.time()]
    full = [w for w in windows if w["used"] >= FULL_PERCENT]
    return {"agent": agent, "mode": mode, "windows": windows, "ok": not full, "note": note, "at": time.time()}


def window(minutes: Any, used: Any, resets: Any) -> dict[str, Any] | None:
    if not isinstance(used, (int, float)):
        return None
    name = {300: "5 小时", 10080: "每周"}.get(minutes) or (f"{minutes / 60:g} 小时" if isinstance(minutes, (int, float)) else "当前窗口")
    return {"name": name, "used": round(used), "resets": resets if isinstance(resets, (int, float)) else None}


# ---------- Codex ----------


def ask_codex(binary: str, timeout: float = 15) -> dict[int, dict[str, Any]]:
    proc = subprocess.Popen(
        [binary, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8"
    )
    assert proc.stdin and proc.stdout
    lines: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        for line in proc.stdout or ():
            lines.put(line)
        lines.put(None)

    def send(message: dict[str, Any]) -> None:
        proc.stdin.write(json.dumps(message) + "\n")  # type: ignore[union-attr]
        proc.stdin.flush()  # type: ignore[union-attr]

    threading.Thread(target=pump, daemon=True).start()
    answers: dict[int, dict[str, Any]] = {}
    deadline = time.time() + timeout
    try:
        send({"id": 0, "method": "initialize", "params": {"clientInfo": {"name": "agent-cast", "version": "1"}}})
        while len(answers) < 3:
            line = lines.get(timeout=max(0.01, deadline - time.time()))
            if line is None:
                break
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if message.get("id") not in (0, 1, 2) or "method" in message:
                continue
            answers[message["id"]] = message
            if message["id"] == 0:
                send({"method": "initialized"})
                send({"id": 1, "method": "account/read", "params": {}})
                send({"id": 2, "method": "account/rateLimits/read"})
    except (queue.Empty, OSError):
        pass
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
    return answers


def read_codex(answers: dict[int, dict[str, Any]]) -> dict[str, Any]:
    account = answers.get(1, {}).get("result")
    if not isinstance(account, dict):
        return result("codex", "unknown", note="Codex 没有回应")
    kind = (account.get("account") or {}).get("type")
    if kind == "apiKey" or account.get("requiresOpenaiAuth") is False:  # 后者是接了中转或其他模型服务
        return result("codex", "api")
    if kind is None:
        return result("codex", "unknown", note="Codex 还没登录")
    limits = (answers.get(2, {}).get("result") or {}).get("rateLimits") or {}
    windows = []
    for name in ("primary", "secondary"):
        w = limits.get(name) or {}
        windows.append(window(w.get("windowDurationMins"), w.get("usedPercent"), w.get("resetsAt")))
    found = [w for w in windows if w]
    return result("codex", "plan" if found else "unknown", found, "" if found else "Codex 没有返回额度")


def check_codex() -> dict[str, Any]:
    binary = codex_binary()
    return read_codex(ask_codex(binary)) if binary else result("codex", "unknown", note="没找到 codex 命令")


# ---------- Claude Code ----------


def read_claude(status: Any, stream: str) -> dict[str, Any]:
    if isinstance(status, dict) and status.get("loggedIn") is False:
        return result("claude", "unknown", note="Claude Code 命令行还没登录")
    # 设了 API Key 时 authMethod 仍会写 claude.ai，要看 apiKeySource
    if isinstance(status, dict) and (
        status.get("apiKeySource") not in (None, "none")
        or status.get("apiProvider") not in (None, "firstParty")
        or status.get("authMethod") not in (None, "claude.ai", "oauth_token")
    ):
        return result("claude", "api")
    found = []
    note = "Claude Code 没有返回额度"
    for line in stream.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "rate_limit_event":
            windows = (event.get("rate_limit_info") or {}).get("unifiedWindows") or {}
            found = []
            for name, minutes in (("five_hour", 300), ("seven_day", 10080)):
                w = windows.get(name) or {}
                used = w.get("utilization")
                item = window(minutes, used * 100 if isinstance(used, (int, float)) else None, w.get("resetsAt"))
                if item:
                    found.append(item)
        elif event.get("type") == "result" and event.get("is_error"):
            note = str(event.get("result") or note)[:200]
    return result("claude", "plan" if found else "unknown", found, "" if found else note)


def check_claude() -> dict[str, Any]:
    binary = shutil.which("claude")
    if not binary:
        return result("claude", "unknown", note="没找到 claude 命令")
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    def run(*args: str) -> str:
        done = subprocess.run(
            [binary, *args], cwd=CACHE_DIR, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=45
        )
        return done.stdout.decode("utf-8", errors="replace")

    try:
        try:
            status = json.loads(run("auth", "status"))
        except ValueError:
            status = None
        known = read_claude(status, "")
        if known["mode"] == "api" or (isinstance(status, dict) and status.get("loggedIn") is False):
            return known
        stream = run(
            "-p", "只回复 ok", "--model", "haiku", "--tools", "", "--strict-mcp-config",
            "--no-session-persistence", "--output-format", "stream-json", "--verbose",
        )  # fmt: skip
        return read_claude(status, stream)
    except (OSError, subprocess.TimeoutExpired):
        return result("claude", "unknown", note="Claude Code 没有回应")


# ---------- Antigravity ----------


def _parse_reset_time(line: str) -> float | None:
    m = re.search(r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})", line)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M").timestamp()
    except ValueError:
        return None


def read_antigravity(text: str, returncode: int = 0) -> dict[str, Any]:
    lower = text.lower()
    if returncode != 0 and any(k in lower for k in ("authentication required", "not logged in", "sign in")):
        return result("antigravity", "unknown", note="Antigravity 命令行还没登录")
    if any(k in lower for k in ("pay-as-you-go", "pay as you go", "api key", "byok")):
        return result("antigravity", "api")
    found = []
    for line in text.splitlines():
        m = re.search(r"(\d+(?:\.\d+)?)\s*%", line)
        if not m:
            continue
        pct = float(m.group(1))
        low = line.lower()
        used = max(0.0, min(100.0, 100.0 - pct)) if any(k in low for k in ("left", "remaining", "剩")) else max(0.0, min(100.0, pct))
        minutes = (
            300
            if any(k in low for k in ("five hour", "5-hour", "5 hour", "5h", "5 小时"))
            else (10080 if any(k in low for k in ("week", "7-day", "7 day", "每周")) else None)
        )
        if minutes is None:
            continue
        item = window(minutes, used, _parse_reset_time(line))
        if item:
            if low.startswith("gemini"):
                item["name"] = f"Gemini {item['name']}"
            elif low.startswith("claude"):
                item["name"] = f"Claude/GPT {item['name']}"
            found.append(item)
    return result("antigravity", "plan" if found else "unknown", found, "" if found else "Antigravity 没有返回额度")


def check_antigravity() -> dict[str, Any]:
    binary = agy_binary()
    if not binary:
        return result("antigravity", "unknown", note="没找到 agy 命令")
    try:
        done = subprocess.run(
            [binary, "-p", "/usage"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30
        )
        return read_antigravity(done.stdout.decode("utf-8", errors="replace"), done.returncode)
    except (OSError, subprocess.TimeoutExpired):
        return result("antigravity", "unknown", note="Antigravity 没有回应")


CHECKS = {"codex": check_codex, "claude": check_claude, "antigravity": check_antigravity}


# ---------- 上次结果，供监控台显示 ----------


def load_last() -> dict[str, Any]:
    try:
        data = json.loads((CACHE_DIR / "quota.json").read_text(encoding="utf-8"))
        return {k: v for k, v in data.items() if k in CHECKS and isinstance(v, dict)}
    except (OSError, ValueError, AttributeError):
        return {}


def check(agent: str) -> dict[str, Any]:
    found = CHECKS[agent]()
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        part = CACHE_DIR / f"quota.{os.getpid()}.{threading.get_ident()}.tmp"
        part.write_text(json.dumps({**load_last(), agent: found}, ensure_ascii=False), encoding="utf-8")
        part.replace(CACHE_DIR / "quota.json")
    except OSError:
        pass  # 在沙箱里可能写不了缓存，不影响结论
    return found


def describe(found: dict[str, Any]) -> str:
    name = NAMES[found["agent"]]
    if found["mode"] == "api":
        return f"{name}：按量计费，不看额度，可以派单"
    if found["mode"] == "unknown":
        return f"{name}：查不到额度（{found['note']}），照常派单"
    left = "，".join(f"{w['name']}剩 {max(0, 100 - w['used'])}%" for w in found["windows"])
    if found["ok"]:
        return f"{name}：可以派单，{left}"
    resets = [w["resets"] for w in found["windows"] if w["used"] >= FULL_PERCENT and w["resets"]]
    when = f"，{datetime.fromtimestamp(max(resets)):%m-%d %H:%M} 恢复" if resets else ""
    return f"{name}：额度不足，先别派，{left}{when}"


def main(args: list[str]) -> int:
    if len(args) != 1 or args[0] not in CHECKS:
        print("用法：python3 quota.py codex|claude|antigravity", file=sys.stderr)
        return 2
    found = check(args[0])
    print(describe(found))
    return 0 if found["ok"] else 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
