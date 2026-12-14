# Wrapper 会话管理

## Goal

为 `codex-wrapper.py` 增加管理当前运行中 Codex 会话的能力：列出会话，并支持全部关闭或选择关闭指定会话。

## Confirmed facts

- 当前 wrapper 负责启动真实 `codex`、透传参数和退出码，并监听 TUI 日志。
- 当前代码没有跨 wrapper 进程的会话注册表、管理子命令或会话终止逻辑。
- wrapper 的运行约定要求不改变真实 Codex 的参数、环境和退出码；测试不得访问真实 Codex 会话。

## Requirements

- 只管理本项目 wrapper 启动并登记的 Codex 进程。
- 管理入口使用 `codex session` 命令族，不改变普通 `codex <原始参数>` 的透明转发。
- `codex session` 列出当前由 wrapper 登记且仍存活的会话；`codex session close` 进入交互式编号多选；`codex session close --all` 关闭全部；`codex session close <id>` 定向关闭；关闭命令支持 `--yes` 跳过确认。
- 会话由 wrapper 生成短 ID，登记 PID、启动时间、工作目录和命令摘要；状态文件位于 `${XDG_STATE_HOME:-$HOME/.local/state}/ai-task-notify/sessions.json`，目录权限 `0700`、文件权限 `0600`。
- 关闭先发送 `SIGTERM`，等待最多 3 秒，对仍存活的目标发送 `SIGKILL`；失效会话自动清理并不阻断其他目标。
- 为管理能力补充隔离单元测试和使用文档，不访问真实 Codex 会话或通知渠道。

## Out of scope

- 不扫描并终止未被 wrapper 登记的任意 Codex 进程。
- 不改变通知渠道和现有日志事件协议。

## Acceptance Criteria

- [ ] 用户可以查看当前由 wrapper 管理的运行会话及稳定标识。
- [ ] 用户可以确认后关闭全部当前会话。
- [ ] 用户可以选择一个或多个会话并关闭，未选择的会话保持运行。
- [ ] 用户可以通过会话 ID 非交互关闭指定会话。
- [ ] 已结束、失效或不存在的会话不会导致管理命令整体失败。
- [ ] 原有 `codex-wrapper.py <参数>` 透明透传行为和退出码保持不变。
- [ ] 新增测试不访问真实 Codex 会话或通知渠道。

## Key decisions

- 管理入口：`codex session`。
- 状态存储：XDG state 下的受限权限 JSON 文件。
- 终止语义：确认后 `SIGTERM` + 3 秒等待 + 必要时 `SIGKILL`。
