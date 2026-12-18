# Codex 通知集成协议

## 当前约定

- Codex CLI 0.172.0+ 使用 `notify` 处理完成，`PermissionRequest` 处理审批，`PreToolUse` 处理提问。wrapper 从 SQLite 和文本日志补充上游最终失败。
- 2026-12-18 已实现同步及异步提问提醒。此前仅匹配 `request_user_input` 和 `AskUserQuestion`，会遗漏新版 Codex 的 `request_user_input_async`。现在精确匹配这三种名称，每次有效调用在工具执行前提醒一次。同步提问读取 `question` 和选项的 `label`，异步提问读取 `title` 和字符串选项。
- 2026-12-01：原 0.144.5+ 接入由 wrapper 解析提问日志。提问迁到官方 hook 后，安装器基线升至 0.172.0。参见[官方接口调研](../../research/codex-official-hooks-coverage.md)。

## 桌面管理与事件规则（2026-12-18 已实现）

桌面管理器与命令行共用仓库的 `.env`。默认渠道由 `NOTIFY_CHANNELS` 指定，每项事件规则留空或省略时继承默认值，`off` 关闭对应通知，逗号分隔的渠道列表替代默认值。可以仅为某类事件启用某个渠道。进程环境变量按同名键优先。安装器检查所有选中渠道的必填字段。

| 配置键 | 事件 |
| --- | --- |
| `NOTIFY_CHANNELS_COMPLETE` | Codex 完成、Claude Code 和 Kimi 的 Stop |
| `NOTIFY_CHANNELS_QUESTION` | Codex 提问 |
| `NOTIFY_CHANNELS_APPROVAL` | Codex 审批及 Kimi 的 permission_prompt |
| `NOTIFY_CHANNELS_FAILURE` | Codex 上游最终失败 |
| `NOTIFY_CHANNELS_KIMI` | 其余 Kimi Notification |

`notify.test_channel(env, channel)` 只投递用户明确选择的单个渠道，记录为 `test`。桌面进程不参与正常投递。[桌面管理器使用说明](../../../docs/desktop.md)包含启动、刷新和卸载方式。

## Codex 通知入口

### 1. Scope / Trigger

- 触发条件包括修改 Codex 完成通知、审批和提问 hook、SQLite 和文本日志解析、后台通知进程或用户级部署配置。通知失败不改变 Codex 行为。

### 2. Signatures

- 完成通知：`python3 notify.py '<json>'`
- 审批和提问 hook：`python3 codex-hook.py`，从 stdin 读取一个 JSON 对象。
- wrapper：`python3 codex-wrapper.py <全部原始 Codex 参数>`。
- 后台启动函数：`start_background_notification(data: dict, notify_script: Path | str | None = None) -> tuple[bool, str]`。
- hook 转换函数：`parse_permission_request(data: dict) -> dict | None` 和 `parse_question_request(data: dict) -> dict | None`。
- 日志转换函数：`parse_upstream_failure(line: str) -> dict | None`。

### 3. Contracts

事件入口和内部载荷：

| 来源 | `source` | `type` | 必要或常用字段 |
| --- | --- | --- | --- |
| Codex 原生 `notify` | `codex` | `agent-turn-complete` | `thread-id`、`turn-id`、`cwd`、`input-messages`、`last-assistant-message` |
| `PermissionRequest` | `codex-hook` | `approval-required` | `session_id`、`turn_id`、`cwd`、`tool_name`、受控命令或参数字段摘要 |
| `PreToolUse` | `codex-hook` | `question-required` | `session_id` 映射为 `thread_id`，并提取 `turn_id`、`cwd`、工具名、首题、选项标签和题数 |
| SQLite 或文本最终错误日志 | `codex-wrapper` | `upstream-response-failed` | 错误类别、HTTP 状态、重试耗尽状态、最多 300 字符脱敏摘要 |

边界约定：

