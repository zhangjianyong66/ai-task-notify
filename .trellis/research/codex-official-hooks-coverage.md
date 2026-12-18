# Codex CLI 官方 hooks 和通知的覆盖范围

2026-12-18 补充核对了本机 0.178.0。[异步提问 handler](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/core/src/tools/handlers/request_user_input_async.rs) 使用 `title` 和字符串选项。[函数工具 hook](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/core/src/tools/registry.rs) 在执行前提供参数。实测该版本的最终错误可仅出现在 SQLite 日志，项目已按[现行集成协议](../spec/project/codex-notification-integration.md)兼容两种来源。以下为旧版调研。

截至 2026-12-01，GitHub 最新稳定版、npm `latest` 与本机 `codex --version` 均为 **0.172.0**。最新可见预发布为 **0.174.0-alpha.14**。本机的 `~/.local/bin/codex` 是会调用项目 wrapper 的启动脚本。下文以稳定版源码、官方测试和当前文档为依据，并用预发布标签复核相关接口。 [稳定版发布说明](https://github.com/openai/codex/releases/tag/rust-v0.172.0) · [npm latest](https://registry.npmjs.org/@openai%2fcodex/latest) · [预发布说明](https://github.com/openai/codex/releases/tag/rust-v0.174.0-alpha.14)

## 覆盖情况

| 项目现有能力 | 0.172.0 的官方入口 | 覆盖结论 |
| --- | --- | --- |
| 完成通知 | `notify` | 已覆盖。传给外部进程的 JSON 包含输入和最后回复。[`notify` 实现](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/hooks/src/legacy_notify.rs#L13-L68) |
| 审批通知 | `PermissionRequest` | 已覆盖。Codex 准备发起符合条件的审批时提供结构化参数。[审批 hook 文档](https://learn.chatgpt.com/docs/hooks#permissionrequest) |
| 提问通知 | `PreToolUse` 匹配 `^request_user_input$` | 可覆盖项目对该工具调用的检测。应用服务器的 `item/tool/requestUserInput` 能标识实际发出的问题。[工具 hook 实现](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/src/tools/registry.rs#L1174-L1194) · [提问事件实现](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/app-server/src/bespoke_event_handling.rs#L875-L909) |
| 上游最终失败通知 | `PostModelRequest`，或应用服务器的 `error` | CLI hook 可看到每次失败尝试。应用服务器提供 `willRetry`，可用于保留只通知最终失败的语义。[模型请求 hook 文档](https://learn.chatgpt.com/docs/hooks#premodelrequest-and-postmodelrequest) · [应用服务器错误协议](https://learn.chatgpt.com/docs/app-server#errors) |
| 企业微信、飞书、钉钉和邮件 | `notify` 和 command hook 调用外部进程 | 从 Codex 取得事件后，四种渠道仍由项目脚本投递。TUI 内置通知发给终端。[配置说明](https://learn.chatgpt.com/docs/config-file/config-advanced#notify-vs-tuinotifications) · [项目投递实现](../../notify.py#L116) |

调研时，wrapper 通过 TUI 日志检测提问工具调用和 `Turn error:`。提问后续已迁到 `PreToolUse`。wrapper 继续处理最终失败，以及运行会话的登记、查找和关闭。 [现行集成契约](../spec/project/codex-notification-integration.md) · [历史设计](archive/2026-07/07-17-codex-hooks-notify/design.md) · [会话管理](../../README.md#管理运行会话)

## 完成通知与审批

- `notify` 的外部命令只收到 `agent-turn-complete`。Codex 把 JSON 追加为最后一个命令行参数，启动子进程后继续执行。字段包括 `thread-id`、`turn-id`、`cwd`、`input-messages`、`last-assistant-message` 和可选的 `client`。[`notify` 源码及载荷测试](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/hooks/src/legacy_notify.rs#L13-L119)
- `Stop` 在 Codex 准备结束轮次时运行。它从标准输入接收 JSON，含 `turn_id`、`stop_hook_active` 和 `last_assistant_message`。同步 handler 可用 `decision: "block"` 让 Codex 继续当前轮次。正常完成路径先运行 `Stop`，再调用 `notify`。同时用两者发送完成通知会重复，而让 `Stop` 续跑时，在该 hook 内发送也可能过早。 [Stop 文档](https://learn.chatgpt.com/docs/hooks#stop) · [正常完成顺序](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/src/session/turn.rs#L852-L909)
- `PermissionRequest` 在 Codex 准备询问审批时运行，提供 `tool_name`、`tool_input` 和可选的审批描述。通知 handler 可以不提交审批决定，Codex 继续处理正常审批流程。普通用户配置的新建或改动 hook 需要在 `/hooks` 中信任。 [审批 hook 文档](https://learn.chatgpt.com/docs/hooks#permissionrequest) · [hook 信任流程](https://learn.chatgpt.com/docs/hooks#review-and-trust-hooks) · [项目适配器](../../codex-hook.py#L30)
- `async: true` 的行为取决于版本。0.144.5 会跳过这类 handler，0.172.0 支持将审批 hook 调度到后台。后台 hook 无法决定审批，且会话退出时 Codex 会取消未完成的后台 hook。项目使用同步 handler 快速启动独立通知进程。 [0.144.5 的发现逻辑](https://github.com/openai/codex/blob/rust-v0.144.5/codex-rs/hooks/src/engine/discovery.rs#L465-L486) · [0.172.0 的审批执行](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/hooks/src/events/permission_request.rs#L124-L139) · [后台调度实现](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/hooks/src/engine/dispatcher.rs#L159-L188) · [后台 hook 限制](https://learn.chatgpt.com/docs/hooks#run-hooks-in-the-background)

## 用户提问

- `PreToolUse` 的 matcher 可精确匹配 `request_user_input`，hook 输入里的 `tool_input.questions` 包含问题和选项。0.172.0 的提问 handler 继承默认函数工具的前置 hook，工具分发器在执行 handler 前调用它。项目也接受客户端通过该 hook 提供的兼容名称 `AskUserQuestion`。 [工具覆盖文档](https://learn.chatgpt.com/docs/hooks#tool-coverage) · [默认 hook 载荷](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/src/tools/registry.rs#L177-L185) · [调用顺序](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/src/tools/registry.rs#L893-L922) · [提问 handler](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/src/tools/handlers/request_user_input.rs#L155-L159) · [项目 hook 适配器](../../codex-hook.py)
- 前置 hook 观测的是提问尝试。模式不允许、参数校验失败、后续 hook 拒绝或取消时，实际提示可能没有出现。实际等待答复时，应用服务器向客户端发出 `item/tool/requestUserInput`，包含线程、轮次、问题、选项及 `isBlocking`。TUI 的 `plan-mode-prompt` 和 `async-question` 可在支持的终端发出本地提醒。 [提问参数校验](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/src/tools/handlers/request_user_input.rs#L58-L94) · [应用服务器提问协议](https://learn.chatgpt.com/docs/app-server#toolrequestuserinput) · [TUI 通知类型](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/tui/src/chatwidget/notifications.rs#L26-L76)

## 上游最终失败

- `PostModelRequest` 用于观测每次模型请求尝试，提供 `status`、`error`、`attempt_number`、`request_id` 等字段。0.172.0 的官方测试模拟第一次断流、第二次成功，断言同一 `request_id` 先收到 `failed`、再收到 `completed`。尝试序号可用于关联，载荷没有最终失败或是否重试字段。相同轮次也可能包含多次模型请求，所以遇到 `failed` 立即发送会把后来恢复的请求报成最终失败。 [请求载荷](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/hooks/src/events/model_request.rs#L22-L35) · [请求标识和尝试序号](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/hooks/src/events/model_request.rs#L118-L143) · [失败后成功的集成测试](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/tests/suite/hooks.rs#L6102-L6158)
- 常规上游终止错误走 `Turn error:` 错误分支，随后发出错误事件。应用服务器的 v2 协议会将中间断流标记为 `willRetry: true`、终止错误标记为 `willRetry: false`。最终轮次状态也可从 `turn/completed` 内的 `turn.status: "failed"` 判断。若用应用服务器替换日志检测，仍需根据 `codexErrorInfo` 及可用的 HTTP 状态筛选上游错误，并保留项目的脱敏和去重。应用服务器是客户端集成接口，须连接并消费事件。 [轮次错误路径](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/src/session/turn.rs#L1027-L1069) · [重试错误通知](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/app-server/src/bespoke_event_handling.rs#L1106-L1122) · [终止错误通知](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/app-server/src/bespoke_event_handling.rs#L1700-L1715) · [应用服务器生命周期](https://learn.chatgpt.com/docs/app-server#turn-events)

0.174.0-alpha.14 仍使用相同的 hook 事件集合，提问 handler 仍走通用前置 hook，模型请求 hook 仍按尝试提供载荷。应用服务器的错误通知继续提供 `willRetry`。 [预发布 hook 事件枚举](https://github.com/openai/codex/blob/rust-v0.174.0-alpha.14/codex-rs/protocol/src/protocol.rs#L1810-L1825) · [预发布提问 handler](https://github.com/openai/codex/blob/rust-v0.174.0-alpha.14/codex-rs/core/src/tools/handlers/request_user_input.rs#L103-L107) · [预发布模型请求载荷](https://github.com/openai/codex/blob/rust-v0.174.0-alpha.14/codex-rs/hooks/src/events/model_request.rs#L118-L143) · [预发布错误协议](https://github.com/openai/codex/blob/rust-v0.174.0-alpha.14/codex-rs/app-server-protocol/src/protocol/v2/notification.rs#L59-L69)
