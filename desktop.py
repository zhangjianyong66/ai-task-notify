#!/usr/bin/env python3
"""AI 任务通知的 GNOME 桌面入口。"""

import os
import sys
import threading
from datetime import date

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk

import desktop_install as installation
import notify
import setup_config as config
from desktop_model import CHANNELS, EVENTS, RULES, Settings, menu, read_history, validate
from desktop_tray import Tray

PAGES = {"overview": "通知概览", "channels": "通知渠道", "rules": "事件规则",
         "logs": "通知日志", "settings": "程序设置"}
LABELS = {"SMTP_HOST": "SMTP 服务器", "SMTP_PORT": "端口（默认 465）", "SMTP_USER": "用户名",
          "SMTP_PASSWORD": "密码 / 授权码", "EMAIL_FROM": "发件人", "EMAIL_TO": "收件人（逗号分隔）"}
ICONS = ("audio-volume-high-symbolic", "system-users-symbolic", "send-to-symbolic",
         "chat-symbolic", "mail-unread-symbolic")


def button(label, callback):
    widget = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
    widget.connect("clicked", callback)
    return widget


def box(*widgets, horizontal=False, spacing=12):
    widget = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL if horizontal else Gtk.Orientation.VERTICAL,
                     spacing=spacing)
    for child in widgets:
        widget.append(child)
    return widget


def dropdown(labels):
    widget = Gtk.DropDown.new_from_strings(list(labels))
    widget.set_valign(Gtk.Align.CENTER)
    return widget


def group(title, description=""):
    return Adw.PreferencesGroup(title=title, description=description or None)


