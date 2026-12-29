import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import unittest.mock
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

MONITOR_PATH = Path(__file__).resolve().parents[1] / "skills" / "agent-cast-studio" / "scripts" / "monitor.py"
_spec = importlib.util.spec_from_file_location("agent_cast_monitor", MONITOR_PATH)
assert _spec and _spec.loader
monitor = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(monitor)

DAY = "2026-12-29T05:"


def codex_meta(sid, **extra):
    return {"timestamp": f"{DAY}00:00.5Z", "type": "session_meta", "payload": {"id": sid, "cwd": "/repo", "originator": "codex_exec", "source": "exec", **extra}}


def codex_turn(prompt, reply, minute="01", **done):
    return [
        {"timestamp": f"{DAY}{minute}:00Z", "type": "event_msg", "payload": {"type": "task_started"}},
        {"timestamp": f"{DAY}{minute}:01Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"text": prompt}]}},
        {"timestamp": f"{DAY}{minute}:02Z", "type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "call_id": "c1", "arguments": '{"cmd": "ls"}'}},
        {"timestamp": f"{DAY}{minute}:03Z", "type": "response_item", "payload": {"type": "function_call_output", "call_id": "c1", "output": "Process exited with code 2\nOutput:\nno such file"}},
        {"timestamp": f"{DAY}{minute}:10Z", "type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": reply, **done}},
    ]


def claude_user(text, second="00", **extra):
    return {"type": "user", "timestamp": f"{DAY}02:{second}Z", "cwd": "/repo", "entrypoint": "claude-desktop", "turnOrigin": "human", "message": {"content": text}, **extra}


def claude_reply(text, second="09", stop="end_turn", **extra):
    usage = {"input_tokens": 10, "cache_read_input_tokens": 90, "output_tokens": 5}
    return {"type": "assistant", "timestamp": f"{DAY}02:{second}Z", "message": {"id": "m1", "model": "claude-x", "stop_reason": stop, "usage": usage, "content": [{"type": "text", "text": text}]}, **extra}


class LibraryCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.library = monitor.Library(self.home)

    def write(self, path, events, mode="w"):
        path = self.home / path
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, mode, encoding="utf-8") as f:
            f.writelines((e if isinstance(e, str) else json.dumps(e, ensure_ascii=False)) + "\n" for e in events)
        return path

    def codex(self, sid, events, suffix=""):
        return self.write(f".codex/sessions/2026/12/29/rollout-2026-12-29T05-00-00-{sid}{suffix}.jsonl", events)

    def claude(self, sid, events):
        return self.write(f".claude/projects/-repo/{sid}.jsonl", events)

    def antigravity(self, sid, events, cli=False):
        root = ".gemini/antigravity-cli" if cli else ".gemini/antigravity"
        return self.write(f"{root}/brain/{sid}/.system_generated/logs/transcript.jsonl", events)

    def scan(self):
        self.library.update()
        return {s["key"]: s for s in self.library.snapshot["sessions"]}


class TestText(unittest.TestCase):
    def test_split_source(self):
        self.assertEqual(monitor.split_source("来自: claude/abc\n\n修 bug"), ("claude:abc", "修 bug"))
        self.assertEqual(monitor.split_source("来自：Codex/abc"), ("codex:abc", ""))
        for text in ("正文提到 来自: claude/abc", "来自: 产品/需求", "来自: claude/"):
            self.assertEqual(monitor.split_source(text), (None, text))

    def test_make_title(self):
        self.assertEqual(monitor.make_title("---\norder_id: O1\n---\n\n# 派单任务：补测试\n详情"), "补测试")
        self.assertEqual(monitor.make_title("来自: claude/abc\n\n修 bug"), "修 bug")
        self.assertEqual(monitor.make_title("[运行约束] 只看不改\n\n项目目录：/x\n\n任务：\n# 审一下"), "审一下")
        self.assertEqual(monitor.make_title("来自: claude/abc\n标题: 接通真实数据\n\n要达成什么"), "接通真实数据")
        self.assertEqual(monitor.make_title("  "), "")

    def test_clean_user_text(self):
        self.assertEqual(monitor.clean_user_text("<environment_context>\nx\n</environment_context>"), "")
        self.assertEqual(monitor.clean_user_text("<system-reminder>x</system-reminder>\n你好"), "你好")
        self.assertEqual(monitor.clean_user_text("<div> 这个标签怎么居中"), "<div> 这个标签怎么居中")

    def test_decode_pbtxt_string(self):
        self.assertEqual(monitor.decode_pbtxt_string(r'\345\262\227\344\275\215\n\"A\"'), '岗位\n"A"')


