#!/usr/bin/env python3
"""
Agent Cast Studio 监控台：只读各家 Agent 的原生会话日志，还原“谁派了谁”。零第三方依赖。

父子关系只认三种依据：
  1. 派单第一行的来源：来自: <claude|codex|antigravity>/<会话 ID>
  2. 原生记录：Codex 的 parent_thread_id、Claude Code 的 subagents 目录
  3. 仅对没有来源行的 Antigravity 旧派单，按时间和目录推测，并标记 inferred
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections import OrderedDict, deque
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cleanup  # noqa: E402
import quota  # noqa: E402
import skills  # noqa: E402

ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"

STALE_SECONDS = 600  # 未结束的一轮超过这么久没有写入，就不再算“进行中”
STEP_LIMIT = 100  # 每轮保留的过程条数
TURN_LIMIT = 20  # 详情默认返回的轮数
QUOTA_SECONDS = 300  # 有人看时，每隔这么久自动更新一次 Codex 额度

SOURCE_RE = re.compile(r"^\s*来自\s*[:：]\s*(claude|codex|antigravity)/([^\s/]+)[^\S\n]*\n?", re.I)
VERDICT_RE = re.compile(
    r"^[\s>*•-]*验收[*\s]*[:：][*\s]*`?(claude|codex|antigravity)/([\w-]+)`?[\s*]*(通过|返工|放弃)[*]*[\s，,。:：;；]*(.*)$", re.I | re.M
)
SKILL_FILE_RE = re.compile(r"([\w.-]+)/SKILL\.md")
WRAPPED_RE = re.compile(r"^<([a-zA-Z_][\w-]*)[ >].*</\1>\s*$", re.S)
REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)


# ---------- 文本工具 ----------


def parse_iso(ts: Any) -> float | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        # Python 3.9 的 fromisoformat 只接受 3 或 6 位小数
        ts = re.sub(r"\.(\d+)", lambda m: "." + m.group(1)[:6].ljust(6, "0"), ts.replace("Z", "+00:00"))
        return datetime.fromisoformat(ts).timestamp()
    except ValueError:
        return None


def decode_pbtxt_string(raw: str) -> str:
    """解码 protobuf 文本里的八进制字节转义（如 \\345\\262\\227）。"""
    escapes = {"n": 10, "r": 13, "t": 9, '"': 34, "\\": 92}
    out = bytearray()
    i = 0
    while i < len(raw):
        if raw[i] == "\\" and i + 1 < len(raw):
            octal = re.match(r"[0-7]{1,3}", raw[i + 1 : i + 4])
            if octal:
                out.append(int(octal.group(0), 8) & 0xFF)
                i += 1 + len(octal.group(0))
                continue
            if raw[i + 1] in escapes:
                out.append(escapes[raw[i + 1]])
                i += 2
                continue
        out.extend(raw[i].encode("utf-8"))
        i += 1
    return out.decode("utf-8", errors="replace")


def split_source(text: str) -> tuple[str | None, str]:
    """拆出派单来源行，返回（主控会话 key, 其余正文）。"""
    m = SOURCE_RE.match(text)
    if not m:
        return None, text
    return f"{m.group(1).lower()}:{m.group(2)}", text[m.end() :].strip()


def make_title(text: str) -> str:
    """取第一行有内容的文字做标题，跳过来源行和旧版派单的 frontmatter。"""
    _, body = split_source(text)
    body = re.sub(r"\A\s*---\n.*?\n---\s*(\n|\Z)", "", body, count=1, flags=re.S)
    if body.startswith("[运行约束]") and "\n任务：\n" in body:  # 原版 agent-cast 的派单格式
        body = body.split("\n任务：\n", 1)[1]
    for line in body.splitlines():
        line = re.sub(r"^[#>*\s]+", "", line).strip()
        line = re.sub(r"^(标题|派单任务|修订指令|任务目标|任务|Task)\s*[：:]\s*", "", line)
        if line:
            return line[:100]
    return ""


def clean_user_text(text: str) -> str:
    """去掉各家应用自动注入的上下文，只留人或主控写的话。"""
    text = REMINDER_RE.sub("", text).strip()
    if text.startswith("# AGENTS.md instructions"):
        return ""
    if "## My request for Codex:" in text:
        text = text.split("## My request for Codex:", 1)[1].strip()
    command = re.search(r"<command-name>(.*?)</command-name>", text, re.S)
    if command:
        args = re.search(r"<command-args>(.*?)</command-args>", text, re.S)
        return f"{command.group(1).strip()} {args.group(1).strip() if args else ''}".strip()
    if WRAPPED_RE.match(text):
        return ""
    return text


def short(text: Any, limit: int) -> str:
    text = str(text or "").strip()
    return text if len(text) <= limit else text[:limit] + "…"


def text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c["text"] for c in content if isinstance(c, dict) and isinstance(c.get("text"), str))
    return ""


# ---------- 会话 ----------


class Session:
    """一个原生会话。按行喂入日志，可以增量更新。"""

    agent = ""

    def __init__(self, sid: str, keep_steps: bool = False) -> None:
        self.id = sid
        self.key = f"{self.agent}:{sid}"
        self.keep_steps = keep_steps
        self.kind = "app"  # app | cli | sub
        self.name = ""  # 原生应用里的会话名
        self.cwd = ""
        self.model = ""
        self.parent: str | None = None
        self.inferred = False
        self.created: float | None = None
        self.updated: float | None = None
        self.turns: list[dict[str, Any]] = []
        # 每次模型请求的用量：编号 -> (时间, 模型, 输入, 其中缓存, 输出)。编号用来去掉分叉时抄来的重复记录
        self.spent: dict[str, tuple[float, str, int, int, int]] = {}
        self.skills: dict[tuple[str, float], None] = {}  # (Skill 名, 那一轮的开始时间)，一轮只算一次
        self.activity = ""
        self.verdicts: dict[str, dict[str, Any]] = {}  # 作为主控时，对各个执行会话的最新验收
        self._calls: dict[str, tuple[dict[str, Any], dict[str, Any] | None]] = {}

    def feed(self, raw: bytes) -> None:
        if not self.wanted(raw):
            return
        try:
            event = json.loads(raw)
        except ValueError:
            return
        if isinstance(event, dict):
            self.handle(event)

    def wanted(self, raw: bytes) -> bool:
        return bool(raw.strip())

    def handle(self, event: dict[str, Any]) -> None:
        raise NotImplementedError

    def touch(self, ts: float | None) -> None:
        if ts is not None:
            self.created = ts if self.created is None else min(self.created, ts)
            self.updated = ts if self.updated is None else max(self.updated, ts)

    def spend(self, ts: float | None, total: int, cached: int, output: int, uid: str = "") -> None:
        if total or output:
            self.spent[uid or f"{self.key}#{len(self.spent)}"] = (ts or self.updated or 0.0, self.model, total, cached, output)

    @property
    def tokens(self) -> dict[str, int]:
        rows = list(self.spent.values())
        return {"input": sum(r[2] for r in rows), "cached": sum(r[3] for r in rows), "output": sum(r[4] for r in rows)}

    def use_skill(self, name: str, ts: float | None) -> None:
        self.skills[name, self.current(ts)["start"] or ts or 0.0] = None

    # 一轮 = 一条指令 + 中间过程 + 一条答复
    def begin(self, ts: float | None) -> dict[str, Any]:
        self._calls.clear()
        turn = {"start": ts, "end": None, "state": "open", "from": None, "prompt": "", "reply": "", "steps": [], "count": 0, "failed": 0}
        self.turns.append(turn)
        return turn

    def current(self, ts: float | None) -> dict[str, Any]:
        return self.turns[-1] if self.turns else self.begin(ts)

    def prompt(self, turn: dict[str, Any], text: str) -> None:
        source, body = split_source(text)
        if source and source != self.key:
            turn["from"] = source
            self.parent = self.parent or source
        turn["prompt"] = f"{turn['prompt']}\n\n{body}".strip()

    def current_verdict(self, parent: Session | None) -> dict[str, Any] | None:
        verdict = parent.verdicts.get(self.key) if parent else None
        start = self.turns[-1]["start"] if self.turns else None
        if verdict and start is not None and (verdict["t"] or 0) < start:
            return None
        return verdict

    def finish(self, turn: dict[str, Any], ts: float | None, state: str = "done", reply: str = "") -> None:
        turn["end"] = ts
        turn["state"] = state
        if reply:
            turn["reply"] = reply
            for agent, sid, verdict, why in VERDICT_RE.findall(reply):
                self.verdicts[f"{agent.lower()}:{sid}"] = {"result": verdict, "why": short(why, 300), "t": ts}
            steps = turn["steps"]
            if steps and steps[-1]["kind"] == "say" and steps[-1]["text"].rstrip("…") in reply:
                steps.pop()
                turn["count"] -= 1

    def step(self, ts: float | None, kind: str, text: str, name: str = "", call_id: str = "") -> None:
        turn = self.current(ts)
        turn["count"] += 1
        self.activity = short(text if kind == "say" else f"{name} {text}", 160)
        if not self.keep_steps:
            if call_id:
                self._calls[call_id] = (turn, None)
            return
        item = {"t": ts, "kind": kind, "name": name, "text": short(text, 2000), "out": "", "failed": False}
        turn["steps"].append(item)
        if len(turn["steps"]) > STEP_LIMIT:
            del turn["steps"][0]
        if call_id:
            self._calls[call_id] = (turn, item)

    def step_output(self, call_id: str, text: str, failed: bool) -> None:
        turn, item = self._calls.pop(call_id, (None, None))
        if turn is not None and failed:
            turn["failed"] += 1
        if item is not None:
            item["out"] = short(text, 1000)
            item["failed"] = failed

    def state(self, now: float, mtime: float) -> str:
        return self.turn_state(len(self.turns) - 1, now, mtime) if self.turns else "done"

    def turn_state(self, index: int, now: float, mtime: float) -> str:
        turn = self.turns[index]
        if turn["state"] == "open":
            alive = index == len(self.turns) - 1 and now - mtime < STALE_SECONDS
            return "running" if alive else "stale"
        if turn["state"] == "done" and re.search(r"[?？][*_`）)\s]*\Z", turn["reply"]):
            return "asking"
        return turn["state"]

    def title(self) -> str:
        if self.name:
            return self.name
        for turn in self.turns:
            title = make_title(turn["prompt"])
            if title:
                return title
        return f"未命名会话 {self.id[:8]}"

    def active_seconds(self, running: bool, now: float) -> int:
        total = 0.0
        for i, turn in enumerate(self.turns):
            if turn["start"] is None:
                continue
            end = turn["end"]
            if end is None:
                last = i == len(self.turns) - 1
                end = now if last and running else (self.updated if last else turn["start"])
            total += max(0.0, (end or turn["start"]) - turn["start"])
        return int(total)

    def resume_command(self) -> str:
        return ""

    def summary(self, now: float, mtime: float) -> dict[str, Any]:
        state = self.state(now, mtime)
        last = self.turns[-1] if self.turns else {}
        latest = last.get("reply") if state != "running" else self.activity
        return {
            "key": self.key,
            "agent": self.agent,
            "id": self.id,
            "kind": self.kind,
            "title": self.title(),
            "cwd": self.cwd,
            "model": self.model,
            "parent": self.parent,
            "inferred": self.inferred,
            "state": state,
            "last": short(re.sub(r"\s+", " ", re.sub(r"[*`]+|^\s*#+ ", "", latest or self.activity, flags=re.M)), 140),
            "created": self.created or mtime,
            "updated": self.updated or mtime,
            "active": self.active_seconds(state == "running", now),
            "turns": len(self.turns),
        }


class CodexSession(Session):
    agent = "codex"
    SKIP = re.compile(rb'"type":\s*"(item_completed|reasoning|world_state|token_usage_record|compacted)"')

    def __init__(self, sid: str, keep_steps: bool = False) -> None:
        super().__init__(sid, keep_steps)
        self._meta_seen = False
        self._agent_path = ""
        self._total: tuple[int, int, int] | None = None
        self.hidden = False  # Codex 内部的审批检查，不是派出去的任务
        self._own_from = 0  # 子会话开头可能抄了父会话历史，这个序号之前的都跳过

    def wanted(self, raw: bytes) -> bool:
        return bool(raw.strip()) and not self.SKIP.search(raw[:300])

    def handle(self, event: dict[str, Any]) -> None:
        payload = event.get("payload")
        if not isinstance(payload, dict):
            return
        ts = parse_iso(event.get("timestamp"))
        kind = event.get("type")
        if kind == "session_meta":
            if not self._meta_seen:
                self._meta_seen = True
                self._read_meta(payload)
                self.touch(parse_iso(payload.get("timestamp")) or ts)
            return
        ordinal = event.get("ordinal")
        if isinstance(ordinal, int) and ordinal < self._own_from:
            return
        self.touch(ts)
        if kind == "turn_context":
            self.model = payload.get("model") or self.model
            self.cwd = payload.get("cwd") or self.cwd
        elif kind == "event_msg":
            self._event(payload, ts)
        elif kind == "response_item":
            self._item(payload, ts)

    def _read_meta(self, meta: dict[str, Any]) -> None:
        self.cwd = meta.get("cwd") or ""
        source = meta.get("source")
        parent = meta.get("parent_thread_id")
        if parent or isinstance(source, dict):
            self.kind = "sub"
            self._own_from = int(meta.get("subagent_history_start_ordinal") or 0)
            if parent:
                self.parent = f"codex:{parent}"
            self.hidden = isinstance(source, dict) and source.get("subagent") == {"other": "guardian"}
            self._agent_path = path = str(meta.get("agent_path") or "")
            self.name = path.rsplit("/", 1)[-1].replace("_", " ") or str(meta.get("agent_nickname") or "")
        elif source in ("exec", "cli") or meta.get("originator") in ("codex_exec", "codex-tui"):
            self.kind = "cli"

    def _event(self, payload: dict[str, Any], ts: float | None) -> None:
        kind = payload.get("type")
        if kind == "task_started":
            self.begin(ts)
        elif kind == "task_complete":
            error = payload.get("error")
            if error:
                self.finish(self.current(ts), ts, "failed", self._error_text(error))
            else:
                self.finish(self.current(ts), ts, "done", payload.get("last_agent_message") or "")
        elif kind == "turn_aborted":
            self.finish(self.current(ts), ts, "stopped")
        elif kind == "token_count":
            info = payload.get("info") or {}
            now, last = self._usage(info.get("total_token_usage")), self._usage(info.get("last_token_usage"))
            if now is None or now == self._total:
                return
            # 累计值会中途清零，不能直接相减；它变了就说明多了一次请求，记这次请求自己的用量
            self.spend(ts, *(last or now))
            self._total = now

    @staticmethod
    def _usage(usage: Any) -> tuple[int, int, int] | None:
        if not isinstance(usage, dict):
            return None
        return tuple(int(usage.get(k) or 0) for k in ("input_tokens", "cached_input_tokens", "output_tokens"))  # type: ignore[return-value]

    @staticmethod
    def _error_text(error: Any) -> str:
        """错误信息常常是套了一层 JSON 的字符串，取最里面那句话。"""
        for _ in range(4):
            if isinstance(error, str) and error.lstrip().startswith("{"):
                try:
                    error = json.loads(error)
                except ValueError:
                    break
            if not isinstance(error, dict):
                break
            error = error.get("error") or error.get("message") or json.dumps(error, ensure_ascii=False)
        return str(error)

    def _item(self, payload: dict[str, Any], ts: float | None) -> None:
        kind = payload.get("type")
        if kind == "message":
            content = payload.get("content")
            if payload.get("role") == "user":
                parts = content if isinstance(content, list) else [{"text": text_of(content)}]
                cleaned = [clean_user_text(text_of([p])) for p in parts]
                text = "\n".join(t for t in cleaned if t)
                if text:
                    self.prompt(self.current(ts), text)
            elif payload.get("role") == "assistant":
                text = text_of(content).strip()
                if text:
                    self.step(ts, "say", text)
        elif kind == "agent_message":
            # Codex 内部派单的正文是加密的，只能说明有这么一条
            if self.kind == "sub" and payload.get("recipient") == self._agent_path:
                turn = self.current(ts)
                turn["from"] = turn["from"] or self.parent
                turn["prompt"] = turn["prompt"] or "（Codex 内部派单，任务正文已加密，无法显示）"
        elif kind in ("function_call", "custom_tool_call"):
            args = payload.get("arguments") or payload.get("input") or ""
            try:
                parsed = json.loads(args) if isinstance(args, str) else args
            except ValueError:
                parsed = args
            if isinstance(parsed, dict):
                command = parsed.get("cmd") or parsed.get("command")
                if isinstance(command, list):
                    command = " ".join(map(str, command))
                parsed = command or json.dumps(parsed, ensure_ascii=False)
            self.step(ts, "tool", str(parsed), str(payload.get("name") or "tool"), str(payload.get("call_id") or ""))
            for name in SKILL_FILE_RE.findall(str(parsed)):  # Codex 没有专门的记录，读了说明文件就算用过
                self.use_skill(name, ts)
        elif kind in ("function_call_output", "custom_tool_call_output"):
            output = payload.get("output")
            text = output if isinstance(output, str) else text_of(output) or json.dumps(output, ensure_ascii=False)
            body = text.split("Output:\n", 1)[-1].strip()
            # 旧版写 Process exited with code N；新版外层写 Script failed，内层是带 exit_code 的 JSON
            codes = re.findall(r"^Process exited with code (\d+)", text, re.M)
            codes += re.findall(r'"exit_code":(\d+),"original_token_count"', text)
            for line in body.splitlines():
                try:
                    inner = json.loads(line)
                except ValueError:
                    continue
                if isinstance(inner, dict) and isinstance(inner.get("output"), str) and "exit_code" in inner:
                    body = body.replace(line, inner["output"].strip())
            failed = text.startswith("Script failed") or any(code != "0" for code in codes)
            self.step_output(str(payload.get("call_id") or ""), body, failed)

    def resume_command(self) -> str:
        if self.kind == "sub":
            return ""
        command = f"{shlex.quote(quota.codex_binary() or 'codex')} resume {shlex.quote(self.id)}"
        return f"cd {shlex.quote(self.cwd)} && {command}" if os.path.isdir(self.cwd) else command


class ClaudeSession(Session):
    agent = "claude"
    WANT = re.compile(rb'"type":\s*"(user|assistant|ai-title|custom-title)"')

    def __init__(self, sid: str, keep_steps: bool = False, sidechain: bool = False) -> None:
        super().__init__(sid, keep_steps)
        self.sidechain = sidechain
        self._custom_name = False
        self._origin_seen = False
        self._reply_id = ""
        if sidechain:
            self.kind = "sub"

    def wanted(self, raw: bytes) -> bool:
        return bool(self.WANT.search(raw))

    def handle(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "custom-title":
            self.name = str(event.get("customTitle") or self.name)[:100]
            self._custom_name = True
        elif kind == "ai-title":
            if not self._custom_name:
                self.name = str(event.get("aiTitle") or self.name)[:100]
        elif kind in ("user", "assistant") and isinstance(event.get("message"), dict):
            if bool(event.get("isSidechain")) != self.sidechain:
                return
            ts = parse_iso(event.get("timestamp"))
            self.touch(ts)
            self.cwd = self.cwd or event.get("cwd") or ""
            (self._user if kind == "user" else self._assistant)(event, event["message"], ts)

    def _user(self, event: dict[str, Any], message: dict[str, Any], ts: float | None) -> None:
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    self.step_output(
                        str(block.get("tool_use_id") or ""), text_of(block.get("content")), bool(block.get("is_error"))
                    )
        if event.get("isMeta"):
            return
        raw = text_of(content).strip()
        if raw.startswith("[Request interrupted"):
            self.finish(self.current(ts), ts, "stopped")
            return
        text = "（后台任务完成，自动继续）" if raw.startswith("<task-notification") else clean_user_text(raw)
        if not text:
            return
        if not self._origin_seen:
            self._origin_seen = True
            # 从桌面应用里启动的 claude -p 会继承 entrypoint，只有 turnOrigin 能区分
            entry = str(event.get("entrypoint") or "")
            if not self.sidechain and (event.get("turnOrigin") == "sdk" or entry == "cli" or entry.startswith("sdk")):
                self.kind = "cli"
        if self.turns and self.turns[-1]["state"] == "open":
            self.finish(self.turns[-1], self.updated)
        self.prompt(self.begin(ts), text)
        if "<command-name>/" in raw:  # 用户直接输入 /名字
            self.use_skill(text.split()[0].lstrip("/"), ts)

    def _assistant(self, event: dict[str, Any], message: dict[str, Any], ts: float | None) -> None:
        mid = str(message.get("id") or "")
        failed = bool(event.get("isApiErrorMessage"))
        if not failed:
            if message.get("model") != "<synthetic>":  # 客户端自己补的消息，不是模型
                self.model = message.get("model") or self.model
            self._count(mid, message.get("usage"), ts)
        texts = []
        content = message.get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and str(block.get("text") or "").strip():
                texts.append(block["text"].strip())
            elif block.get("type") == "tool_use":
                args = block.get("input") if isinstance(block.get("input"), dict) else {}
                if block.get("name") == "Skill" and args.get("skill"):
                    self.use_skill(str(args["skill"]), ts)
                brief = next((args[k] for k in ("command", "file_path", "pattern", "url", "description", "prompt") if args.get(k)), None)
                self.step(ts, "tool", str(brief or json.dumps(args, ensure_ascii=False)), str(block.get("name") or "tool"), str(block.get("id") or ""))
        text = "\n\n".join(texts)
        turn = self.current(ts)
        if failed:
            self.finish(turn, ts, "failed", text)
        elif message.get("stop_reason") in ("end_turn", "stop_sequence", "max_tokens", "refusal"):
            if self._reply_id == mid and turn["reply"] and text:
                text = f"{turn['reply']}\n\n{text}"
            self._reply_id = mid
            self.finish(turn, ts, "done", text)
        else:
            if turn["state"] != "open":  # 没有新指令却继续干活，说明这一轮还没完
                turn["state"], turn["end"] = "open", None
            if text:
                self.step(ts, "say", text)

    def _count(self, mid: str, usage: Any, ts: float | None) -> None:
        """同一条回复会拆成多行，每行都带用量，只算最后一次。"""
        if not isinstance(usage, dict):
            return
        cached = int(usage.get("cache_read_input_tokens") or 0)
        fresh = int(usage.get("input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0)
        self.spend(ts, fresh + cached, cached, int(usage.get("output_tokens") or 0), mid)

    def resume_command(self) -> str:
        # claude --resume 只能在原目录里找到会话
        if self.kind == "sub" or not os.path.isdir(self.cwd):
            return ""
        return f"cd {shlex.quote(self.cwd)} && claude --resume {shlex.quote(self.id)}"


class AntigravitySession(Session):
    agent = "antigravity"
    DISPATCH_RE = re.compile(r"(?:codex\S*\s+exec(?!\s+resume)|claude\S*\s+(?:.*\s)?-p|agy\S*\s+(?:.*\s)?(?:-p|--print|--prompt))\b", re.S)

    def __init__(self, sid: str, keep_steps: bool = False, cli: bool = False) -> None:
        super().__init__(sid, keep_steps)
        self.dispatches: list[dict[str, Any]] = []
        self._pending: deque[str] = deque()
        self._call_seq = 0
        if cli:
            self.kind = "cli"

    def handle(self, event: dict[str, Any]) -> None:
        ts = parse_iso(event.get("created_at"))
        kind = event.get("type")
        content = str(event.get("content") or "")
        if kind == "USER_INPUT":
            self.touch(ts)
            self._pending.clear()
            request = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.S)
            text = request.group(1) if request else content.strip()
            # agy --mode plan 会在任务前自动加上 "/plan "，去掉它才能识别来源行
            text = re.sub(r"^/plan\s+(?=来自\s*[:：])", "", text.lstrip())
            turn = self.begin(ts)
            self.prompt(turn, text)
            if turn["from"] or str(event.get("source") or "").upper() in ("CLI", "HEADLESS"):
                self.kind = "cli"
        elif kind == "PLANNER_RESPONSE":
            self.touch(ts)
            self.model = event.get("model") or self.model
            cached = int(event.get("cache_read_tokens") or 0)
            self.spend(ts, int(event.get("input_tokens") or 0) + cached, cached, int(event.get("output_tokens") or 0))
            calls = event.get("tool_calls") or []
            turn = self.current(ts)
            if not calls:
                state = "failed" if str(event.get("status") or "").upper() == "ERROR" else "done"
                self.finish(turn, ts, state, content.strip())
                return
            turn["state"], turn["end"] = "open", None
            if content.strip():
                self.step(ts, "say", content.strip())
            for call in calls:
                args = call.get("args") if isinstance(call.get("args"), dict) else {}
                command = str(args.get("CommandLine") or "").strip('"')
                brief = command or str(args.get("Path") or "") or json.dumps(args, ensure_ascii=False)
                self._call_seq += 1
                cid = f"agy-{self._call_seq}"
                self.step(ts, "tool", brief, str(call.get("name") or "tool"), cid)
                self._pending.append(cid)
                for name in SKILL_FILE_RE.findall(brief):
                    self.use_skill(name, ts)
                if ts is not None and self.DISPATCH_RE.search(command) and "--help" not in command:
                    folder = re.search(r"-C\s+(\S+)", command) or re.search(r"(?:^|[;&|]\s*)cd\s+(\S+)", command)
                    agent = "codex" if "codex" in command else ("claude" if "claude" in command else "antigravity")
                    cwd = folder.group(1).strip("'\"") if folder else ""
                    self.dispatches.append({"ts": ts, "cwd": cwd, "agent": agent, "used": False})
                    self.cwd = self.cwd or cwd
        elif kind == "GENERIC":
            self.touch(ts)
            if self._pending:
                cid = self._pending.popleft()
                exit_code = event.get("exit_code")
                failed = (isinstance(exit_code, int) and exit_code != 0) or str(event.get("status") or "").upper() == "ERROR"
                self.step_output(cid, content, failed)

    def resume_command(self) -> str:
        if self.kind == "sub":
            return ""
        command = f"agy --conversation {shlex.quote(self.id)}"
        return f"cd {shlex.quote(self.cwd)} && {command}" if os.path.isdir(self.cwd) else command


# ---------- 读取文件 ----------


def zstd_lines(path: str) -> Iterator[bytes]:
    try:
        from compression import zstd  # Python 3.14+
    except ImportError:
        proc = subprocess.Popen(["zstd", "-dcq", path], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        assert proc.stdout is not None
        with proc.stdout:
            yield from proc.stdout
        if proc.wait() != 0:
            raise OSError(f"zstd 解压失败：{path}")
    else:
        with zstd.open(path, "rb") as f:
            yield from f


class Tracked:
    """会话和它的日志文件。普通日志只读新增部分。"""

    def __init__(self, session: Session, files: list[str]) -> None:
        self.session = session
        self.files = files
        self.offsets = {path: 0 for path in files}
        self.signature: tuple[Any, ...] = ()
        self.mtime = 0.0

    def stat(self) -> tuple[Any, ...]:
        return tuple((p, s.st_size, s.st_mtime_ns, s.st_ino) for p in self.files for s in [os.stat(p)])

    def can_append(self, signature: tuple[Any, ...]) -> bool:
        """只有最后一个普通日志变长时才能接着读，其他变化都要重读。"""
        old = self.signature
        if not old:
            return True
        return (
            len(old) == len(signature)
            and old[:-1] == signature[:-1]
            and old[-1][3] == signature[-1][3]
            and signature[-1][1] >= self.offsets[self.files[-1]]
            and not self.files[-1].endswith(".zst")
        )

    def read(self, signature: tuple[Any, ...]) -> None:
        for path in self.files:
            if path.endswith(".zst"):
                if not self.offsets[path]:
                    for line in zstd_lines(path):
                        self.session.feed(line)
                    self.offsets[path] = 1
                continue
            with open(path, "rb") as f:
                f.seek(self.offsets[path])
                for line in f:
                    if not line.endswith(b"\n"):  # 正在写的半行留到下次
                        break
                    self.offsets[path] += len(line)
                    self.session.feed(line)
        self.signature = signature
        self.mtime = max(s[2] for s in signature) / 1e9


class Library:
    """扫描全部会话。后台线程负责更新，请求只读快照。"""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.shelf = skills.Shelf(home, checkout=Path(__file__).resolve().parents[3])
        self.codex = home / ".codex"
        self.claude = home / ".claude" / "projects"
        self.antigravity = home / ".gemini" / "antigravity"
        self.antigravity_cli = home / ".gemini" / "antigravity-cli"
        self.items: dict[str, Tracked] = {}
        self.failed: dict[str, tuple[Any, ...]] = {}
        self.details: OrderedDict[str, Tracked] = OrderedDict()
        self.detail_lock = threading.Lock()
        self.snapshot: dict[str, Any] = {"version": "", "loading": 0, "unreadable": 0, "sessions": []}
        self.quota_at = 0.0
        self.last_seen = time.time()
        self.wake = threading.Event()

    def discover(self) -> dict[str, tuple[str, list[str]]]:
        found: dict[str, tuple[str, list[str]]] = {}
        # Codex 会把旧会话压缩成 .zst，也会把长会话拆成 <id>_<段>.jsonl 多个文件
        groups: dict[str, dict[str, str]] = {}
        for path in glob.glob(str(self.codex / "sessions" / "*" / "*" / "*" / "rollout-*.jsonl*")):
            m = re.match(r"rollout-(?:\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-)?([^_.]+)(?:_[^.]+)?\.jsonl(\.zst)?$", os.path.basename(path))
            if m:
                base = path[:-4] if m.group(2) else path
                files = groups.setdefault(m.group(1), {})
                if base not in files or not m.group(2):  # 两种都在时用未压缩的
                    files[base] = path
        for sid, files in groups.items():
            found[f"codex:{sid}"] = ("codex", [files[base] for base in sorted(files)])
        for path in glob.glob(str(self.claude / "*" / "*.jsonl")):
            found[f"claude:{Path(path).stem}"] = ("claude", [path])
        for path in glob.glob(str(self.claude / "*" / "*" / "subagents" / "**" / "agent-*.jsonl"), recursive=True):
            found[f"claude:{Path(path).stem}"] = ("claude-sub", [path])
        for path in glob.glob(str(self.antigravity / "brain" / "*" / ".system_generated" / "logs" / "transcript.jsonl")):
            found[f"antigravity:{Path(path).parents[2].name}"] = ("antigravity", [path])
        for path in glob.glob(str(self.antigravity_cli / "brain" / "*" / ".system_generated" / "logs" / "transcript.jsonl")):
            found[f"antigravity:{Path(path).parents[2].name}"] = ("antigravity-cli", [path])
        return found

    def create(self, key: str, source: str, files: list[str], keep_steps: bool = False) -> Tracked:
        sid = key.split(":", 1)[1]
        session: Session
        if source == "codex":
            session = CodexSession(sid, keep_steps)
        elif source in ("antigravity", "antigravity-cli"):
            session = AntigravitySession(sid, keep_steps, cli=source == "antigravity-cli")
        else:
            session = ClaudeSession(sid, keep_steps, sidechain=source == "claude-sub")
            if source == "claude-sub":
                path = Path(files[0])
                parts = path.parts
                session.parent = f"claude:{parts[parts.index('subagents', len(self.claude.parts)) - 1]}"
                try:
                    meta = json.loads(path.with_suffix(".meta.json").read_text(encoding="utf-8"))
                    session.name = str(meta.get("description") or meta.get("agentType") or "")
                except (OSError, ValueError, AttributeError):
                    pass
        return Tracked(session, files)

    def update(self) -> None:
        """读一遍有变化的会话，新的在前；首次扫描时边读边发布。"""
        found = self.discover()
        for key in list(self.items):
            if key not in found:
                del self.items[key]
        todo = []
        for key, (source, files) in found.items():
            item = self.items.get(key)
            if item is None or item.files != files:
                item = self.create(key, source, files)
            try:
                signature = item.stat()
            except OSError:
                continue
            if signature != item.signature and self.failed.get(key) != signature:
                if not item.can_append(signature):
                    item = self.create(key, source, files)
                todo.append((max(s[2] for s in signature), key, item, signature))
        todo.sort(key=lambda entry: entry[0], reverse=True)
        published = time.time()
        for done, (_, key, item, signature) in enumerate(todo, 1):
            try:
                item.read(signature)
                self.items[key] = item
                self.failed.pop(key, None)
            except OSError:
                self.failed[key] = signature
                self.items.pop(key, None)
            if time.time() - published > 0.7:
                self.publish(len(todo) - done)
                published = time.time()
        self.failed = {k: v for k, v in self.failed.items() if k in found}
        self.publish(0)

    def names(self) -> dict[str, str]:
        """原生应用里的会话名。"""
        names: dict[str, str] = {}
        try:
            with open(self.codex / "session_index.jsonl", encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        entry = json.loads(line)
                        names[f"codex:{entry['id']}"] = make_title(str(entry.get("thread_name") or ""))
                    except (ValueError, KeyError, TypeError):
                        continue
        except OSError:
            pass
        for root in (self.antigravity, self.antigravity_cli):
            for path in glob.glob(str(root / "annotations" / "*.pbtxt")):
                try:
                    m = re.search(r'title\s*:\s*"((?:\\.|[^"\\])*)"', Path(path).read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    continue
                if m:
                    names[f"antigravity:{Path(path).stem}"] = decode_pbtxt_string(m.group(1)).strip()
        return names

    def infer_antigravity(self) -> None:
        """旧派单没有来源行时，按时间和目录推测；只认唯一、最近的一条。"""
        dispatches = [(s.key, d) for t in self.items.values() for s in [t.session] if isinstance(s, AntigravitySession) for d in s.dispatches]
        if not dispatches:
            return
        for _, dispatch in dispatches:
            dispatch["used"] = False
        orphans = [t.session for t in self.items.values() if t.session.kind == "cli" and (t.session.parent is None or t.session.inferred)]
        for session in sorted(orphans, key=lambda s: s.created or 0):
            session.parent, session.inferred = None, False
            near = [
                (abs(session.created - d["ts"]), key, d)
                for key, d in dispatches
                if session.created
                and not d["used"]
                and d["agent"] == session.agent
                and -15 <= session.created - d["ts"] <= 180
                and (not d["cwd"] or not session.cwd or os.path.normpath(d["cwd"]) == os.path.normpath(session.cwd))
            ]
            if near:
                _, key, dispatch = min(near, key=lambda n: n[0])
                dispatch["used"] = True
                session.parent, session.inferred = key, True

    def publish(self, loading: int) -> None:
        now = time.time()
        self.infer_antigravity()
        names = self.names()
        sessions = []
        for key, item in self.items.items():
            session = item.session
            if not session.turns or getattr(session, "hidden", False):  # 只有元数据的空会话没有可看的内容
                continue
            if names.get(key) and session.kind != "sub":
                session.name = names[key]
            sessions.append(self.summary(item, now))
        sessions.sort(key=lambda s: s["updated"], reverse=True)
        data = {"loading": loading, "unreadable": len(self.failed), "sessions": sessions}
        # 执行时长每秒都变，不算作内容变化
        stable = [{k: v for k, v in s.items() if k != "active"} for s in sessions]
        digest = json.dumps([loading, len(self.failed), stable], ensure_ascii=False, sort_keys=True)
        self.snapshot = {"version": hashlib.sha1(digest.encode("utf-8")).hexdigest()[:16], **data}

    def summary(self, item: Tracked, now: float) -> dict[str, Any]:
        data = item.session.summary(now, item.mtime)
        parent = self.items.get(item.session.parent or "")
        data["verdict"] = item.session.current_verdict(parent.session if parent else None)
        return data

    def flow(self, key: str) -> dict[str, Any] | None:
        """主控和它派出的全部会话之间的往来，按时间排好。"""
        items = dict(self.items)
        root = items.get(key)
        if root is None:
            return None
        children: dict[str, list[Tracked]] = {}
        for item in items.values():
            if item.session.parent and item.session.turns and not getattr(item.session, "hidden", False):
                children.setdefault(item.session.parent, []).append(item)
        team: dict[str, Tracked] = {key: root}
        waiting = [key]
        while waiting:
            for item in children.get(waiting.pop(), []):
                if item.session.key not in team:
                    team[item.session.key] = item
                    waiting.append(item.session.key)

        now = time.time()
        events: list[dict[str, Any]] = []

        def add(order: int, t: float | None, kind: str, a: str, b: str, text: str, **extra: Any) -> None:
            events.append({"t": t or 0, "order": order, "kind": kind, "a": a, "b": b, "text": short(text, 4000), **extra})

        for member, item in team.items():
            if member == key:
                continue
            session = item.session
            for i, turn in enumerate(session.turns):
                sender = turn["from"] if turn["from"] in team else session.parent
                # 续接时没写来源，分不清是主控还是用户自己接着聊的
                unsure = i > 0 and not turn["from"] and session.kind != "sub"
                add(1, turn["start"], "send", str(sender), member, turn["prompt"], turn=i, unsure=unsure)
                self._add_reply(add, session, i, now, item.mtime, str(sender))
            verdict = items[session.parent].session.verdicts.get(member) if session.parent in items else None
            if verdict:
                add(3, verdict["t"], "verdict", str(session.parent), member, verdict["why"], result=verdict["result"])

        sends = sorted(e["t"] for e in events if e["kind"] == "send" and e["a"] == key)
        quiet: list[dict[str, Any]] = []
        turns = root.session.turns
        for i, turn in enumerate(turns):
            start = turn["start"] or 0
            following = turns[i + 1]["start"] if i + 1 < len(turns) else None
            if any(start <= t and (following is None or t < following) for t in sends):
                quiet = []
                add(0, start, "ask", "user", key, turn["prompt"], turn=i)
                self._add_reply(add, root.session, i, now, root.mtime, "user", order=4)
            else:  # 没派单的几轮合成一条
                if not quiet:
                    add(0, start, "quiet", "user", key, "", items=quiet)
                quiet.append({"turn": i, "text": make_title(turn["prompt"])})
        events.sort(key=lambda e: (e["t"], e["order"]))
        members = [self.summary(item, now) for item in team.values()]
        members[1:] = sorted(members[1:], key=lambda m: m["created"])
        stable = [{k: v for k, v in m.items() if k != "active"} for m in members]
        digest = hashlib.sha1(json.dumps([events, stable], ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        return {"key": key, "version": digest, "members": members, "events": events}

    @staticmethod
    def _add_reply(add: Any, session: Session, i: int, now: float, mtime: float, to: str, order: int = 2) -> None:
        turn = session.turns[i]
        state = session.turn_state(i, now, mtime)
        end = turn["end"] or (now if state == "running" else session.updated)
        took = int(turn["end"] - turn["start"]) if turn["end"] and turn["start"] else None
        text = turn["reply"] or (session.activity if state == "running" else "")
        # 进行中的一轮用固定时间排在最后，免得每次刷新都算作有变化
        t = 9e12 if state == "running" else end
        add(order, t, "reply", session.key, to, text, turn=i, state=state, count=turn["count"], failed=turn["failed"], took=took)

    def stats(self, days: int) -> dict[str, Any]:
        """按模型、角色、日期汇总 Token。days=0 表示全部。"""
        items = dict(self.items)
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        since = (midnight - timedelta(days=days - 1)).timestamp() if days else 0.0
        shown = {k: t.session for k, t in items.items() if t.session.turns and not getattr(t.session, "hidden", False)}
        bosses = {s.parent for s in shown.values() if s.parent in shown}

        def role(session: Session) -> str:
            if getattr(session, "hidden", False):  # Codex 的审批检查算在它服务的会话头上
                owner = shown.get(session.parent or "")
                return role(owner) if owner else "solo"
            return "worker" if session.parent in shown else "boss" if session.key in bosses else "solo"

        def blank() -> dict[str, int]:
            return {"fresh": 0, "cached": 0, "output": 0}

        rows: dict[tuple[str, str, str], dict[str, Any]] = {}
        daily: dict[tuple[str, str, str], dict[str, int]] = {}
        own: dict[str, dict[str, int]] = {}
        seen: set[Any] = set()

        def row(agent: str, model: str, who: str) -> dict[str, Any]:
            extra = {"sessions": 0, "turns": 0, "failed": 0, "active": 0.0, "通过": 0, "返工": 0, "放弃": 0}
            return rows.setdefault((agent, model, who), {"agent": agent, "model": model, "role": who, **blank(), **extra})

        # 重复的记录归最早的会话；回退产生的副本开始时间相同，归还在用的那个
        for item in sorted(items.values(), key=lambda t: (t.session.created or 0, -(t.session.updated or 0))):
            session = item.session
            who = role(session)
            for uid, (ts, model, total, cached, output) in list(session.spent.items()):
                if uid in seen:
                    continue
                seen.add(uid)
                if ts < since:
                    continue
                day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
                for bucket in (
                    row(session.agent, model or "未知模型", who),
                    daily.setdefault((day, session.agent, who), blank()),
                    own.setdefault(session.key, blank()),
                ):
                    bucket["fresh"] += total - cached
                    bucket["cached"] += cached
                    bucket["output"] += output
            if session.key not in shown:
                continue
            turns = []
            for turn in session.turns:
                mark = (session.agent, turn["start"], turn["prompt"][:80])
                if mark not in seen and (turn["start"] or 0) >= since:
                    turns.append(turn)
                seen.add(mark)
            if turns:
                target = row(session.agent, session.model or "未知模型", who)
                target["sessions"] += 1
                target["turns"] += len(turns)
                target["failed"] += sum(t["state"] == "failed" for t in turns)
                target["active"] += sum(max(0.0, t["end"] - t["start"]) for t in turns if t["end"] and t["start"])
                verdict = session.current_verdict(shown.get(session.parent or ""))
                if verdict:
                    target[verdict["result"]] += 1

        casts = []
        for key in bosses:
            boss = shown[key]
            if boss.parent in shown:
                continue
            team, waiting = [], [key]
            while waiting:
                parent = waiting.pop()
                for session in shown.values():
                    if session.parent == parent and session.key != key and session.key not in team:
                        team.append(session.key)
                        waiting.append(session.key)
            workers = blank()
            for member in team:
                for name, value in own.get(member, blank()).items():
                    workers[name] += value
            mine = own.get(key, blank())
            if any(workers.values()):
                updated = max(shown[k].updated or 0 for k in [key, *team])
                casts.append({"key": key, "agent": boss.agent, "title": boss.title(), "count": len(team), "updated": updated, "boss": mine, "workers": workers})
        casts.sort(key=lambda c: c["updated"], reverse=True)
        result = {
            "days": days,
            "rows": sorted(rows.values(), key=lambda r: r["fresh"] + r["output"], reverse=True),
            "daily": [{"day": d, "agent": a, "role": r, **v} for (d, a, r), v in sorted(daily.items())],
            "casts": casts,
        }
        return {"version": hashlib.sha1(json.dumps(result, sort_keys=True).encode()).hexdigest()[:16], **result}

    def cleanup(self, days: int) -> dict[str, Any]:
        return cleanup.report(self.snapshot["sessions"], self.home, days, quota.codex_binary() or "codex")

    def skills(self) -> dict[str, Any]:
        """各 Skill 装在哪、什么版本，加上从会话日志里数出来的使用次数。"""
        data = self.shelf.report()
        used: dict[str, dict[str, set[float]]] = {}
        for item in list(self.items.values()):
            if not getattr(item.session, "hidden", False):
                for name, turn in list(item.session.skills):  # 分叉会话抄来的历史时间相同，用集合去重
                    used.setdefault(name, {}).setdefault(item.session.agent, set()).add(turn)
        for row in [*data["tracked"], *data["others"]]:
            row["used"] = {agent: {"count": len(turns), "last": max(turns)} for agent, turns in used.get(row["name"], {}).items()}
        return data

    def refresh_quota(self) -> None:
        """Codex 查额度不花钱，可以自动更新；Claude 要发请求，只在用户点了以后查。"""
        if time.time() - self.quota_at > QUOTA_SECONDS:
            self.quota_at = time.time()
            threading.Thread(target=quota.check, args=("codex",), daemon=True).start()

    def detail(self, key: str, everything: bool = False) -> dict[str, Any] | None:
        known = self.items.get(key)
        if known is None:
            return None
        with self.detail_lock:
            item = self.details.pop(key, None)
            source = (
                "claude-sub"
                if key.startswith("claude:") and known.session.kind == "sub"
                else ("antigravity-cli" if key.startswith("antigravity:") and known.session.kind == "cli" else known.session.agent)
            )
            if item is None or item.files != known.files:
                item = self.create(key, source, known.files, keep_steps=True)
            try:
                signature = item.stat()
                if signature != item.signature:
                    if not item.can_append(signature):
                        item = self.create(key, source, known.files, keep_steps=True)
                    item.read(signature)
            except OSError:
                return None
            self.details[key] = item
            while len(self.details) > 4:
                self.details.popitem(last=False)
            session = item.session
            session.name = known.session.name or session.name
            session.parent, session.inferred = known.session.parent, known.session.inferred
            turns = session.turns if everything else session.turns[-TURN_LIMIT:]
            now = time.time()
            data = session.summary(now, item.mtime)
            data["verdict"] = self.summary(known, now)["verdict"]
            data.update(
                tokens=dict(session.tokens),
                resume=session.resume_command(),
                hidden=len(session.turns) - len(turns),
                items=[{**turn, "steps": list(turn["steps"])} for turn in turns],
            )
            stable = json.dumps([signature, data["state"], data["title"], data["parent"], data["verdict"], everything], default=str)
            data["version"] = hashlib.sha1(stable.encode("utf-8")).hexdigest()[:16]
            return data

    def run(self) -> None:
        while True:
            try:
                self.refresh_quota()
                self.update()
            except Exception as error:  # 单次扫描出错不能让监控停掉
                print(f"扫描出错，稍后重试：{error!r}", flush=True)
            time.sleep(2)
            if time.time() - self.last_seen > 15:  # 没人看就不扫
                self.wake.clear()
                self.wake.wait()

    def seen(self) -> None:
        self.last_seen = time.time()
        self.wake.set()


# ---------- HTTP ----------


class Handler(BaseHTTPRequestHandler):
    library: Library

    def log_message(self, format: str, *args: Any) -> None:
        return

    def send(self, body: bytes, content_type: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, data: Any, status: int = 200) -> None:
        self.send(json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json", status)

    def local(self) -> bool:
        # 会话内容很私密：拒绝借域名解析绕进来的网页请求
        if urlparse(f"//{self.headers.get('Host', '')}").hostname in ("127.0.0.1", "localhost", "::1"):
            return True
        self.send_json({"error": "forbidden host"}, 403)
        return False

    def do_POST(self) -> None:
        """会花额度、联网或改动安装的操作，都要用户点了才做。自定义请求头能挡住别的网页代发。"""
        if not self.local():
            return
        url = urlparse(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        agent = query.get("agent", "")
        if self.headers.get("X-Agent-Cast") != "1":
            self.send_json({"error": "forbidden"}, 403)
        elif url.path == "/api/quota" and agent in quota.CHECKS:
            self.send_json(quota.check(agent))
        elif url.path == "/api/skills":
            self.change_skills(query)
        else:
            self.send_json({"error": "not found"}, 404)

    def change_skills(self, query: dict[str, str]) -> None:
        shelf, action = self.library.shelf, query.get("do")
        skill, place, errors = query.get("skill", ""), query.get("place", ""), {}
        try:
            if action == "check":
                errors = shelf.check()
            elif action == "use":
                shelf.use(skill, place, query.get("version", ""))
            elif action == "remove":
                shelf.remove(skill, place)
            else:
                self.send_json({"error": "not found"}, 404)
                return
        except (skills.SkillError, OSError) as error:
            errors = {skill: str(error)}
        self.send_json({**self.library.skills(), "errors": errors})

    def do_GET(self) -> None:
        if not self.local():
            return
        url = urlparse(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path in ("/", "/index.html"):
            self.send((ASSETS_DIR / "index.html").read_bytes(), "text/html")
        elif url.path == "/api/sessions":
            self.library.seen()
            data = self.library.snapshot
            self.send_json({"unchanged": True} if data["version"] and data["version"] == query.get("v") else data)
        elif url.path == "/api/quota":
            self.send_json(quota.load_last())
        elif url.path == "/api/stats":
            days = query.get("days", "7")
            stats = self.library.stats(int(days) if days in ("0", "1", "7", "30") else 7)
            self.send_json({"unchanged": True} if stats["version"] == query.get("v") else stats)
        elif url.path == "/api/skills":
            self.send_json({**self.library.skills(), "errors": {}})
        elif url.path == "/api/cleanup":
            days = query.get("days", "30")
            self.send_json(self.library.cleanup(int(days) if days in ("7", "30", "90") else 30))
        elif url.path == "/api/flow":
            flow = self.library.flow(query.get("key", ""))
            if flow is None:
                self.send_json({"error": "session not found"}, 404)
            else:
                self.send_json({"unchanged": True} if flow["version"] == query.get("v") else flow)
        elif url.path == "/api/session":
            detail = self.library.detail(query.get("key", ""), query.get("all") == "1")
            if detail is None:
                self.send_json({"error": "session not found"}, 404)
            else:
                self.send_json({"unchanged": True} if detail["version"] == query.get("v") else detail)
        else:
            self.send_json({"error": "not found"}, 404)


def main() -> None:
    port = int(os.environ.get("PORT", "18765"))
    Handler.library = Library(Path.home())
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=Handler.library.run, daemon=True).start()
    print(f"Agent Cast Studio 监控台：http://127.0.0.1:{port}", flush=True)
    if not shutil.which("zstd"):
        print("提示：没找到 zstd 命令，Codex 压缩过的旧会话可能读不了。", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
