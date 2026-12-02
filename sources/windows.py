import ctypes
import hashlib
import json
import os
import re
import sys
import time
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from storage import BEIJING, Record, encode, timestamp

WECHAT_EXECUTABLES = {"weixin.exe", "wechat.exe"}
SELECTORS = {"name": "name", "auto_id": "automation_id", "class_name": "class_name",
             "control_type": "control_type"}


class ConnectionChanged(RuntimeError):
    pass


def clean(text):
    return " ".join(text.split())


@dataclass(frozen=True)
class Post:
    author_id: str
    author: str
    ts: int
    body: str
    native_id: str = ""

    @property
    def key(self):
        return hashlib.sha256(encode([self.author_id, self.ts, clean(self.body), self.native_id]).encode()).hexdigest()

    def record(self, account):
        return Record(account, self.author_id, self.author, self.author, self.author_id, self.ts,
                      "text" if self.body else "unknown", self.body, "uia", "visible:" + self.key,
                      {"capture_scope": "visible", "native_id": self.native_id})


def require_windows():
    if sys.platform != "win32":
        raise RuntimeError("实时功能需要 Windows 桌面")


def on_unlocked_desktop():
    require_windows()
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.OpenInputDesktop.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    user.OpenInputDesktop.restype = wintypes.HANDLE
    user.GetUserObjectInformationW.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                                                wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
    user.CloseDesktop.argtypes = (wintypes.HANDLE,)
    desktop = user.OpenInputDesktop(0, False, 1)
    if not desktop:
        return False
    name = ctypes.create_unicode_buffer(128)
    size = wintypes.DWORD()
    try:
        return bool(user.GetUserObjectInformationW(desktop, 2, name, ctypes.sizeof(name), ctypes.byref(size))
                    and name.value.casefold() == "default")
    finally:
        user.CloseDesktop(desktop)


def process_info(pid):
    import win32api
    import win32process

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                 ctypes.POINTER(wintypes.DWORD))
    handle = win32api.OpenProcess(0x1000, False, pid)
    try:
        path = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(path))
        if not kernel.QueryFullProcessImageNameW(int(handle), 0, path, ctypes.byref(size)):
            raise ConnectionChanged("无法读取微信窗口所属程序")
        created = win32process.GetProcessTimes(handle)["CreationTime"].isoformat()
    finally:
        handle.Close()
    executable = Path(path.value)
    if executable.name.casefold() not in WECHAT_EXECUTABLES:
        raise ConnectionChanged("所选窗口不属于微信")
    meta = win32api.GetFileVersionInfo(str(executable), "\\")
    ms, ls = meta["FileVersionMS"], meta["FileVersionLS"]
    return pid, created, ".".join(str(portion) for portion in (ms >> 16, ms & 65535, ls >> 16, ls & 65535))


def read_profile(path):
    profile = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(profile, dict) or not re.fullmatch(r"4\.\d+\.\d+\.\d+", str(profile.get("version"))):
        raise ValueError("控件配置需要填写实际微信 4.x 版本，例如 4.1.15.13")
    if not isinstance(profile.get("account_id"), str) or not profile["account_id"].strip():
        raise ValueError("控件配置需要 account_id")
    return profile


def select(node, rule):
    if not isinstance(rule, dict) or not rule or not rule.keys() <= SELECTORS.keys():
        raise ValueError("控件选择器须使用 name / auto_id / class_name / control_type")
    return all(isinstance(value, str) and value == getattr(node.element_info, SELECTORS[key])
               for key, value in rule.items())


def unique(nodes, rule, label):
    matches = [node for node in nodes if select(node, rule) and node.is_visible()]
    if len(matches) != 1:
        raise ConnectionChanged(f"{label}需要恰好一个可见控件，找到 {len(matches)} 个")
    return matches[0]


def field(nodes, rules, name, optional=False):
    rule = rules.get(name)
    if optional and not rule:
        return ""
    if not rule:
        raise ValueError(f"控件配置缺少 {name}")
    if optional and not any(select(node, rule) and node.is_visible() for node in nodes):
        return ""
    return unique(nodes, rule, name).window_text().strip()


