# 执行清单

- [x] 增加 XDG state 路径、权限、原子 JSON 状态读写。
- [x] 增加会话 ID 生成、登记、清理和失效会话发现。
- [x] 增加 `session`、`session close`、`--all`、ID 参数、交互确认和 `--yes` 解析。
- [x] 实现 SIGTERM/3 秒/SIGKILL 终止流程及逐项错误处理。
- [x] 保持普通 wrapper 参数透传和退出码行为不变。
- [x] 为状态、命令解析、列表和失效清理补充 mock 单元测试。
- [x] 更新 README 中的 wrapper 使用说明。
- [x] 运行项目约定的 unittest、py_compile 和 bash -n 验证命令。