def notice_row(n):
    row = Adw.ExpanderRow(title=EVENTS[n.event], subtitle=n.time.strftime("%Y-%m-%d  %H:%M:%S"))
    ok = n.status == "全部成功"
    icon = Gtk.Image.new_from_icon_name("emblem-ok-symbolic" if ok else "dialog-warning-symbolic")
    icon.add_css_class("success" if ok else "warning")
    row.add_prefix(icon)
    row.add_suffix(Gtk.Label(label=f"{n.status}    {n.successes}/{len(n.deliveries)}"))
    for d in n.deliveries:
        reason = d["reason"] or "未提供错误码"
        result = "成功" if d["success"] else "失败 · " + reason
        detail = Adw.ActionRow(title=CHANNELS[d["channel"]], subtitle=f"尝试 {d['attempts']} 次")
        detail.add_suffix(Gtk.Label(label=result))
        row.add_row(detail)
    return row


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="AI 任务通知", default_width=900, default_height=670,
                         hide_on_close=True, icon_name=installation.ICON)
        self.app = app
        self.entries, self.defaults, self.rules = {}, {}, {}
        self.settings = Settings(app.paths.env_file)
        self.stack = Gtk.Stack(hexpand=True, vexpand=True)
        self.pages = {}
        self.expanded = set()
        self.limit = 40
        for name, title in PAGES.items():
            page = box(spacing=22)
            for side in ("top", "bottom", "start", "end"):
                getattr(page, "set_margin_" + side)(24)
            scroll = Gtk.ScrolledWindow(child=Adw.Clamp(child=page, maximum_size=730),
                                        hscrollbar_policy=Gtk.PolicyType.NEVER)
            self.stack.add_titled(scroll, name, title)
            self.pages[name] = page
        self.build_channels()
        self.build_rules()
        self.build_logs()
        self.build_preferences()
        self.populate()
        self.title_widget = Adw.WindowTitle(title=PAGES["overview"])
        self.header = Adw.HeaderBar(title_widget=self.title_widget)
        self.save_button = button("保存配置", self.save)
        self.save_button.add_css_class("suggested-action")
        self.reload_button = button("重新加载", self.reload)
        self.header.pack_end(self.save_button)
        self.header.pack_start(self.reload_button)
        self.sidebar = Gtk.StackSidebar(stack=self.stack, width_request=170, vexpand=True)
        branding = box(Gtk.Image(icon_name=installation.ICON, pixel_size=24),
                       Gtk.Label(label="AI 任务通知", css_classes=["heading"]), horizontal=True)
        branding.set_margin_start(16)
        branding.set_margin_top(18)
        side = box(branding, self.sidebar)
        side.add_css_class("sidebar")
        body = box(side, Gtk.Separator(orientation=Gtk.Orientation.VERTICAL), self.stack,
                   horizontal=True, spacing=0)
        self.toasts = Adw.ToastOverlay(child=body)
        view = Adw.ToolbarView(content=self.toasts)
        view.add_top_bar(self.header)
        self.set_content(view)
        self.stack.connect("notify::visible-child-name", self.page_changed)
        self.page_changed()
        self.render()

    def toast(self, message):
        self.toasts.add_toast(Adw.Toast(title=message, timeout=5))

    def page_changed(self, *_):
        name = self.stack.get_visible_child_name()
        self.title_widget.set_title(PAGES[name])
        for control in (self.save_button, self.reload_button):
            control.set_visible(name in ("channels", "rules"))

    def build_channels(self):
        page = self.pages["channels"]
        defaults = group("默认渠道", "适用于沿用默认设置的事件。关闭默认渠道仍可在事件规则中单独启用。")
        page.append(defaults)
        credentials = group("渠道配置", "展开编辑。测试会使用当前输入立即投递到所选渠道。")
        page.append(credentials)
        for (channel, title), icon in zip(CHANNELS.items(), ICONS):
            switch = Adw.SwitchRow(title=title)
            switch.add_prefix(Gtk.Image(icon_name=icon))
            self.defaults[channel] = switch
            defaults.add(switch)
            test = button("试听" if channel == "sound" else "发送测试",
                          lambda b, c=channel: self.test(b, c))
            if channel == "sound":
                switch.add_suffix(test)
                continue
            section = Adw.ExpanderRow(title=title)
            credentials.add(section)
            for key, secret in config.CHANNEL_FIELDS[channel]:
                if key == "SMTP_USE_SSL":
                    entry = Adw.SwitchRow(title="使用 SSL", subtitle="关闭后使用 STARTTLS")
                elif secret or key.endswith("_URL"):
                    label = LABELS.get(key, "Webhook 地址" if key.endswith("_URL") else "签名密钥（可选）")
                    entry = Adw.PasswordEntryRow(title=label)
                else:
                    entry = Adw.EntryRow(title=LABELS[key])
                section.add_row(entry)
                self.entries[key] = entry
            action = Adw.ActionRow(title="测试" + title)
            action.add_suffix(test)
            section.add_row(action)
        overridden = sorted(config.ALL_KNOWN_FIELDS.intersection(os.environ))
        if overridden:
            page.prepend(Gtk.Label(label="当前进程的环境变量优先于文件设置，涉及 " + "、".join(overridden),
                                   wrap=True, css_classes=["warning"]))

    def build_rules(self):
        page = self.pages["rules"]
        page.append(Gtk.Label(label="自定义渠道会替代默认选择。关闭通知后，该事件不再投递。",
                              wrap=True, xalign=0, css_classes=["dim-label"]))
        for key, title in RULES.items():
            section = group(title)
            mode = dropdown(["使用默认渠道", "自定义渠道", "关闭通知"])
            section.set_header_suffix(mode)
            checks = {c: Gtk.CheckButton(label=name) for c, name in CHANNELS.items()}
            choices = box(*checks.values(), horizontal=True)
            section.add(choices)
            mode.connect("notify::selected", lambda m, _, w=choices: w.set_visible(m.get_selected() == 1))
            self.rules[key] = mode, checks
            page.append(section)

    def populate(self):
        values = self.settings.values
        for channel, switch in self.defaults.items():
            switch.set_active(channel in config.enabled_channels(values))
        for key, entry in self.entries.items():
            if key == "SMTP_USE_SSL":
                entry.set_active(values.get(key, "true").lower() == "true")
            else:
                entry.set_text(values.get(key, ""))
        for key, (mode, checks) in self.rules.items():
            channels = config.enabled_channels(values, key)
            mode.set_selected(0 if not channels else 2 if channels == ["off"] else 1)
            for c, check in checks.items():
                check.set_active(c in channels)
            mode.notify("selected")

    def inputs(self, testing=False):
        values = {"NOTIFY_CHANNELS": ",".join(c for c, w in self.defaults.items() if w.get_active())}
        for key, entry in self.entries.items():
            if key == "SMTP_USE_SSL":
                values[key] = str(entry.get_active()).lower()
            else:
                values[key] = entry.get_text()
        if not testing:
            for key, (mode, checks) in self.rules.items():
                custom = ",".join(c for c, w in checks.items() if w.get_active())
                if mode.get_selected() == 1 and not custom:
                    raise ValueError(f"请为“{RULES[key]}”选择至少一个渠道")
                values[key] = ("", custom, "off")[mode.get_selected()]
        return values

    def save(self, *_):
        try:
            self.settings.save(self.inputs())
        except (OSError, ValueError) as exc:
            self.toast(str(exc) if type(exc) is ValueError else "保存失败，请检查文件权限和编码")
            return
        self.app.refresh(force=True)
        self.toast("渠道和规则已保存，下一次通知生效")

    def reload(self, *_):
        try:
            self.settings.reload()
            self.populate()
            self.toast("已重新读取配置")
        except (ValueError, OSError):
            self.toast("读取失败，请检查 .env 文件")

    def test(self, widget, channel):
        values = self.inputs(testing=True)
        try:
            validate(values, channel)
        except ValueError as exc:
            self.toast(str(exc))
            return

        def finish(ok):
            widget.set_sensitive(True)
            self.toast(CHANNELS[channel] + ("测试成功" if ok else "测试失败，请查看通知日志"))
            self.app.refresh(force=True)
            return False

        def send():
            try:
                ok = notify.test_channel(values, channel)
            except Exception:
                ok = False
            GLib.idle_add(finish, ok)

        widget.set_sensitive(False)
        threading.Thread(target=send, daemon=True).start()

    def build_preferences(self):
        section = group("桌面程序")
        auto = Adw.SwitchRow(title="登录自动启动", subtitle="登录桌面后在右上角显示托盘图标")
        section.add(auto)
        try:
            auto.set_active(installation.autostart_enabled())
        except (OSError, installation.InstallError):
            auto.set_sensitive(False)
            auto.set_subtitle("自动启动文件存在冲突，请检查用户配置目录")
        auto.connect("notify::active", self.toggle_auto)
        self.keep = Adw.SwitchRow(title="关闭窗口后驻留托盘", subtitle="退出程序不会停止通知投递")
        self.pref = self.app.paths.state_dir / "exit-on-close"
        self.keep.set_active(not self.pref.exists())
        self.keep.connect("notify::active", self.toggle_keep)
        self.connect("close-request", self.close_window)
        section.add(self.keep)
        self.pages["settings"].append(section)
        self.pages["settings"].append(Gtk.Label(label="配置文件\n" + str(self.app.paths.env_file),
                                                xalign=0, selectable=True, wrap=True, css_classes=["dim-label"]))

    def toggle_auto(self, row, *_):
        try:
            installation.set_autostart(row.get_active())
        except (OSError, installation.InstallError):
            row.set_sensitive(False)
            row.disconnect_by_func(self.toggle_auto)
            row.set_active(not row.get_active())
            self.toast("无法修改登录启动项，请检查文件权限或冲突")

    def toggle_keep(self, row, *_):
        try:
            if row.get_active():
                self.pref.unlink(missing_ok=True)
            else:
                self.pref.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                config.write_atomic(self.pref, "1\n")
        except OSError:
            row.disconnect_by_func(self.toggle_keep)
            row.set_active(not row.get_active())
            row.set_sensitive(False)
            self.toast("无法写入桌面偏好设置")

    def close_window(self, *_):
        if not self.keep.get_active():
            self.app.quit()
        return False

    def build_logs(self):
        self.events = dropdown(["全部事件", *EVENTS.values()])
        self.channels = dropdown(["全部渠道", *CHANNELS.values()])
        self.results = dropdown(["全部结果", "成功", "失败"])
        self.log_rows = box()
        refresh = button("刷新", lambda *_: self.app.refresh(force=True))
        filters = (self.events, self.channels, self.results)
        self.pages["logs"].append(box(*filters, refresh, horizontal=True))
        self.pages["logs"].append(self.log_rows)
        for widget in filters:
            widget.connect("notify::selected", self.filter_logs)

    def filter_logs(self, *_):
        self.limit = 40
        self.render_logs()

    def render_logs(self):
        while child := self.log_rows.get_first_child():
            self.log_rows.remove(child)
        event = [None, *EVENTS][self.events.get_selected()]
        channel = [None, *CHANNELS][self.channels.get_selected()]
        result = [None, True, False][self.results.get_selected()]
        rows = [n for n in self.app.history if n.matches(event, channel, result)]
        if not rows:
            self.log_rows.append(Adw.StatusPage(title="没有匹配的记录", icon_name="document-open-recent-symbolic"))
            return
        records = group(f"共 {len(rows)} 条通知", "展开查看各渠道的投递结果和尝试次数")
        self.log_rows.append(records)
        for n in rows[:self.limit]:
            row = notice_row(n)
            row.set_expanded(n.key in self.expanded)
            row.connect("notify::expanded", self.toggle_log, n.key)
            records.add(row)
        if len(rows) > self.limit:
            self.log_rows.append(button("加载更多", self.more))

    def more(self, *_):
        self.limit += 40
        self.render_logs()

    def toggle_log(self, row, _, key):
        if row.get_expanded():
            self.expanded.add(key)
        else:
            self.expanded.discard(key)

    def render(self):
        page = self.pages["overview"]
        while child := page.get_first_child():
            page.remove(child)
        today = [n for n in self.app.history if n.time.date() == date.today()]
        ok = sum(n.status == "全部成功" for n in today)
        cards = box(horizontal=True)
        cards.set_homogeneous(True)
        for title, count, color in (("今日通知", len(today), "accent"), ("全部成功", ok, "success"),
                                    ("含失败渠道", len(today) - ok, "warning")):
            card = box(Gtk.Label(label=str(count), css_classes=["title-1", color], margin_top=16),
                       Gtk.Label(label=title, css_classes=["dim-label"], margin_bottom=16), spacing=4)
            card.add_css_class("card")
            cards.append(card)
        page.append(cards)
        defaults = group("当前配置")
        current = " · ".join(CHANNELS[c] for c in config.enabled_channels(self.app.values) if c in CHANNELS)
        for name, title, subtitle in (("channels", "默认渠道", current or "未启用"),
                                      ("rules", "事件规则", "按事件选择渠道或关闭通知")):
            row = Adw.ActionRow(title=title, subtitle=subtitle, activatable=True)
            row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
            row.connect("activated", lambda _, key=name: self.stack.set_visible_child_name(key))
            defaults.add(row)
        page.append(defaults)
        recent = group("最近通知", "统计仅包含当前日志中保留的记录")
        recent.set_header_suffix(button("查看全部", lambda *_: self.app.action("logs")))
        for n in self.app.history[:5]:
            recent.add(notice_row(n))
        if not self.app.history:
            recent.add(Adw.ActionRow(title="暂无投递记录"))
        page.append(recent)
        self.render_logs()