def read_time(text, rules):
    time_format = rules.get("time_format")
    if time_format:
        parsed = datetime.strptime(text, time_format)
        if parsed.year == 1900:
            raise ValueError("微信时间未包含完整日期")
        return int((parsed if parsed.tzinfo else parsed.replace(tzinfo=BEIJING)).timestamp())
    if not (len(text) >= 16 or (text.isdigit() and len(text) in (10, 13))):
        raise ValueError("微信时间未包含完整日期和时分")
    return timestamp(text)


class WeChatWindow:
    def __init__(self, profile):
        require_windows()
        self.profile = profile
        self.account = profile["account_id"].strip()
        self.profile_id = hashlib.sha256(encode(profile).encode()).hexdigest()

    def root(self, section):
        from pywinauto import Desktop

        if not on_unlocked_desktop():
            raise ConnectionChanged("桌面已锁定或当前桌面不可用")
        rules = self.profile.get(section)
        if not isinstance(rules, dict):
            raise ValueError(f"控件配置缺少 {section}")
        windows = Desktop(backend="uia").windows(visible_only=True)
        root = unique(windows, rules["window"], "微信目标窗口")
        process = process_info(root.process_id())
        if process[2] != self.profile["version"]:
            raise ConnectionChanged(f"微信版本为 {process[2]}，需要重新校验控件配置")
        account_rules = self.profile["account"]
        account_window = root
        if "window" in account_rules:
            account_window = unique(windows, account_rules["window"], "微信账号窗口")
        if account_window.process_id() != root.process_id():
            raise ConnectionChanged("账号和目标窗口分属不同进程")
        visible = field(account_window.descendants(), account_rules, "identity")
        expected = account_rules.get("prefix", "") + self.account
        if visible != expected:
            raise ConnectionChanged("微信账号与当前配置不一致")
        return root, rules, (root.handle, *process, self.account)

    def read_chat(self):
        root, rules, binding = self.root("chat")
        children = root.descendants()
        session_id = field(children, rules, "session_id")
        title = field(children, rules, "session_name")
        records, skipped = [], 0
        for card in children:
            if not select(card, rules["card"]) or not card.is_visible():
                continue
            try:
                controls = card.descendants()
                marker = field(controls, rules, "message_id")
                if not marker or not session_id:
                    raise ValueError("缺少稳定消息或会话标识")
                seconds = read_time(field(controls, rules, "time"), rules)
                actor = field(controls, rules, "author")
                actor_id = field(controls, rules, "author_id", optional=True)
                body = field(controls, rules, "body", optional=True)
                # The UIA adapter does not infer genuine system events from bubble text.
                kind = field(controls, rules, "kind", optional=True) or "text"
                records.append(Record(self.account, session_id, title, actor, actor_id, seconds,
                                      kind, body, "uia", "visible:" + marker, {"capture_scope": "visible"}))
            except (ValueError, ConnectionChanged):
                skipped += 1
        _, _, current = self.root("chat")
        if binding != current:
            raise ConnectionChanged("微信窗口在提取期间已变化")
        identities = {}
        ambiguous = set()
        for record in records:
            prior = identities.setdefault(record.identity, record)
            if record != prior:
                ambiguous.add(record.identity)
        return [record for key, record in identities.items() if key not in ambiguous], skipped + len(ambiguous)

    def read_posts(self):
        binding, posts, skipped, _ = self.inspect_posts()
        return binding, posts, skipped

    def inspect_posts(self):
        root, rules, binding = self.root("moments")
        posts, skipped = [], 0
        for card in root.descendants():
            if not select(card, rules["card"]) or not card.is_visible():
                continue
            try:
                controls = card.descendants()
                author_id = field(controls, rules, "author_id")
                author = field(controls, rules, "author")
                when = read_time(field(controls, rules, "time"), rules)
                body = field(controls, rules, "body", optional=True)
                native_id = field(controls, rules, "post_id", optional=True)
                if not author_id or not author:
                    raise ValueError("缺少发布者标识")
                posts.append((Post(author_id, author, when, body, native_id), card))
            except (ValueError, ConnectionChanged):
                skipped += 1
        _, _, current = self.root("moments")
        if binding != current:
            raise ConnectionChanged("微信窗口在读取期间已变化")
        return binding, [post for post, _ in posts], skipped, rules | {"cards": posts}

    def locate(self, target, expected):
        binding, posts, skipped, rules = self.inspect_posts()
        if binding != expected:
            raise ConnectionChanged("微信窗口、账号或进程已经变化")
        matches = [i for i, post in enumerate(posts) if post.key == target.key]
        if len(matches) != 1 or skipped:
            raise ConnectionChanged("动态已不可见、重复或有未能识别的动态")
        return rules["cards"][matches[0]][1], rules

    def action(self, target, expected, stopped):
        try:
            action, liked = self.read_state(target, expected, stopped)
            if liked:
                return "skipped", "已赞"
            if stopped():
                raise ConnectionChanged("点赞任务已暂停")
            action.invoke()
        except ConnectionChanged:
            raise
        except Exception:
            return "review", "控件操作结果不明，请在微信中复核"
        for _ in range(6):
            if stopped():
                break
            time.sleep(0.25)
            try:
                _, liked = self.read_state(target, expected, stopped)
                if liked:
                    return "done", "已复核为已赞"
            except ConnectionChanged:
                continue
        return "review", "未能复核点赞状态，请在微信中检查"

    def read_state(self, target, expected, stopped):
        card, rules = self.locate(target, expected)
        try:
            return self.state(card, rules)
        except ConnectionChanged:
            if not rules.get("menu"):
                raise
        menu = unique(card.descendants(), rules["menu"], "动态操作菜单")
        if stopped():
            raise ConnectionChanged("点赞任务已暂停")
        menu.invoke()
        card, rules = self.locate(target, expected)
        return self.state(card, rules)

    @staticmethod
    def state(card, rules):
        controls = card.descendants()
        labels = {"like": {"赞", "点赞", "like"}, "unlike": {"取消赞", "取消点赞", "unlike"}}
        matched = [(node, name == "unlike") for name in ("like", "unlike") for node in controls
                   if select(node, rules[name]) and node.element_info.control_type in {"Button", "MenuItem"}
                   and node.window_text().strip().casefold() in labels[name]
                   and node.is_visible() and node.is_enabled()]
        if len(matched) != 1:
            raise ConnectionChanged("点赞状态不明确")
        return matched[0]


