#!/usr/bin/env python3
"""当前用户的桌面入口和登录自启动管理，仅依赖 Python 标准库。"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Mapping

APP_ID = "io.github.aitasknotify.Manager"
ICON = "preferences-system-notifications-symbolic"
PYTHON = "/usr/bin/python3"


class InstallError(RuntimeError):
    """安装、卸载或配置更新未能完成。"""


def _paths(repo: Path | None, env: Mapping[str, str] | None):
    env = os.environ if env is None else env
    home = Path(env.get("HOME") or Path.home())
    data = Path(env.get("XDG_DATA_HOME") or home / ".local/share")
    config = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
    # XDG 规范要求绝对路径，相对值按未设置处理。
    if not data.is_absolute():
        data = home / ".local/share"
    if not config.is_absolute():
        config = home / ".config"
    script = (repo or Path(__file__).resolve().parent).resolve() / "desktop.py"
    return script, data / "applications" / f"{APP_ID}.desktop", config / "autostart" / f"{APP_ID}.desktop"


def _entry(script: Path, background: bool) -> str:
    # Exec 先经过 desktop 字符串转义，再经过带引号参数的转义。
    argument = str(script).replace("%", "%%")
    for character in ("\\", '"', "`", "$"):
        argument = argument.replace(character, "\\" + character)
    argument = argument.replace("\\", "\\\\")
    argument = argument.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    command = f'{PYTHON} "{argument}"'
    if background:
        command += " --background"
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=AI 任务通知\n"
        "Comment=管理通知渠道、事件规则和投递日志\n"
        f"Exec={command}\n"
        f"Icon={ICON}\n"
        "Terminal=false\n"
        "Categories=Utility;\n"
        "StartupNotify=false\n"
        "X-AI-Task-Notify-Managed=true\n"
    )


def _check(path: Path, expected: str) -> bool:
    """仅接管内容完全匹配的普通文件，返回文件是否存在。"""
    if path.is_symlink():
        raise InstallError(f"保留冲突的符号链接 {path}")
    if not path.exists():
        return False
    if not path.is_file() or path.read_bytes() != expected.encode("utf-8"):
        raise InstallError(f"保留已有或被修改的文件 {path}")
    return True


def _write_new(path: Path, content: str) -> None:
    """完整写好后以硬链接发布，避免覆盖检查后出现的新文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".ai-task-notify-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fchmod(handle.fileno(), 0o644)
        os.link(temporary, path)
    finally:
        os.unlink(temporary)


def autostart_enabled(*, repo: Path | None = None, env: Mapping[str, str] | None = None) -> bool:
    """本副本生成的自启动入口存在时返回 True，冲突文件返回 False。"""
    script, _, target = _paths(repo, env)
    try:
        return _check(target, _entry(script, True))
    except InstallError:
        return False


def set_autostart(enabled: bool, *, repo: Path | None = None, env: Mapping[str, str] | None = None) -> None:
    """启用或关闭登录自启动，冲突时抛出 InstallError 或 OSError。"""
    script, _, target = _paths(repo, env)
    content = _entry(script, True)
    exists = _check(target, content)
    if enabled and not exists:
        if not script.is_file():
            raise InstallError(f"找不到桌面程序 {script}")
        _write_new(target, content)
    elif not enabled and exists:
        target.unlink()


def install(*, repo: Path | None = None, env: Mapping[str, str] | None = None) -> None:
    """注册应用及自启动入口，然后以独立会话启动一次桌面程序。"""
    script, launcher, autostart = _paths(repo, env)
    if not script.is_file():
        raise InstallError(f"找不到桌面程序 {script}")
    entries = [(launcher, _entry(script, False)), (autostart, _entry(script, True))]
    missing = [(path, content) for path, content in entries if not _check(path, content)]
    created = []
    try:
        for path, content in missing:
            _write_new(path, content)
            created.append((path, content))
    except OSError:
        for path, content in reversed(created):
            if _check(path, content):
                path.unlink()
        raise
    try:
        subprocess.Popen(
            [PYTHON, str(script), "--background"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=None if env is None else dict(env),
        )
    except OSError as error:
        raise InstallError(f"桌面入口已安装，后台启动失败 {error}") from error


def uninstall(*, repo: Path | None = None, env: Mapping[str, str] | None = None) -> None:
    """先请求桌面程序退出，再移除内容匹配的启动入口。"""
    script, launcher, autostart = _paths(repo, env)
    entries = [(launcher, _entry(script, False)), (autostart, _entry(script, True))]
    installed = [path for path, content in entries if _check(path, content)]
    if not installed:
        return
    result = subprocess.run(
        [PYTHON, str(script), "--quit"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=False,
        env=None if env is None else dict(env),
    )
    if result.returncode:
        raise InstallError(f"桌面程序退出请求失败，退出码 {result.returncode}")
    for path, content in entries:
        if _check(path, content):
            path.unlink()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="安装或卸载当前用户的 AI 任务通知桌面入口")
    parser.add_argument("command", choices=("install", "uninstall"))
    args = parser.parse_args(argv)
    try:
        if args.command == "install":
            install()
        else:
            uninstall()
    except (InstallError, OSError, subprocess.TimeoutExpired) as error:
        print(f"桌面配置失败 {error}", file=sys.stderr)
        return 1
    print("桌面入口和登录自启动已安装" if args.command == "install" else "桌面入口和登录自启动已卸载")
    return 0


if __name__ == "__main__":
    sys.exit(main())