class TestTree(LibraryCase):
    def test_cross_agent_dispatch_links_by_source_line(self):
        self.claude("boss", [claude_user("重构登录"), claude_reply("好")])
        self.codex("kid", [codex_meta("kid"), "{坏行", *codex_turn("来自: claude/boss\n\n修 add", "修好了")])
        found = self.scan()
        self.assertEqual(found["codex:kid"]["parent"], "claude:boss")
        self.assertFalse(found["codex:kid"]["inferred"])
        self.assertEqual((found["codex:kid"]["kind"], found["codex:kid"]["title"]), ("cli", "修 add"))
        self.assertEqual(found["claude:boss"]["kind"], "app")

    def test_headless_claude_is_cli_even_when_started_from_desktop(self):
        self.claude("kid", [claude_user("来自: codex/boss\n审一下", turnOrigin="sdk"), claude_reply("没问题")])
        kid = self.scan()["claude:kid"]
        self.assertEqual((kid["kind"], kid["parent"]), ("cli", "codex:boss"))

    def test_native_codex_child_skips_copied_parent_history(self):
        source = {"subagent": {"thread_spawn": {}}}
        copied = [{**e, "ordinal": i} for i, e in enumerate(codex_turn("父会话的问题", "父会话的回答"), 1)]
        own = [{**e, "ordinal": 50 + i} for i, e in enumerate(codex_turn("子任务", "子答复"))]
        meta = codex_meta("kid", source=source, parent_thread_id="boss", agent_path="/root/fix_ui", subagent_history_start_ordinal=50)
        self.codex("kid", [meta, codex_meta("boss"), *copied, *own])
        kid = self.scan()["codex:kid"]
        self.assertEqual((kid["kind"], kid["parent"], kid["title"], kid["turns"]), ("sub", "codex:boss", "fix ui", 1))

    def test_codex_approval_reviewer_is_hidden(self):
        self.codex("guard", [codex_meta("guard", source={"subagent": {"other": "guardian"}}, parent_thread_id="boss"), *codex_turn("x", "y")])
        self.assertEqual(self.scan(), {})

    def test_native_claude_subagent(self):
        self.claude("boss", [claude_user("做个游戏"), claude_reply("好")])
        folder = ".claude/projects/-repo/boss/subagents"
        self.write(f"{folder}/agent-1.jsonl", [claude_user("看代码", isSidechain=True), claude_reply("看完", isSidechain=True)])
        self.write(f"{folder}/agent-1.meta.json", [{"description": "查渲染代码"}])
        kid = self.scan()["claude:agent-1"]
        self.assertEqual((kid["kind"], kid["parent"], kid["title"]), ("sub", "claude:boss", "查渲染代码"))

    def test_old_antigravity_dispatch_is_inferred(self):
        step = {"type": "PLANNER_RESPONSE", "created_at": f"{DAY}00:00Z", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "codex exec -C /repo - < p.md"}}]}
        self.antigravity("ant", [{"type": "USER_INPUT", "created_at": f"{DAY}00:00Z", "content": "主任务"}, step])
        self.codex("near", [codex_meta("near"), *codex_turn("修 add", "好")])
        self.codex("elsewhere", [codex_meta("elsewhere", cwd="/other"), *codex_turn("别的", "好")])
        found = self.scan()
        self.assertEqual((found["codex:near"]["parent"], found["codex:near"]["inferred"]), ("antigravity:ant", True))
        self.assertIsNone(found["codex:elsewhere"]["parent"])

    def test_antigravity_source_line_and_inferred_agy_dispatch(self):
        self.claude("boss", [claude_user("让 Antigravity 审"), claude_reply("验收: antigravity/kid 通过，清晰")])
        self.antigravity("kid", [
            {"type": "USER_INPUT", "created_at": f"{DAY}01:00Z", "content": "<USER_REQUEST>\n/plan 来自: claude/boss\n\n审一下\n</USER_REQUEST>"},
            {"type": "PLANNER_RESPONSE", "created_at": f"{DAY}01:10Z", "model": "gemini-4-neon-high", "input_tokens": 50, "cache_read_tokens": 30, "output_tokens": 20, "content": "没问题"},
        ], cli=True)
        self.antigravity("ant-boss", [
            {"type": "USER_INPUT", "created_at": f"{DAY}02:00Z", "content": "派给 agy"},
            {"type": "PLANNER_RESPONSE", "created_at": f"{DAY}02:00Z", "tool_calls": [{"name": "run_command", "args": {"CommandLine": 'agy -p "做一下" --output-format json'}}]},
        ])
        self.antigravity("ant-kid", [
            {"type": "USER_INPUT", "created_at": f"{DAY}02:01Z", "content": "做一下"},
            {"type": "PLANNER_RESPONSE", "created_at": f"{DAY}02:05Z", "content": "做好了"},
        ], cli=True)
        found = self.scan()
        self.assertEqual((found["antigravity:kid"]["kind"], found["antigravity:kid"]["parent"], found["antigravity:kid"]["inferred"]), ("cli", "claude:boss", False))
        self.assertEqual(found["antigravity:kid"]["title"], "审一下")
        self.assertEqual(found["antigravity:kid"]["verdict"]["result"], "通过")
        self.assertEqual((found["antigravity:ant-kid"]["kind"], found["antigravity:ant-kid"]["parent"], found["antigravity:ant-kid"]["inferred"]), ("cli", "antigravity:ant-boss", True))