class ProcessEntry(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
        ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
        ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
        ("exe", wintypes.WCHAR * 260),
    ]


def process_session(kernel, pid):
    session = wintypes.DWORD()
    if kernel.ProcessIdToSessionId(pid, ctypes.byref(session)):
        return session.value
    return None


def running_clients():
    from pywintypes import error as Win32Error

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessEntry))
    kernel.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessEntry))
    kernel.ProcessIdToSessionId.argtypes = (wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    snapshot = kernel.CreateToolhelp32Snapshot(0x00000002, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    names = {}
    entry = ProcessEntry()
    entry.size = ctypes.sizeof(entry)
    try:
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            if entry.exe.casefold() in WECHAT_EXECUTABLES:
                names[entry.pid] = entry.exe
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
        error = ctypes.get_last_error()
        if error != 18:  # ERROR_NO_MORE_FILES
            raise ctypes.WinError(error)
    finally:
        kernel.CloseHandle(snapshot)
    clients = []
    for pid, filename in names.items():
        client = {"pid": pid, "filename": filename, "session": process_session(kernel, pid), "version": ""}
        try:
            client["version"] = process_info(pid)[2]
        except (OSError, RuntimeError, Win32Error) as exc:
            client["version_error"] = str(exc)
        clients.append(client)
    return process_session(kernel, os.getpid()), clients


def native_windows(pids):
    from pywintypes import error as Win32Error
    import win32gui
    import win32process

    windows = []

    def visit(handle, _):
        try:
            _, pid = win32process.GetWindowThreadProcessId(handle)
            if pid in pids:
                name = win32gui.GetWindowText(handle)
                visible = bool(win32gui.IsWindowVisible(handle))
                if name or visible:
                    windows.append({"pid": pid, "handle": handle, "name": name,
                                    "class_name": win32gui.GetClassName(handle), "visible": visible,
                                    "minimized": bool(win32gui.IsIconic(handle))})
        except Win32Error:
            pass  # The window may close during enumeration.
        return True

    win32gui.EnumWindows(visit, None)
    return windows


def uia_elements(handle):
    from pywinauto import Desktop

    window = Desktop(backend="uia").window(handle=handle).wrapper_object()
    stack = [(window, None)]
    elements = []
    while stack and len(elements) < 1500:
        node, parent = stack.pop()
        idx = len(elements)
        properties = {key: getattr(node.element_info, attribute) for key, attribute in SELECTORS.items()}
        elements.append({"index": idx, "parent": parent, **properties})
        stack.extend((child, idx) for child in reversed(node.children()))
    return elements


def inspect_windows(include_controls=True):
    require_windows()
    current_session, clients = running_clients()
    unlocked = on_unlocked_desktop()
    pids = {client["pid"] for client in clients if client["session"] in (None, current_session)}
    windows = native_windows(pids) if unlocked and pids else []
    if include_controls:
        for window in windows:
            if window["visible"] and not window["minimized"]:
                try:
                    window["elements"] = uia_elements(window["handle"])
                except Exception as exc:
                    window["controls_error"] = str(exc)
    return {"session": current_session, "unlocked": unlocked, "processes": clients, "windows": windows}


def connection_report(info, configured_version=""):
    clients = info["processes"]
    windows = info["windows"]
    lines = []
    if clients:
        descriptions = ((client["filename"], client["version"], client["session"]) for client in clients)
        for filename, version, session in dict.fromkeys(descriptions):
            suffix = " · 位于其他 Windows 会话" if session not in (None, info["session"]) else ""
            lines.append(f"已检测到 {filename} · {version or '版本暂不可读'}{suffix}")
    else:
        lines.append("当前没有检测到微信客户端进程。请在本机启动电脑微信。")
    if not info["unlocked"]:
        lines.append("当前桌面不可用。请解锁 Windows 后检查。")
    elif windows:
        reported = [window for window in windows if window["visible"]] or windows
        for window in reported:
            state = "已最小化" if window["minimized"] else "可见" if window["visible"] else "已隐藏"
            lines.append(f"窗口 {window['name'] or window['class_name']} · {state}")
        if not any(window["visible"] and not window["minimized"] for window in windows):
            lines.append("请从任务栏或托盘恢复微信主窗口。")
        if any(window.get("controls_error") for window in windows):
            lines.append("已找到窗口，但部分无障碍控件无法读取。详情见控件诊断。")
    elif any(client["session"] in (None, info["session"]) for client in clients):
        lines.append("微信进程已启动。请从任务栏或托盘打开主窗口后检查。")
    versions = {client["version"] for client in clients
                if client["version"] and client["session"] in (None, info["session"])}
    if configured_version and versions and configured_version not in versions:
        lines.append(f"控件配置为 {configured_version}，与当前微信版本不符。")
    trees = [window["elements"] for window in windows if "elements" in window]
    if trees and all(element["control_type"] in {"Window", "Pane"} for tree in trees for element in tree):
        lines.append("当前界面只公开了窗口和容器，缺少实时提取或点赞所需的控件。")
    elif not configured_version and any(version.startswith("4.") for version in versions):
        lines.append("窗口检测无需配置。实时提取和点赞需要加载对应版本的控件配置。")
    if versions and not any(version.startswith("4.") for version in versions):
        lines.append("实时提取和点赞需要使用配置已校验的微信 4.x 客户端。")
    return "\n".join(lines)
