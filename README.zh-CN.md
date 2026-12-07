# codex2agy（中文说明）

[![LINUX DO](https://img.shields.io/badge/LINUX_DO-社区认可-1f883d?style=flat-square)](https://linux.do/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg?style=flat-square)](./LICENSE)

[English README](./README.md)

**跨平台（`macOS` / `Windows` / `Linux`）的 OpenAI Codex Desktop → Google Antigravity Desktop 全量工作区迁移工具。**

支持零外部依赖（纯 Python 3.11+ 标准库）、幂等防重、自动快照备份与秒级回滚，一次性迁移四大核心资产：

1. **侧边栏项目与多根目录工作区**：读取 `state_5.sqlite`，自动处理 Windows `\\?\` 前缀、NTFS 目录软链以及 macOS `/private` 软链，生成 `~/.gemini/config/projects/<uuid>.json`。
2. **完整历史对话及项目归属**：原生解析 `thread_history_1.sqlite` 与跨文件 `history_base` 分页 JSONL，生成桌面端兼容的 `conversations/<uuid>.db`，同步更新 `conversation_summaries.db`（含 FTS 搜索索引）与 `agyhub_summaries_proto.pb`，并将对话直接挂到对应项目下。
3. **定时任务（Automations）**：自动识别 macOS / Windows 本机 IANA 时区，将 `RRULE` 转换为 `CRON_TZ=<时区> <cron>` 格式的 `sidecar.json`（保留 `--reuse-conversation` 续聊模式）。
4. **全局配置插件包**：将 `config.toml` 中的非内置 MCP 服务器、`~/.codex/skills/*`、`prompts/*` 与 `AGENTS.md` 打包为单一可随时开关或卸载的插件 `~/.gemini/config/plugins/<name>/`。

---

## 安全四步迁移流程（macOS & Windows 通用）

```bash
# 1. 只读全盘扫描盘点（不改任何文件）
codex2agy scan

# 2. 迁移项目、定时任务与全局配置插件（无需关闭 Antigravity 桌面端）
codex2agy migrate-config --plugin-name migrated-settings

# 3. 退出 Antigravity 桌面端（macOS 按 Cmd+Q / Windows 完全退出窗口），先试迁 1 条对话
codex2agy migrate-sessions --pilot <CODEX_THREAD_ID>

# 打开 Antigravity 验证左侧项目下显示正常、可继续追问后，再次退出并批量迁入全部对话：
codex2agy migrate-sessions --all

# 如需一键回滚到迁移前状态（需先退出 Antigravity）：
codex2agy backups
codex2agy rollback <SNAPSHOT_ID>
```

---

## 跨机器迁移（例如 Windows ↔ Mac Studio）

如果换电脑的同时换了操作系统，可通过 `--codex-home` 指定拷过来的 `.codex` 备份，并用 `--path-map` 批量替换项目根目录前缀：

```bash
codex2agy migrate-config \
  --codex-home ./win-codex-backup \
  --path-map 'D:\Codex\Projects=/Users/alice/Projects' \
  --path-map 'C:\Users\alice\Desktop=/Users/alice/Desktop'
```

---

## 开源协议与致谢

MIT License。`agy_sessions.py` 中的净室 Protobuf 编解码实现改编自 [`xhluca/session-migrate`](https://github.com/xhluca/session-migrate)（MIT 协议），并针对 macOS 与 Windows 版 Antigravity Desktop 做了桌面端协议与多项目适配。

社区交流与友链：[LINUX DO](https://linux.do/) — 真诚、友善、团结、专业，共建你我引以为荣之社区。