class TestState(LibraryCase):
    def test_question_failure_and_stale(self):
        self.codex("ask", [codex_meta("ask"), *codex_turn("a", "**是否允许修改？**")])
        error = {"message": json.dumps({"error": {"message": "模型不支持"}})}
        self.codex("bad", [codex_meta("bad"), *codex_turn("b", None, error=error)])
        old = self.codex("old", [codex_meta("old"), *codex_turn("c", "")[:3]])
        os.utime(old, (1, 1))
        self.codex("run", [codex_meta("run"), *codex_turn("d", "")[:3]])
        found = self.scan()
        self.assertEqual({k[6:]: s["state"] for k, s in found.items()}, {"ask": "asking", "bad": "failed", "old": "stale", "run": "running"})
        self.assertEqual(found["codex:bad"]["last"], "模型不支持")

    def test_active_time_excludes_waiting_between_turns(self):
        self.codex("two", [codex_meta("two"), *codex_turn("a", "好", "01"), *codex_turn("b", "好", "50")])
        self.assertEqual(self.scan()["codex:two"]["active"], 20)

    def test_claude_usage_counts_each_message_once(self):
        self.claude("s", [claude_user("问"), claude_reply("一", stop="tool_use"), claude_reply("二")])
        self.scan()
        self.assertEqual(self.library.detail("claude:s")["tokens"], {"input": 100, "cached": 90, "output": 5})

    def test_detail_steps(self):
        self.codex("s", [codex_meta("s"), *codex_turn("来自: claude/b\n\n看看", "看完")])
        self.scan()
        turn = self.library.detail("codex:s")["items"][0]
        self.assertEqual((turn["from"], turn["prompt"], turn["reply"], turn["count"]), ("claude:b", "看看", "看完", 1))
        self.assertEqual((turn["steps"][0]["text"], turn["steps"][0]["out"], turn["steps"][0]["failed"]), ("ls", "no such file", True))
        self.assertIsNone(self.library.detail("codex:nope"))


    def test_new_codex_failures_are_counted(self):
        def out(text, call):
            return {"timestamp": f"{DAY}01:04Z", "type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": call, "output": [{"text": "%s\nOutput:\n" % text[0]}, {"text": text[1]}]}}

        def call(name):
            return {"timestamp": f"{DAY}01:03Z", "type": "response_item", "payload": {"type": "custom_tool_call", "name": "exec", "call_id": name, "input": "run()"}}

        done = json.dumps({"exit_code": 0, "original_token_count": 3, "output": "exit_code 9"}, separators=(",", ":"))
        bad = done.replace(":0,", ":1,")
        steps = [call("a"), out(("Script failed", "approval request failed"), "a"), call("b"), out(("Script completed", done), "b"), call("c"), out(("Script completed", bad), "c")]
        turn = codex_turn("x", "y")
        self.codex("s", [codex_meta("s"), *turn[:2], *steps, turn[-1]])
        self.scan()
        found = self.library.detail("codex:s")["items"][0]
        self.assertEqual((found["count"], found["failed"]), (3, 2))
        self.assertEqual(found["steps"][1]["out"], "exit_code 9")

    def test_antigravity_tool_failure_error_and_resume(self):
        self.antigravity("s", [
            {"type": "USER_INPUT", "created_at": f"{DAY}01:00Z", "content": "跑测试"},
            {"type": "PLANNER_RESPONSE", "created_at": f"{DAY}01:01Z", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest"}}]},
            {"type": "GENERIC", "created_at": f"{DAY}01:02Z", "exit_code": 1, "content": "AssertionError"},
            {"type": "PLANNER_RESPONSE", "created_at": f"{DAY}01:03Z", "status": "ERROR", "content": "模型超时"},
        ])
        self.scan()
        det = self.library.detail("antigravity:s")
        self.assertEqual((det["state"], det["resume"]), ("failed", "agy --conversation s"))
        turn = det["items"][0]
        self.assertEqual((turn["count"], turn["failed"], turn["steps"][0]["failed"], turn["steps"][0]["out"]), (1, 1, True, "AssertionError"))


class TestFlow(LibraryCase):
    def boss(self, reply):
        self.claude("boss", [claude_user("随便聊聊", "00"), claude_reply("好", "05"), {**claude_user("让 Codex 修"), "timestamp": f"{DAY}03:00Z"}, {**claude_reply(reply), "timestamp": f"{DAY}09:00Z"}])

    def test_order_labels_and_verdict(self):
        self.boss("做完了。\n\n- **验收**: `codex/kid` **通过**，改对了\n验收: codex/别人 返工")
        self.codex("kid", [codex_meta("kid"), *codex_turn("来自: claude/boss\n修 add", "能改吗？", "04"), *codex_turn("可以", "改好了", "06")])
        found = self.scan()
        self.assertEqual((found["codex:kid"]["verdict"]["result"], found["codex:kid"]["verdict"]["why"]), ("通过", "改对了"))
        flow = self.library.flow("claude:boss")
        self.assertEqual([m["key"] for m in flow["members"]], ["claude:boss", "codex:kid"])
        self.assertEqual([e["kind"] for e in flow["events"]], ["quiet", "ask", "send", "reply", "send", "reply", "verdict", "reply"])
        sends = [e for e in flow["events"] if e["kind"] == "send"]
        self.assertEqual([e["unsure"] for e in sends], [False, True])
        first = flow["events"][3]
        self.assertEqual((first["state"], first["failed"], first["took"]), ("asking", 1, 10))
        self.assertEqual(self.library.flow("claude:boss")["version"], flow["version"])
        self.assertIsNone(self.library.flow("claude:nope"))

    def test_resumed_task_keeps_old_verdict_only_in_history(self):
        self.boss("验收: codex/kid 通过，第一版通过")
        first = codex_turn("来自: claude/boss\n第一版", "好了", "04")
        second = codex_turn("来自: claude/boss\n第二版", "改好了", "10")
        for turn in (second[:1], second):
            self.codex("kid", [codex_meta("kid"), *first, *turn])
            self.assertIsNone(self.scan()["codex:kid"]["verdict"])
            events = self.library.flow("claude:boss")["events"]
            self.assertEqual([e["result"] for e in events if e["kind"] == "verdict"], ["通过"])

    def test_latest_verdict_wins_and_template_is_ignored(self):
        self.boss("验收: codex/kid 返工，漏了一处\n验收: codex/kid 通过\n验收: codex/<会话 ID> 放弃")
        self.codex("kid", [codex_meta("kid"), *codex_turn("来自: claude/boss\n修", "好", "04")])
        self.assertEqual(self.scan()["codex:kid"]["verdict"]["result"], "通过")

    def test_grandchildren_and_loops(self):
        self.boss("好")
        self.codex("kid", [codex_meta("kid"), *codex_turn("来自: claude/boss\n一", "好", "04")])
        self.codex("grand", [codex_meta("grand"), *codex_turn("来自: codex/kid\n二", "好", "05")])
        self.codex("x", [codex_meta("x"), *codex_turn("来自: codex/y\n三", "好")])
        self.codex("y", [codex_meta("y"), *codex_turn("来自: codex/x\n四", "好")])
        self.scan()
        sends = [(e["a"], e["b"]) for e in self.library.flow("claude:boss")["events"] if e["kind"] == "send"]
        self.assertEqual(sends, [("claude:boss", "codex:kid"), ("codex:kid", "codex:grand")])
        self.assertEqual(len(self.library.flow("codex:x")["members"]), 2)


class TestStats(LibraryCase):
    def tokens(self, total, last, minute="01"):
        def usage(n):
            return {"input_tokens": n, "cached_input_tokens": n // 2, "output_tokens": 1}

        info = {"total_token_usage": usage(total), "last_token_usage": usage(last)}
        return {"timestamp": f"{DAY}{minute}:05Z", "type": "event_msg", "payload": {"type": "token_count", "info": info}}

    def model(self, name):
        return {"timestamp": f"{DAY}00:01Z", "type": "turn_context", "payload": {"model": name}}

    def rows(self, days=0):
        return {(r["role"], r["agent"], r["model"]): r for r in self.library.stats(days)["rows"]}

    def test_codex_counter_resets_and_repeats(self):
        # 100 → 300（重复上报一次）→ 清零后是 50 → 再清零后是 60
        steps = [self.tokens(100, 100), self.tokens(300, 200), self.tokens(300, 200), self.tokens(50, 50), self.tokens(60, 60)]
        self.codex("s", [codex_meta("s"), *codex_turn("x", "y"), *steps])
        self.scan()
        self.assertEqual(self.library.detail("codex:s")["tokens"], {"input": 410, "cached": 205, "output": 4})

    def test_roles_verdicts_and_casts(self):
        verdict = {**claude_reply("验收: codex/kid 通过，好"), "timestamp": f"{DAY}09:00Z"}
        self.claude("boss", [claude_user("让 Codex 修"), verdict])
        self.codex("kid", [codex_meta("kid"), self.model("gpt-x"), *codex_turn("来自: claude/boss\n修", "好", "04"), self.tokens(100, 100)])
        guard = codex_meta("guard", source={"subagent": {"other": "guardian"}}, parent_thread_id="kid")
        self.codex("guard", [guard, self.model("review"), *codex_turn("x", "y"), self.tokens(20, 20)])
        self.codex("alone", [codex_meta("alone"), self.model("gpt-x"), *codex_turn("别的", "好"), self.tokens(40, 40)])
        self.scan()
        rows = self.rows()
        self.assertEqual(set(rows), {("boss", "claude", "claude-x"), ("worker", "codex", "gpt-x"), ("worker", "codex", "review"), ("solo", "codex", "gpt-x")})
        kid = rows["worker", "codex", "gpt-x"]
        self.assertEqual([kid[k] for k in ("fresh", "cached", "output", "sessions", "turns", "active", "通过", "返工")], [50, 50, 1, 1, 1, 10, 1, 0])
        self.assertEqual(rows["worker", "codex", "review"]["sessions"], 0)
        cast, = self.library.stats(0)["casts"]
        self.assertEqual((cast["key"], cast["count"]), ("claude:boss", 1))
        self.assertEqual((cast["boss"], cast["workers"]["fresh"]), ({"fresh": 10, "cached": 90, "output": 5}, 50))

    def test_forked_history_counts_once(self):
        old = [claude_user("问"), claude_reply("答")]
        reply = claude_reply("再答", "30")
        reply["message"] = {**reply["message"], "id": "m2"}
        self.claude("a", old)
        self.claude("b", [*old, claude_user("再问", "20"), reply])
        self.scan()
        row = self.rows()["solo", "claude", "claude-x"]
        self.assertEqual((row["fresh"], row["output"], row["turns"], row["sessions"]), (20, 10, 2, 1))

    def test_period(self):
        def at(day, uid):
            reply = claude_reply("答")
            reply["message"] = {**reply["message"], "id": uid}
            return [{**e, "timestamp": f"{day}T12:00:00Z"} for e in (claude_user(uid), reply)]

        now = monitor.datetime.now()
        near, far = ((now - monitor.timedelta(days=n)).strftime("%Y-%m-%d") for n in (3, 12))
        self.claude("s", [*at(far, "m1"), *at(near, "m2")])
        self.scan()
        found = {days: sum(r["turns"] for r in self.rows(days).values()) for days in (1, 7, 30, 0)}
        self.assertEqual(found, {1: 0, 7: 1, 30: 2, 0: 2})
        self.assertEqual(len(self.library.stats(30)["daily"]), 2)


class TestCleanup(LibraryCase):
    def git(self, folder, *args):
        who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "-C", str(folder), *who, *args], check=True, capture_output=True)

    def test_old_sessions(self):
        self.codex("old", [codex_meta("old"), *codex_turn("旧", "好")])
        self.claude("app", [claude_user("旧"), claude_reply("好")])
        self.claude("kept", [claude_user("旧二", "01"), claude_reply("好")])
        self.claude("bare", [claude_user("旧三", "02"), claude_reply("好")])
        self.antigravity("agy-old", [{"type": "USER_INPUT", "created_at": f"{DAY}01:00Z", "content": "旧四"}, {"type": "PLANNER_RESPONSE", "created_at": f"{DAY}01:05Z", "content": "好"}])
        self.antigravity("agy-kept", [{"type": "USER_INPUT", "created_at": f"{DAY}01:00Z", "content": "旧五"}, {"type": "PLANNER_RESPONSE", "created_at": f"{DAY}01:05Z", "content": "好"}])
        self.write(".gemini/antigravity/annotations/agy-kept.pbtxt", ['title: "旧五" archived: true'])
        folder = f"{monitor.cleanup.DESKTOP}/a/b"
        self.write(f"{folder}/local_1.json", [{"sessionId": "local_1", "cliSessionId": "app", "isArchived": False}])
        self.write(f"{folder}/local_2.json", [{"sessionId": "local_2", "cliSessionId": "kept", "isArchived": True}])
        self.scan()
        sessions = self.library.snapshot["sessions"]
        with unittest.mock.patch.object(monitor.cleanup.time, "time", lambda: sessions[0]["updated"] + 40 * 86400):
            found = {s["key"]: s for s in monitor.cleanup.old_sessions(sessions, self.home, 30, "/a b/codex")}
            self.assertEqual(monitor.cleanup.old_sessions(sessions, self.home, 90, "codex"), [])
        self.assertEqual({k: s["way"] for k, s in found.items()}, {"codex:old": "codex", "claude:app": "desktop", "claude:bare": "none", "antigravity:agy-old": "none"})
        self.assertEqual(found["codex:old"]["command"], "'/a b/codex' archive old")
        self.assertEqual(found["claude:app"]["app"], "local_1")

    def test_worktrees(self):
        main = Path(os.path.realpath(self.home)) / "my repo"
        main.mkdir()
        self.git(main, "init", "-q")
        (main / ".gitignore").write_text(".env\n")
        self.git(main, "add", ".")
        self.git(main, "commit", "-qm", "一")
        trees = {n: main.parent / f"wt {n}" for n in ("clean", "dirty", "ahead", "loose", "gone", "locked")}
        for name, path in trees.items():
            self.git(main, "worktree", "add", "-q", *(["--detach"] if name == "loose" else ["-b", name]), str(path))
        (trees["clean"] / ".env").write_text("x")
        (trees["dirty"] / "新.txt").write_text("x")
        self.git(trees["dirty"], "mv", ".gitignore", "moved")
        for name in ("ahead", "loose"):
            self.git(trees[name], "commit", "-q", "--allow-empty", "-m", "二")
        shutil.rmtree(trees["gone"])
        self.git(main, "worktree", "lock", str(trees["locked"]))
        rows = monitor.cleanup.worktrees([{"cwd": str(main), "updated": 1.0}, {"cwd": "/不存在", "updated": 1.0}])
        found = {Path(r["path"]).name[3:]: r for r in rows}
        states = {n: (r["state"], r["changes"], r["unmerged"]) for n, r in found.items()}
        self.assertEqual(states, {"clean": ("clean", 0, 0), "dirty": ("dirty", 2, 0), "ahead": ("clean", 0, 1), "loose": ("detached", 0, 1), "gone": ("gone", 0, 0), "locked": ("locked", 0, 0)})
        self.assertEqual(found["clean"]["ignored"], [".env"])
        # 有改动、有游离提交或上了锁的，不能给删除命令
        self.assertEqual([found[n]["command"] for n in ("dirty", "loose", "locked")], ["", "", ""])
        for name in ("clean", "ahead", "gone"):
            subprocess.run(["sh", "-c", found[name]["command"]], check=True, capture_output=True)
        left = {Path(r["path"]).name[3:] for r in monitor.cleanup.worktrees([{"cwd": str(main), "updated": 1.0}])}
        self.assertEqual(left, {"dirty", "loose", "locked"})
        self.git(main, "rev-parse", "refs/heads/ahead")


