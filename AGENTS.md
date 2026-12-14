<!-- TRELLIS:START -->
# mini-trellis

This project uses mini-trellis as a memory layer. Working knowledge lives under `.trellis/`:

- `.trellis/spec/` — durable contracts (short markdown; read `index.md` first)
- `.trellis/research/` — topic inbox (`<topic>.md`; `README.md` is not a topic)
- `.trellis/workspace/` — per-developer journals

Record a session with `/mini-trellis:remember` (Claude/OpenCode), `/mini-trellis-remember` (Pi/OMP/Kiro/Antigravity/Droid), `$mini-trellis-remember` (Codex/ZCode), or the `mini-trellis-remember` skill (Cursor and DeepSeek Harness). Before proposing a design, changing existing behavior, or answering how this project does something, use the relevant project knowledge. If the current context is insufficient, check `.trellis/index.md` and open the entries that apply. Use `mini-trellis mem recall` when project documents may fill the remaining gap, or `--source history` for original dialogue. If evidence is still insufficient, try one query rewrite grounded in a project term. Stop when the evidence suffices, and skip lookup for unrelated work. Promote lasting boundaries into spec with `mini-trellis-update-spec`.

When the user confirms or corrects a project rule, save it through remember even without an explicit “remember” request, unless they ask not to save. An agreed future policy is recorded as agreed, not implemented. Also record reusable findings or a useful session/compact handoff. Questions, reviews, ordinary edits and unconfirmed proposals need no new record. New installs write notes without an automatic git commit; use `mini-trellis doctor` to check host wiring and `mini-trellis refresh --dry-run` before refreshing assets.

Keep one current rule in the document that already owns it. Preserve conditions with their rules: “when X, do not Y” must not become “never Y.” Unconfirmed scope, exceptions, and implementation choices stay open or are labeled as inference, not added to the contract.

For a confirmed update, use remember to edit the existing topic, verify the saved section once, record the journal link, and check the new entry/index row. Complete these authorized steps in the same turn without asking again between writes. Reuse returned file contents while unchanged instead of repeating reads. Journal-only success is not topic success; report partial writes accurately. New notes follow the requested or discussion language; updates preserve the document language.

For a memory-only update, reply with one short sentence using actual topic and journal Markdown links; expand for conflicts or partial writes. In a development task, include the links briefly with the requested result. Update affected README/docs/spec/research descriptions, including stale implementation status, in the same turn as the code. This maintenance needs no separate remember request or new journal entry.

When recall excerpts already answer the question with source and qualifiers, cite them and stop. Expand only missing context; do not repeat a lookup or fall back to dialogue-only `search` merely to reconfirm sufficient evidence.

Use project knowledge or supply Markdown/text exports when working with earlier ZCode, Kiro, OMP, or Antigravity conversations. To organize selected past sessions or supplied exports into project knowledge, use `mini-trellis-session-insight`, update existing documents, and preserve sources.

mini-trellis does not create or drive tasks.

Managed by mini-trellis. Edits outside this block are preserved.
<!-- TRELLIS:END -->

# 项目说明

- 本项目提供 AI 任务通知脚本，核心文件是 `notify.py`、`codex-hook.py` 和 `codex-wrapper.py`。
- `notify.py` 通过 `.env` 读取通知渠道配置，支持企业微信、飞书、钉钉和邮件。
- Codex 完成通知、审批和提问 hook，以及 wrapper 的上游失败检测，见[通知集成协议](.trellis/spec/project/codex-notification-integration.md)。
- Linux + Bash 的推荐部署入口是 `./setup.sh install`；稳定 shell 入口把配置工作交给纯标准库 `setup_config.py`。

## 一键配置运行约定

- 命令契约：`./setup.sh install [--non-interactive] [--migrate] [--dry-run]`、`./setup.sh check`、`./setup.sh uninstall [--non-interactive] [--dry-run]`。
- 安装器只配置满足版本要求的现有 Codex，不安装或升级 Codex、Python、Node/npm，不调用 `sudo`。
- Codex 配置目录优先使用 `CODEX_HOME`，否则为 `~/.codex`；状态位于 `${XDG_STATE_HOME:-$HOME/.local/state}/ai-task-notify/install-state.json`，状态目录权限 `0700`、清单权限 `0600`。
- `.env` 权限固定为 `0600`；凭据不接受命令行参数，也不会写入状态清单或计划输出。
- `check`、`--dry-run` 和非交互安装不发送通知。交互安装仅在本地事务提交后由用户明确确认才发送测试通知。
- 每个用户只允许一个激活仓库副本；非交互迁移需显式 `--migrate`，且不复制旧仓库 `.env`。
- 安装自动配置完成即算成功；进入 Codex `/hooks` 审核信任是后续人工行为，不归脚本探测或代办。
- 卸载恢复首次接管前状态，默认保留 `.env` 和备份；安装后被用户修改的受管项保留并返回非零。

## Codex Wrapper 运行约定

- Codex 原生任务完成通知已配置在 `~/.codex/config.toml`：`notify = ["python3", "/home/zhangjianyong/project/ai-task-notify/notify.py"]`。
- 用户级 Codex 配置已显式设置 `log_dir = "/home/zhangjianyong/.codex/log"`，wrapper 使用其中的 `codex-tui.log`。
- 用户级 `~/.codex/hooks.json` 已配置全局 `PermissionRequest` hook，命令指向项目内 `codex-hook.py`；新增或修改后必须在 Codex `/hooks` 中审核并信任。
- 当前 `approval_policy = "never"` 保持不变，默认 profile 通常不会产生审批事件。
- 默认真实 `codex` 从当前 `PATH` 中自动发现，并会跳过 wrapper 自身，避免递归调用。
- 如需指定真实 `codex`，设置环境变量 `CODEX_WRAPPER_REAL_CODEX`。
- 默认日志路径是 `~/.codex/log/codex-tui.log`，可用 `CODEX_WRAPPER_LOG_PATH` 覆盖。
- 默认通知脚本是项目内的 `notify.py`，可用 `CODEX_WRAPPER_NOTIFY_SCRIPT` 覆盖。
- 新 Bash shell 中默认 `codex` 路径是 `/home/zhangjianyong/.local/codex-wrapper-bin/codex`，该 shim 是指向项目 `codex-wrapper.py` 的符号链接。
- 验证 wrapper 可用：`python3 codex-wrapper.py --version`。
- wrapper shim 目录通过 `~/.bashrc` 去重并强制放在 PATH 前部；`~/.profile` 仅在 `~/.local/bin` 尚未存在于 PATH 时添加它，避免登录 shell 覆盖 wrapper 顺序。当前已启动 shell 不会自动刷新，验证时使用新 shell 或重新加载配置。
- 故障绕过可直接运行官方 Codex 安装目录里的可执行文件。

## 测试

- 使用标准库测试：`python3 -m unittest test_setup_config.py test_codex_wrapper.py test_notify.py test_codex_hook.py`。
- 单独验证通知调度测试：`python3 -m unittest test_notify.py`。
- 语法检查：`python3 -m py_compile setup_config.py codex-wrapper.py codex-hook.py notify.py test_setup_config.py test_codex_wrapper.py test_codex_hook.py test_notify.py`，并执行 `bash -n setup.sh`。
