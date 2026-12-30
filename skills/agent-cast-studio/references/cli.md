# 命令速查

长任务写进临时文件，从标准输入传入，避免转义问题。
派单和续接命令一律用你所在工具的后台方式运行（Claude Code 是 Bash 的 `run_in_background`），不论长短，也不和验收、提交等前台命令写在同一条里。等完成通知，不要用 `sleep` 循环在前台等。工具没有完成通知时，隔一会儿做一次立即返回的检查。
只读环境不允许重定向时，把短任务正文作为一个安全引用的参数传入，直接读标准输出。逐条运行额度检查、派单和验证命令，避免组合命令被整体拒绝。不要把未经转义的用户输入拼接到 shell 命令中。
你自己在沙箱里时，下面的命令要申请到沙箱外执行，否则会被拦住，或者对方的会话记录存不下来。

## 你的会话 ID

- Claude Code：`$CLAUDE_CODE_SESSION_ID`
- Codex：`$CODEX_THREAD_ID`
- Antigravity：`$ANTIGRAVITY_CONVERSATION_ID`

来源行里要写展开后的实际值，不要写变量名。

## 运行中改向

用户在主会话里随时可以说话，用的是你所在应用的原生能力。要改变已派出的会话，看它是怎么启动的：

- **应用里的会话**：应用提供了发消息、停止会话的工具就直接用。没有的话，请用户在那个会话里说。
- **命令行派出的会话**（下面这些命令）：停掉进程，确认停下，再用各家的续接命令带上新要求。

```bash
kill -INT <进程 ID>
kill -0 <进程 ID>
```

- 派单时放后台并记下进程 ID。第二条命令报“进程不存在”才算确认停下，可能要等几秒。只停自己派出的进程。
- 会话 ID 要在停止前拿到：Codex 从 `thread.started` 读；Claude Code 派单时用 `--session-id <UUID>` 自己指定，因为它的 JSON 要到结束才输出。
- 停下后先看工作区留下了什么。续接时说明哪些作废、哪些保留。

## Codex

```bash
codex exec --json -C <目录> -s workspace-write -o <回复文件> - < <任务文件>
codex exec resume <会话 ID> --json -c 'sandbox_mode="workspace-write"' -o <回复文件> - < <任务文件>
```

- 会话 ID 在输出里 `thread.started` 那行的 `thread_id`。
- 只读任务把 `workspace-write` 换成 `read-only`。
- 短任务可以用 `codex exec --json -C <目录> -s read-only "<任务正文>"`，续接用 `codex exec resume <会话 ID> --json -c 'sandbox_mode="read-only"' "<任务正文>"`。正文仍带来源行和标题，按单个参数传递，回复从 JSON 事件里读取。
- 续接会沿用原目录，但不沿用写权限，所以每次都要带 `sandbox_mode`。
- 不要用 `codex queue` 给运行中的 `codex exec` 插话：消息要等当前这轮结束才送达，而 `exec` 随即退出，新一轮会被中断，命令却照样返回成功（0.180.0-alpha.5.1 实测）。
- `workspace-write` 下无法在 git worktree 里提交，因为 Git 数据在主仓库目录。让对方只改文件，验收后由你提交。
- 报“模型不支持”，多半是 PATH 里的版本太旧。macOS 可改用 ChatGPT 应用自带的：
  `/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex`

## Claude Code

```bash
BOX='{"sandbox":{"enabled":true,"autoAllowBashIfSandboxed":true}}'
claude -p --output-format json --permission-mode acceptEdits --settings "$BOX" --session-id <UUID> < <任务文件>
claude -p --output-format json --permission-mode acceptEdits --settings "$BOX" --resume <会话 ID> < <任务文件>
```

- `--settings` 让对方能在沙箱里运行命令自测；不带的话只能改文件，验证命令会被拒绝。
- 在目标目录里运行；只读任务把 `acceptEdits` 换成 `plan`，并去掉 `--settings`。
- 要指定模型时写完整 ID：`plan` 模式下用 `haiku` 这类简称，实际可能跑成别的模型。
- 返回 JSON 的 `session_id` 是会话 ID，`result` 是回复。
- 停止后用 `--resume` 续接同一个会话 ID，之前的进度还在（2.1.308 实测）。
- 报 `Not logged in`，请用户自己运行 `claude auth login`。桌面应用的登录不会带给命令行。

## Antigravity

```bash
agy -p "$(cat <任务文件>)" --output-format json --mode accept-edits --sandbox
agy -p "$(cat <任务文件>)" --output-format json --mode accept-edits --sandbox --conversation <会话 ID>
```

- 在目标目录里运行；只读任务把 `accept-edits` 换成 `plan`，并可去掉 `--sandbox`（需要读额外目录时加 `--add-dir <目录>`）。
- 返回 JSON 的 `conversation_id` 是会话 ID，`response` 是回复，`status` 为 `SUCCESS` 表示成功；可用 `--print-timeout 15m` 设超时。
- `accept-edits` 允许改工作区文件，但非交互模式下需要审批的命令会被软拒绝；需在 `~/.gemini/antigravity-cli/settings.json` 里预设 `permissions.allow`，或改用 `--mode auto --sandbox`（仅完全受信任环境才用 `--dangerously-skip-permissions`）。
- 停止后用 `--conversation` 续接，这一做法尚未实测。会话 ID 要到结束才返回，提前停止时可能拿不到，拿不到就新开会话重派。
- 指定模型先用 `agy models` 查 slug，再加 `--model <slug>`（可选 `--effort <level>`）。
- 报 `authentication required`，请用户先交互式运行一次 `agy` 完成登录。
- 如果本机只装了桌面端没有 `agy` 命令，在 Antigravity 终端内可通过 `ANTIGRAVITY_LS_ADDRESS` 与 `ANTIGRAVITY_CSRF_TOKEN` 调用本地 `ConversationService`（`CreateConversation` / `GetConversation`）。
