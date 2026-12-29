# 设计说明

## 原则

- **复用原生应用**：会话、历史、目标、权限都归 Claude Code、Codex、Antigravity 自己管，本项目不另建任务系统。
- **任何一方都能当主控**：可以跨家派单，也可以派给同一家的新会话。
- **不打扰日常使用**：只有用户明确要求派单时，Skill 才介入。

## 仅有的三行约定

派单前两行写明来源和标题：

```text
来自: <claude|codex|antigravity>/<主控会话 ID>
标题: <一句话概括这次子任务>
```

它会原样留在执行方自己的会话日志里，因此不需要台账，也能准确还原“谁派了谁”。
主控收尾时，给每个派出的会话写一行验收，它留在主控自己的日志里，写多次以最后一次为准：

```text
验收: codex/<会话 ID> 通过，一句话原因      （或 返工、放弃）
```

除此之外没有单号、轮次或状态字段，双方用自然语言沟通，用原生续接保持上下文。

同一家自带的子会话（例如 Codex 的 `parent_thread_id`）直接读取原生记录。

## 额度

`scripts/quota.py codex|claude|antigravity` 在派单前判断对方还有没有额度：订阅的任一窗口用到 90% 就先不派；按量计费或查不到时照常派。

- Codex：问它自带的本地服务（`codex app-server`），不消耗额度。
- Claude Code：没有查询命令，用 Haiku 发一句短请求，从返回里读额度，不保存会话。
- Antigravity：调用 `agy -p /usage`（由 CLI 本地响应，不走模型推理）；未装 `agy` 或解析不到窗口时照常派。

上次结果存在 `~/.cache/agent-cast/quota.json`，供监控台显示。脚本不读取任何凭据。

## 监控台

只读原生日志，不改会话。只有用户点了按钮才会做的事有三件：重查 Claude 额度、检查 Skills 更新、切换或停用 Skill。父子关系只认三种依据：

1. 派单第一行的来源。
2. 原生记录：Codex 的 `parent_thread_id`、Claude Code 的 `subagents` 目录。
3. 没有来源行的 Antigravity 旧派单，按时间和目录推测，界面上标“推测”。

| 数据 | 位置 |
|---|---|
| Codex | `~/.codex/sessions/`，包括压缩过的 `.jsonl.zst`（需要 `zstd` 命令或 Python 3.14） |
| Claude Code | `~/.claude/projects/` |
| Antigravity | `~/.gemini/antigravity/brain/`（桌面端）与 `~/.gemini/antigravity-cli/brain/`（命令行） |

状态只描述日志里看得到的事实：“已答复”不等于任务做对了，验收仍由主控负责。
超过 10 分钟没有写入的未结束会话显示为“久未更新”，因为日志无法区分它是卡住、退出还是在跑很长的命令。

### Token 统计

用量 = 新输入 + 输出，缓存单独列；不换算金额。每次模型请求只计一次：

- Claude Code 按消息 ID 去重，分叉或回退的会话会抄一份历史，重复的部分归最早的会话。
- Codex 的累计值会中途清零，所以累加每次请求自己的用量，不用最终累计值。
- Codex 自带的审批检查算在它服务的会话头上。

### 清理

只查看并给命令，监控台自己不归档、不删除。

- Codex 归档后会把日志移出 `sessions/`，扫得到的就是没归档的，用 `codex archive` 归档。
- Claude 桌面应用的归档标记在它自己的会话记录里，没有归档命令，只能在应用里操作或让应用里的 Claude 代做。
- 工作树从各会话用过的目录找起。有未提交改动、有不属于任何分支的提交、上了锁的，都不给删除命令；会被一起删掉的忽略文件会列出来。

### Skills

- 版本就是上游仓库里改动过这个 Skill 的每次提交，按文件内容和本机的比对，不另设版本号。本机改过的会标出最接近的版本和差几个文件。
- `agent-cast` 的上游是卡兹克的 GitHub 仓库。`agent-cast-studio` 从仓库里运行时以本地 Git 提交为准，独立安装后从 [JustJinDev/agent-cast-studio](https://github.com/JustJinDev/agent-cast-studio) 检查更新。
- 切换时先备好新版本并核对内容，再把现有的移到备份，中途失败会放回去。软链只移动链接本身，不碰它指向的目录。
- 使用次数从会话日志里数。Codex 和 Antigravity 没有专门记录，读过 `SKILL.md` 就算一次。