class TestStandaloneInstall(unittest.TestCase):
    def test_skill_works_without_checkout(self):
        name = "agent-cast-studio"
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / ".claude" / "skills" / name
            shutil.copytree(MONITOR_PATH.parents[1], target)
            self.assertIn(f"name: {name}\n", (target / "SKILL.md").read_text())
            self.assertTrue((target / "references" / "cli.md").is_file())
            check = """
import monitor
from pathlib import Path
home = Path.cwd().parents[3]
shelf = monitor.Library(home).shelf
assert shelf.checkout is None
assert "Agent Cast Studio" in (monitor.ASSETS_DIR / "index.html").read_text()
print(shelf.sources["agent-cast-studio"]["url"])
"""
            url = subprocess.check_output([sys.executable, "-E", "-s", "-c", check],
                                          cwd=target / "scripts", text=True)
            self.assertEqual(url.strip(), "https://github.com/JustJinDev/agent-cast-studio.git")


class TestSkills(LibraryCase):
    def setUp(self):
        super().setUp()
        self.up = self.home / "up"
        self.sources = {"cast": {"label": "", "url": str(self.up), "page": "", "path": "a b/cast"}}
        self.folder = self.up / "a b" / "cast"
        (self.folder / "ref").mkdir(parents=True)
        self.git("init", "-q")
        for n in (1, 2, 3):
            (self.folder / "SKILL.md").write_text(f"---\ndescription: 第 {n} 版\n---\n")
            (self.folder / "ref" / "说明.md").write_text("同样的内容")
            (self.folder / "run.sh").write_text("echo")
            (self.folder / "run.sh").chmod(0o755)
            self.git("add", ".")
            self.git("commit", "-qm", f"v{n}")
        (self.home / ".claude" / "skills").mkdir(parents=True)
        self.shelf = monitor.skills.Shelf(self.home, self.sources)
        self.target = self.home / ".claude" / "skills" / "cast"

    def git(self, *args):
        who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "-C", str(self.up), *who, *args], check=True, capture_output=True)

    def place(self):
        place, = self.shelf.report()["tracked"][0]["places"]
        return place

    def test_switch_and_roll_back(self):
        shutil.copytree(self.folder, self.target)
        self.assertEqual(self.place()["status"], "unchecked")
        self.assertEqual(self.shelf.check(), {})
        self.assertEqual(self.place()["status"], "latest")
        versions = [v["id"] for v in self.shelf.report()["tracked"][0]["versions"]]
        self.shelf.use("cast", "claude", versions[2])
        now = self.place()
        self.assertEqual((now["status"], now["behind"], now["version"]), ("behind", 2, versions[2]))
        self.assertTrue(os.access(self.target / "run.sh", os.X_OK))

        (self.target / "SKILL.md").write_text("我改过")
        (self.target / "我的.json").write_text("{}")
        now = self.place()
        self.assertEqual((now["status"], now["changed"]), ("modified", 2))
        self.shelf.use("cast", "claude", versions[0])
        self.assertEqual(self.place()["status"], "latest")
        self.shelf.use("cast", "claude", self.place()["backups"][0]["id"])  # 退回改过的那份
        self.assertEqual((self.target / "SKILL.md").read_text(), "我改过")
        self.assertTrue((self.target / "我的.json").exists())
        self.shelf.remove("cast", "claude")
        now = self.place()
        self.assertEqual((now["status"], len(now["backups"])), ("none", 4))

        self.git("commit", "-q", "--allow-empty", "-m", "无关")
        (self.folder / "SKILL.md").write_text("第 4 版")
        self.git("commit", "-qam", "v4")
        self.shelf.use("cast", "claude", versions[0])
        self.shelf.check()
        self.assertEqual(self.place()["behind"], 1)

    def test_symlink_target_is_never_touched(self):
        self.shelf.check()
        os.symlink(self.folder, self.target)
        before = monitor.skills.local_files(self.folder)
        self.assertEqual(self.place()["link"], os.path.realpath(self.folder))
        self.shelf.use("cast", "claude", self.shelf.versions("cast")[2]["id"])
        self.assertFalse(self.target.is_symlink())
        self.shelf.use("cast", "claude", self.place()["backups"][-1]["id"])
        self.assertTrue(self.target.is_symlink())
        self.shelf.remove("cast", "claude")
        self.assertEqual(monitor.skills.local_files(self.folder), before)

    def test_bad_requests_change_nothing(self):
        self.shelf.check()
        shutil.copytree(self.folder, self.target)
        before = monitor.skills.local_files(self.target)
        for args in (("cast", "claude", "nope"), ("cast", "claude", "backup:../../x"), ("../x", "claude", "nope"), ("cast", "codex", "nope")):
            with self.assertRaises(monitor.skills.SkillError):
                self.shelf.use(*args)
        with unittest.mock.patch.object(self.shelf, "tree", lambda *a: {"SKILL.md": "对不上"}), self.assertRaises(monitor.skills.SkillError):
            self.shelf.use("cast", "claude", self.shelf.versions("cast")[0]["id"])
        real = os.rename
        with unittest.mock.patch.object(monitor.skills.os, "rename", lambda a, b: real(a, b) if "backups" in f"{a}{b}" else (_ for _ in ()).throw(OSError("满了"))):
            with self.assertRaises(OSError):
                self.shelf.use("cast", "claude", self.shelf.versions("cast")[2]["id"])
        self.assertEqual(monitor.skills.local_files(self.target), before)

    def test_unreachable_upstream(self):
        self.sources["cast"]["url"] = str(self.home / "没有")
        self.assertIn("cast", self.shelf.check())
        self.assertEqual(self.shelf.report()["tracked"][0]["versions"], [])

    def test_usage_counts_once_per_turn(self):
        call = {"type": "tool_use", "id": "t", "name": "Skill", "input": {"skill": "mine"}}
        reply = claude_reply("")
        reply["message"] = {**reply["message"], "content": [call, call]}
        old = [claude_user("问"), reply]
        slash = claude_user("<command-name>/mine</command-name><command-args>x</command-args>", "30")
        self.claude("a", old)
        self.claude("b", [*old, slash])
        turn = codex_turn("x", "y")
        turn[2]["payload"]["arguments"] = json.dumps({"cmd": "cat ~/.codex/skills/mine/SKILL.md"})
        self.codex("c", [codex_meta("c"), *turn])
        self.antigravity("d", [
            {"type": "USER_INPUT", "created_at": f"{DAY}01:00Z", "content": "用一下"},
            {"type": "PLANNER_RESPONSE", "created_at": f"{DAY}01:01Z", "tool_calls": [{"name": "read_file", "args": {"Path": "/home/.agents/skills/mine/SKILL.md"}}]},
            {"type": "PLANNER_RESPONSE", "created_at": f"{DAY}01:02Z", "content": "好"},
        ])
        self.write(".claude/skills/mine/SKILL.md", ["---", "description: 我的", "---"])
        self.scan()
        mine, = self.library.skills()["others"]
        self.assertEqual({a: u["count"] for a, u in mine["used"].items()}, {"claude": 2, "codex": 1, "antigravity": 1})
        self.assertEqual((mine["about"], mine["places"]), ("我的", ["Claude Code"]))


