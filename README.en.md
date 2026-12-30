# Agent Cast Studio

**Keep your favorite AI. Let it lead the others.**

[简体中文](README.md) · English · [Install with one prompt](#install-with-one-prompt) · [Download the Skill](https://github.com/JustJinDev/agent-cast-studio/releases/latest/download/agent-cast-studio.zip)

Agent Cast Studio is a Skill for **Claude Code, Codex, and Antigravity**. Keep your current client, conversations, and development environment.

Ask Codex to bring in Claude Code to design a solution, or ask Claude Code to delegate implementation to Codex. **The agent you start with takes the lead.** It breaks down the work, coordinates the other agents, verifies their results, and delivers the outcome in your original conversation.

Open the local dashboard whenever you want to see who’s working on what, how far they’ve got, and which results the lead has verified. Work continues with the dashboard closed.

[![Claude Code and Codex review a shipping rule in the local dashboard](docs/assets/dashboard.png)](docs/assets/collaboration.gif)

<details>
<summary>Watch the 30-second demo · Delegate a task, resume the session, and verify the result</summary>

![The lead requests a review, resumes the same session for test cases, and verifies the result](docs/assets/collaboration.gif)

The dashboard replays example logs. Codex spots a strict greater-than comparison, then checks orders just below, at, and above $100. The dashboard UI is in Chinese.

</details>

## Install with one prompt

Paste this into **Claude Code, Codex, or Antigravity**. Only the tool that initiates the handoff needs the Skill.

```text
Install agent-cast-studio from https://github.com/JustJinDev/agent-cast-studio in this tool's user-level skills directory. Install only the complete skills/agent-cast-studio folder. Ask before replacing an existing installation. Verify SKILL.md, references, scripts, assets and Python 3.10+, then tell me where you installed it and how to activate it.
```

Start a new session after installation. Install and sign in to the receiving CLI (`codex`, `claude`, or `agy`) on the same machine. The dashboard and quota scripts use Python 3.10+ with no third-party Python dependencies.

<details>
<summary>Install from the terminal or a ZIP file</summary>

With Git and Node.js installed, run the following and select your tools.

```bash
npx skills add https://github.com/JustJinDev/agent-cast-studio --skill agent-cast-studio -g
```

Alternatively, [download the release ZIP](https://github.com/JustJinDev/agent-cast-studio/releases/latest/download/agent-cast-studio.zip). Extract the folder into your tool's user-level skills directory. Check that the file is at `agent-cast-studio/SKILL.md` without an extra directory level.

If you used the early `agent-cast-pro` build, back it up and disable it to avoid duplicate triggers. The original `agent-cast` is a separate project.

</details>

## Your first collaboration

Once you and Claude Code have agreed on a plan, try this:

```text
Break our plan into tasks and delegate implementation to Codex. After each step, inspect the changes and run the tests. If anything needs fixing, follow up in the same Codex session. When you're done, tell me what changed, what you verified, and which decisions still need my input.
```

Codex can lead, too. To try a read-only task first, open a project with uncommitted changes and ask Codex:

```text
Ask Claude Code for a read-only review of my changes. Identify the most likely regression, cite the file and show how to reproduce it. Verify the finding yourself and give me a verdict. Neither of you should edit files.
```

Then follow up in the same conversation:

```text
Resume the same Claude Code session. Ask for three boundary tests and their expected results. Verify the answer without editing files.
```

Not sure about a plan? Ask for an independent opinion:

```text
I'm not sure about this plan. Ask Claude Code to analyze it independently and see if there's a better option. If you disagree, decide based on what fits this project, then tell me your conclusion.
```

Each CLI uses its own permissions, account and billing. A Claude Code quota check before dispatch or a manual refresh in the dashboard may send a real Haiku request and consume quota. Antigravity dispatch still needs end-to-end validation.

## Local dashboard

Ask your tool to open Agent Cast Studio, or run this from the installed Skill folder:

```bash
python3 scripts/monitor.py
```

Visit [127.0.0.1:18765](http://127.0.0.1:18765). If the port is busy, try `PORT=18766 python3 scripts/monitor.py`. From a source checkout, run `./bin/agent-cast-monitor`.

- **协作 (Collaboration)** shows handoffs, replies and verdicts. Select **看过程** to inspect individual steps. Copy the resume command to continue in your terminal.
- **统计 (Statistics)** breaks down token usage by model and role and tracks failures and verdicts. It does not estimate costs.
- **Skills** lists installations and usage. Check for updates, install for another tool, switch versions or disable a Skill. Backups live under `~/.local/share/agent-cast/skills/backups/`. Start a new session after switching.
- **清理 (Cleanup)** suggests commands for old sessions and leftover Git worktrees. Review and run them yourself.

The dashboard listens on loopback and reads local session logs. The UI can expose paths, conversations and tool output. Keep it private and redact screenshots before sharing. Older compressed Codex logs require `zstd`.

## Credits and license

Thanks to 数字生命卡兹克 for [agent-cast](https://github.com/KKKKhazix/khazix-skills/tree/main/agent-cast), which inspired cross-tool delegation. JustJinDev independently maintains Agent Cast Studio. The [MIT license](LICENSE) retains the [upstream copyright notice](https://github.com/KKKKhazix/khazix-skills/blob/main/LICENSE).

See the [Skill](skills/agent-cast-studio/SKILL.md), [CLI reference](skills/agent-cast-studio/references/cli.md), [protocol design](docs/protocol-design.md), and [multi-agent orchestration requirements](docs/orchestration-requirements.md) in Chinese.
