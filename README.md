# Agent Cast Studio

**继续使用你喜欢的 AI 编程工具，让它指挥其他 AI 一起工作。**

简体中文 · [English](README.en.md) · [一句话安装](#一句话安装) · [下载 Skill](https://github.com/JustJinDev/agent-cast-studio/releases/latest/download/agent-cast-studio.zip)

Agent Cast Studio 是一个可以装进 **Claude Code、Codex 或 Antigravity** 的 Skill。无需更换客户端、迁移会话或学习新的开发环境。

你可以在 Codex 里请 Claude Code 设计方案，也可以在 Claude Code 里把实现交给 Codex。**你在哪个工具里发起协作，哪个工具就是主控。** 它负责拆分任务、协调进度、检查结果，最后在原来的对话里向你交付。

想知道后台发生了什么？打开本地监控台，就能看到任务派给了谁、执行到了哪一步、哪些结果已经验收。平时关着也不影响协作。

[![监控台沟通图，Claude Code 派给 Codex 审查包邮条件，续接测试并验收](docs/assets/dashboard.png)](docs/assets/collaboration.gif)

<details>
<summary>播放 30 秒演示 · 从派发任务、续接会话到验收结果</summary>

![Claude Code 发起审查，Codex 找到边界错误，续接补充三个用例，Claude Code 验收](docs/assets/collaboration.gif)

监控台使用示例日志回放协作过程。点击「看过程」可以查看 Codex 检查了哪个文件。

</details>

## 一句话安装

把下面这段话复制到 **Codex、Claude Code 或 Antigravity**。只需在负责派单的工具里安装。无需手动克隆仓库、启动监控台或点击「安装」。

```text
帮我从 https://github.com/JustJinDev/agent-cast-studio 安装 agent-cast-studio 到当前工具的用户级 Skills 目录。只安装 skills/agent-cast-studio 整个目录，已有同名安装先问我。装好后检查 SKILL.md、references、scripts、assets 和 Python 3.10+，告诉我安装路径和如何启用。
```

安装后新开会话。派给其他工具前，请先在本机安装并登录对方的命令行工具（`codex`、`claude` 或 `agy`）。监控台和额度脚本仅需 Python 3.10+，无需安装第三方 Python 包。

<details>
<summary>也可以用命令行安装</summary>

有 Node.js 和 Git 时，运行以下命令并选择要安装到的工具。

```bash
npx skills add https://github.com/JustJinDev/agent-cast-studio --skill agent-cast-studio -g
```

也可以[下载发布包](https://github.com/JustJinDev/agent-cast-studio/releases/latest/download/agent-cast-studio.zip)，解压后把 `agent-cast-studio` 整个文件夹复制到当前工具的用户级 Skills 目录。确认目录结构为 `agent-cast-studio/SKILL.md`，避免多套一层。

早期用户请先备份并停用旧版 `agent-cast-pro`，以免两个 Skill 同时触发。卡兹克的 `agent-cast` 是独立项目。

</details>

## 第一次协作

在 Claude Code 里讨论好需求后，直接说：

```text
按刚才定下的方案，你来拆分任务，把实现交给 Codex。每一步完成后，你检查改动、运行测试。有问题就回到同一个 Codex 会话让它修正。最后告诉我做了什么、验证了什么、还有哪些问题需要我决定。
```

也可以从 Codex 发起。想先试试只读协作，就在有未提交改动的项目里对 Codex 说：

```text
请让 Claude Code 只读审查当前改动，找出最可能导致回归的问题，给出文件位置和复现步骤。你负责核实并验收。双方都不要改文件。
```

接下来可以直接追问：

```text
继续刚才的 Claude Code 会话，让它给出三个边界测试用例，包括预期结果。你核对后验收，不改文件。
```

拿不准方案时，也可以请另一个 AI 独立判断：

```text
这个方案我还有些不确定，你找 Claude Code 独立分析一下，看看有没有更好的方案。你们意见不同的话，结合项目实际情况自己判断，最后告诉我结论。
```

协作沿用各工具自己的会话、权限和计费方式。**派给 Claude Code 前的额度检查**和监控台里的 Claude「重查」都可能发出一次真实的 Haiku 请求，消耗额度。Antigravity 的实际派单流程仍待端到端验证。

## 本地监控台

随时说「帮我打开 Agent Cast Studio 监控台」，或在已安装的 Skill 目录下运行：

```bash
python3 scripts/monitor.py
```

默认打开 [http://127.0.0.1:18765](http://127.0.0.1:18765)。端口被占用时可用 `PORT=18766 python3 scripts/monitor.py`。从源码仓库根目录启动可用 `./bin/agent-cast-monitor`。

- **协作** 按时间展示派单、答复和验收。点「看过程」查看执行细节。要续接会话，可复制继续命令到终端执行。
- **统计** 按模型汇总主控与执行方的 Token 用量、失败和验收情况，不估算金额。
- **Skills** 查看安装位置和使用次数。点击「检查更新」后，可为其他工具安装、切换版本或停用。切换前的版本保存在 `~/.local/share/agent-cast/skills/backups/`。变更后需新开会话。
- **清理** 列出旧会话和遗留 Git 工作树，供你检查并自行执行清理命令。

监控台只监听本机，读取各工具的原生会话日志。页面可能包含项目路径、对话和工具输出，请勿直接对外开放，分享截图前请脱敏。读取 Codex 压缩的旧日志还需要 `zstd`。

## 设计与致谢

感谢卡兹克的 [agent-cast](https://github.com/KKKKhazix/khazix-skills/tree/main/agent-cast) 提供跨工具派单的灵感。Agent Cast Studio 由 JustJinDev 独立维护，围绕原会话续接、返工验收、额度检查和本地可视化展开。

查看 [Skill 定义](skills/agent-cast-studio/SKILL.md)、[命令速查](skills/agent-cast-studio/references/cli.md)、[协议设计](docs/protocol-design.md) 和 [多 Agent 协作调度需求](docs/orchestration-requirements.md)。

## 许可证

本项目采用 [MIT 许可证](LICENSE)，由 JustJinDev 维护。上游 [khazix-skills](https://github.com/KKKKhazix/khazix-skills/blob/main/LICENSE) 也采用 MIT 许可证，随附的许可文件保留了原作者的版权声明。