class Manager(Adw.Application):
    def __init__(self):
        super().__init__(application_id=installation.APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.paths = config.resolve_paths()
        self.log = self.paths.state_dir / "delivery.jsonl"
        self.window = None
        self.signature = None
        self.tray = None

    def do_command_line(self, command):
        args = command.get_arguments()[1:]
        if "--quit" in args:
            self.quit()
            return 0
        if self.tray is None:
            self.tray = Tray(self.get_dbus_connection(), self.action)
            self.hold()
            self.refresh()
            GLib.timeout_add_seconds(2, self.refresh)
        if "--background" not in args:
            self.action("overview")
        return 0

    def do_shutdown(self):
        if self.tray:
            self.tray.close()
        Adw.Application.do_shutdown(self)

    @staticmethod
    def stamp(path):
        try:
            info = path.stat()
            return info.st_ino, info.st_mtime_ns, info.st_size
        except OSError:
            return None

    def refresh(self, force=False):
        signature = (self.stamp(self.log), self.stamp(self.paths.env_file), date.today())
        if force or signature != self.signature:
            self.signature = signature
            try:
                self.values = config.effective_env(self.paths)
            except (OSError, ValueError):
                self.values = {}
            try:
                self.history = read_history(self.log)
            except OSError:
                self.history = []
            items = menu(self.values, self.history)
            if items != getattr(self, "items", None):
                self.tray.update(items)
                self.items = items
            if self.window and self.window.get_visible():
                self.window.render()
        return True

    def action(self, action):
        if action == "quit":
            self.quit()
            return
        if self.window and not self.window.get_visible():
            self.window.render()
        if not self.window:
            try:
                self.window = Window(self)
            except (OSError, ValueError):
                error = Adw.ApplicationWindow(application=self, title="AI 任务通知")
                error.set_content(Adw.StatusPage(title="无法读取配置", description="请检查 .env 的权限和编码"))
                error.present()
                return
        page, _, key = action.partition("/")
        w = self.window
        if page == "logs":
            for control in (w.events, w.channels, w.results):
                control.set_selected(0)
            w.expanded = {key} if key else set()
            w.filter_logs()
            w.stack.get_child_by_name("logs").get_vadjustment().set_value(0)
        w.stack.set_visible_child_name(page)
        w.present()


if __name__ == "__main__":
    GLib.set_application_name("AI 任务通知")
    sys.exit(Manager().run(sys.argv))