class TestQuota(unittest.TestCase):
    later = 4102444800

    def codex(self, account, *used):
        names = ("primary", "secondary")
        limits = {n: {"usedPercent": u, "windowDurationMins": m, "resetsAt": self.later} for n, u, m in zip(names, used, (300, 10080))}
        return monitor.quota.read_codex({1: {"result": account}, 2: {"result": {"rateLimits": limits}}})

    def claude(self, status, *used):
        windows = {n: {"utilization": u, "resetsAt": self.later} for n, u in zip(("five_hour", "seven_day"), used)}
        event = {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": windows}}
        return monitor.quota.read_claude(status, "坏行\n" + (json.dumps(event) if used else ""))

    def test_codex(self):
        plan = {"account": {"type": "chatgpt"}, "requiresOpenaiAuth": True}
        self.assertIn("5 小时剩 93%，每周剩 97%", monitor.quota.describe(self.codex(plan, 7, 3)))
        full = self.codex(plan, 7, 90)
        self.assertFalse(full["ok"])
        self.assertRegex(monitor.quota.describe(full), "先别派.*恢复")
        self.assertEqual(self.codex({"account": {"type": "apiKey"}, "requiresOpenaiAuth": True}, 99, 99)["mode"], "api")
        self.assertEqual(self.codex({"account": None, "requiresOpenaiAuth": False})["mode"], "api")
        for answers in ({}, {1: {"result": {"account": None, "requiresOpenaiAuth": True}}}):
            found = monitor.quota.read_codex(answers)
            self.assertEqual((found["mode"], found["ok"]), ("unknown", True))

    def test_claude(self):
        plan = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"}
        self.assertIn("5 小时剩 91%，每周剩 65%", monitor.quota.describe(self.claude(plan, 0.09, 0.35)))
        self.assertFalse(self.claude(plan, 0.95, 0.35)["ok"])
        self.assertEqual(self.claude({**plan, "apiKeySource": "ANTHROPIC_API_KEY"})["mode"], "api")
        self.assertEqual(self.claude({**plan, "apiProvider": "bedrock"})["mode"], "api")
        self.assertEqual(self.claude({"loggedIn": False})["mode"], "unknown")
        self.assertTrue(self.claude(plan)["ok"])

    def test_antigravity(self):
        real_usage = (
            "Quota:\n"
            "Gemini Models          Weekly Limit Remaining     89%   2099-01-04 09:13 CST\n"
            "Gemini Models          Five Hour Limit Remaining  82%   2099-01-04 05:13 CST\n"
            "Claude and GPT models  Weekly Limit Remaining     100%\n"
            "Claude and GPT models  Five Hour Limit Remaining  100%\n"
        )
        ok = monitor.quota.read_antigravity(real_usage)
        self.assertTrue(ok["ok"])
        self.assertIn("Gemini 每周剩 89%，Gemini 5 小时剩 82%", monitor.quota.describe(ok))
        full = monitor.quota.read_antigravity("Gemini Models          Five Hour Limit Remaining  5%   2099-01-04 05:13 CST\n")
        self.assertFalse(full["ok"])
        self.assertRegex(monitor.quota.describe(full), "先别派.*恢复")
        self.assertEqual(monitor.quota.read_antigravity("Plan: Pay-As-You-Go")["mode"], "api")
        self.assertEqual(monitor.quota.read_antigravity("authentication required", returncode=1)["mode"], "unknown")
        self.assertTrue(monitor.quota.read_antigravity("")["ok"])


class TestFiles(LibraryCase):
    def test_incremental_append_and_half_written_line(self):
        path = self.claude("s", [claude_user("问"), claude_reply("答一")])
        self.scan()
        more = json.dumps(claude_user("再问", "20"), ensure_ascii=False)
        with open(path, "a", encoding="utf-8") as f:
            f.write(more[:30])
        self.assertEqual(self.scan()["claude:s"]["turns"], 1)
        with open(path, "a", encoding="utf-8") as f:
            f.write(more[30:] + "\n")
        self.assertEqual(self.scan()["claude:s"]["turns"], 2)

    def test_rewritten_and_deleted_files(self):
        path = self.claude("s", [claude_user("旧的问题比较长"), claude_reply("答")])
        self.scan()
        self.claude("s", [claude_user("新")])
        self.assertEqual(self.scan()["claude:s"]["title"], "新")
        path.unlink()
        self.assertEqual(self.scan(), {})

    def test_split_session_files_merge(self):
        self.codex("s", [codex_meta("s"), *codex_turn("一", "好")])
        self.codex("s", [codex_meta("s"), *codex_turn("二", "好", "05")], suffix="_part2")
        self.assertEqual(self.scan()["codex:s"]["turns"], 2)

    @unittest.skipUnless(shutil.which("zstd"), "需要 zstd")
    def test_compressed_and_corrupt_sessions(self):
        path = self.codex("s", [codex_meta("s"), *codex_turn("压缩过的", "好")])
        self.scan()
        subprocess.run(["zstd", "-q", "--rm", str(path)], check=True)
        self.assertEqual(self.scan()["codex:s"]["title"], "压缩过的")
        Path(f"{path}.zst").write_bytes(b"not zstd")
        self.assertEqual(self.scan(), {})
        self.assertEqual(self.library.snapshot["unreadable"], 1)


class TestHttp(LibraryCase):
    def test_versioning_and_host_check(self):
        self.claude("s", [claude_user("问"), claude_reply("答")])
        self.scan()
        handler = type("H", (monitor.Handler,), {"library": self.library})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"

        def get(path, **headers):
            with urllib.request.urlopen(urllib.request.Request(base + path, headers=headers)) as res:
                return json.loads(res.read())

        data = get("/api/sessions")
        self.assertEqual(len(data["sessions"]), 1)
        self.assertEqual(get(f"/api/sessions?v={data['version']}"), {"unchanged": True})
        detail = get("/api/session?key=claude:s")
        self.assertEqual(get(f"/api/session?key=claude:s&v={detail['version']}"), {"unchanged": True})
        flow = get("/api/flow?key=claude:s")
        self.assertEqual(get(f"/api/flow?key=claude:s&v={flow['version']}"), {"unchanged": True})
        stats = get("/api/stats?days=0")
        self.assertEqual(stats["rows"][0]["turns"], 1)
        self.assertEqual(get(f"/api/stats?days=0&v={stats['version']}"), {"unchanged": True})
        self.assertEqual(get("/api/stats?days=x")["days"], 7)
        self.assertEqual(get("/api/cleanup?days=x"), {"days": 30, "sessions": [], "worktrees": []})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            get("/api/sessions", Host="evil.example")
        self.assertEqual(caught.exception.code, 403)
        caught.exception.close()

        # 查额度会花用量：没有自定义请求头的（别的网页代发的）一律拒绝
        with unittest.mock.patch.dict(monitor.quota.CHECKS, {"claude": lambda: self.fail("不该真的去查")}):
            post = urllib.request.Request(f"{base}/api/quota?agent=claude", method="POST")
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(post)
            self.assertEqual(caught.exception.code, 403)
            caught.exception.close()

        def change(query, **headers):
            return urllib.request.urlopen(urllib.request.Request(f"{base}/api/skills?{query}", method="POST", headers=headers))

        with self.assertRaises(urllib.error.HTTPError) as caught:
            change("do=remove&skill=agent-cast&place=claude")
        self.assertEqual(caught.exception.code, 403)
        caught.exception.close()
        with change("do=remove&skill=agent-cast&place=claude", **{"X-Agent-Cast": "1"}) as res:
            self.assertIn("没装", json.loads(res.read())["errors"]["agent-cast"])


if __name__ == "__main__":
    unittest.main()