- 2026-12-18 已在 Codex TUI 0.179.0 验证新会话自动命名也会触发 `agent-turn-complete`。`notify.py` 仅在 Codex 完成事件的 `input-messages`（兼容 `input_messages`）只有一条文本且以[官方自动命名指令](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/tui/src/app/thread_title.rs#L428-L481)及其 `User prompt:` 分隔符开头时静默退出，不投递、不写投递日志。指令只允许标题长度数字变化，未知模板、手动重命名建议和普通任务照常处理。
- `codex-hook.py` 不返回审批决定、不输出 stdout，并始终以 0 退出；原有审批提示由 Codex 继续处理。
- `tool_input.description` 是可选字段；MCP `tool_input` 只发送参数名摘要，不发送完整参数值。
- `notify.py` 仍可接收旧 wrapper 已启动的 `question-required` 通知进程提供的载荷。
- `stream disconnected - retrying...` 等中间重试不通知，只有 `Turn error:` 进入最终失败转换。
- 后台通知使用参数列表、空设备和独立会话启动，不等待 webhook/SMTP。
- wrapper 在启动 Codex 前记录文本偏移和 SQLite 最大行号，启动成功后增量读取，退出前再检查一次。默认读取 `log_dir` 的 `codex-tui.log` 和同目录的 `logs_2.sqlite`。后者只读查询 `logs` 表中 `codex_core::session::turn` 的最终错误。两个来源均不可用 30 秒后提示一次。
- 兼容 `turn.id`、`turn_id`、`sub_id` 和 `thread.id`、`thread_id`。同一用户最近 256 个失败键的摘要存放在状态目录的 `failures.json`，缺少标识时按错误摘要和 10 秒时间段去重。
- `NOTIFY_CHANNELS=sound,feishu` 同时启用本机音效和飞书。各渠道并行独立投递。Linux 优先用 `pw-play`，失败时尝试 `paplay`，从 freedesktop 或 Yaru 的 stereo 目录读取 OGA 文件。完成、提问、审批、失败分别使用 `complete`、`message`、`bell`、`dialog-error`。
- 通知服务的临时网络错误、HTTP 408/429/5xx、支持的限流码及 SMTP 4xx 最多额外重试两次，分别等待 1 秒和 2 秒。上游模型的中间重试始终静默。
- `${XDG_STATE_HOME:-$HOME/.local/state}/ai-task-notify/delivery.jsonl` 权限为 0600，记录时间、事件、渠道、成功状态、尝试次数、错误类别或数字码及随机生成的 `notification_id`。同次调度的所有渠道共用这个标识，旧日志没有标识时逐条显示。下一条将超过 1 MiB 时清空旧记录。日志只能证明通知脚本执行到投递阶段，不能证明用户已听见或已读。
- 配置覆盖项包括 `CODEX_WRAPPER_REAL_CODEX`、`CODEX_WRAPPER_LOG_PATH` 和 `CODEX_WRAPPER_NOTIFY_SCRIPT`，最后一项适用于提问与最终失败通知。
- 用户级配置需要 `log_dir`；用户级 hook 放在 `~/.codex/hooks.json`，修改后由用户在 `/hooks` 信任。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| hook stdin 不是合法 JSON | stderr 输出一次诊断，退出 0，不启动通知 |
| hook 事件或工具不匹配，或缺少有效首题 | 静默退出 0 |
| 可选描述缺失或 MCP 参数形状不同 | 使用安全默认值或参数名摘要，仍退出 0 |
| 后台进程启动失败 | 调用方 stderr 诊断，不改变 hook 或真实 Codex 退出码 |
| Codex 启动后日志持续缺失 30 秒 | wrapper 提示显式配置 `log_dir`，每个 wrapper 实例只提示一次 |
| 日志读取失败 | 按时间节流诊断，继续轮询 |
| 最终错误标记无法解析 | 一次性兼容性警告，继续 Codex |
| 中间流重试 | 忽略，不发送通知 |
| `Turn error:` 最终失败 | 分类、提取状态、脱敏、按线程和轮次跨进程有界去重后通知 |

### 5. Good / Base / Bad Cases

- Good：`PermissionRequest` 的 Bash 输入带 `command` 和 `description`，hook 只发送截断摘要并立即返回。
- Base：MCP 审批只有任意 JSON 参数，hook 仅发送 `参数字段: path, mode`，不暴露值。
- Good：提问 hook 只把首题和选项标签交给通知脚本，重复发起同一个问题时再次提醒。
- Base：最终错误没有线程、轮次或 HTTP 状态，使用 `N/A` 和 `upstream-error`，仍发送安全摘要。
- Bad：把完整 `tool_input`、响应体、请求头或带查询参数 URL 放进通知。
- 项目配置同步 handler，由适配器启动独立通知进程，避免投递受 Codex 会话退出影响。

### 6. Tests Required

- `test_codex_hook.py`：审批摘要、三种提问工具名、无效载荷、重复提问、脚本覆盖及启动失败时的退出行为。
- `test_codex_wrapper.py`：忽略提问日志和中间重试、错误分类、HTTP 状态、双日志源、跨窗口去重、轮换和退出前读取。
- `test_notify.py`：完成/审批/提问/失败格式、Bearer/API key/URL 查询参数/长密钥脱敏、后台进程启动参数、声音回退、渠道并发、重试及私有日志。
- 核心测试命令：`python3 -m unittest test_setup_config.py test_codex_wrapper.py test_notify.py test_codex_hook.py`。
- 断言重点：测试不得访问真实 webhook、SMTP、用户日志或真实 Codex 会话；已知事件格式不得包含原始 JSON 块。

### 7. Wrong vs Correct

#### Wrong

```python
# 审批继续依赖不稳定的 TUI 文本，并同步等待通知网络请求。
approval = parse_exec_command_log(line)
subprocess.run(["python3", "notify.py", json.dumps(approval)])
```

#### Correct

```python
# 审批使用结构化 hook，日志只补充最终失败。
event = parse_permission_request(hook_json)
ok, error = start_background_notification(event, notify_script)
```

正确实现降低日志格式升级导致的静默失效，并保证通知通道故障不会阻断 Codex。
