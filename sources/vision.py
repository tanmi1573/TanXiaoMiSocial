import asyncio
import ctypes
import re
import time
from ctypes import wintypes
from dataclasses import dataclass

from PIL import ImageGrab, ImageOps

from sources.windows import ConnectionChanged, on_unlocked_desktop, process_info


def compact(text):
    return "".join(text.split())


def readable(text):
    return re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", text).strip()


@dataclass(frozen=True)
class TextLine:
    text: str
    left: float
    top: float
    right: float
    bottom: float

    @property
    def center_y(self):
        return (self.top + self.bottom) / 2


class WindowsOCR:
    def __init__(self):
        import winrt.windows.foundation
        import winrt.windows.foundation.collections
        from winrt.windows.globalization import Language
        from winrt.windows.media.ocr import OcrEngine

        self.engine = next((engine for tag in ("zh-Hans-CN", "zh-Hans", "zh-CN", "zh-Hant")
                            if (engine := OcrEngine.try_create_from_language(Language(tag))) is not None), None)
        if self.engine is None:
            raise RuntimeError("Windows 缺少中文 OCR。在「设置 → 时间和语言 → 语言和区域」为中文安装光学字符识别功能。")
        self.max_dimension = OcrEngine.max_image_dimension

    def lines(self, image, *, enlarge=1, grayscale=False):
        from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
        from winrt.windows.storage.streams import Buffer

        ratio = min(enlarge, self.max_dimension / max(image.size))
        prepared = ImageOps.autocontrast(image.convert("L")) if grayscale else image
        if ratio != 1:
            prepared = prepared.resize(tuple(max(1, round(size * ratio)) for size in image.size))
        raw = prepared.convert("RGBA").tobytes("raw", "BGRA")
        buffer = Buffer(len(raw))
        buffer.length = len(raw)
        memoryview(buffer)[:] = raw
        with SoftwareBitmap.create_copy_from_buffer(
            buffer, BitmapPixelFormat.BGRA8, prepared.width, prepared.height
        ) as bitmap:
            async def recognize():
                return await self.engine.recognize_async(bitmap)

            result = asyncio.run(recognize())
        lines = []
        for line in result.lines:
            words = [word.bounding_rect for word in line.words]
            if words and line.text.strip():
                lines.append(TextLine(readable(line.text), min(word.x for word in words) / ratio,
                                      min(word.y for word in words) / ratio,
                                      max(word.x + word.width for word in words) / ratio,
                                      max(word.y + word.height for word in words) / ratio))
        return sorted(lines, key=lambda line: (line.top, line.left))


@dataclass(frozen=True)
class Binding:
    handle: int
    process: tuple
    bounds: tuple
    dpi: int


@dataclass(frozen=True)
class Frame:
    binding: Binding
    image: object

    @property
    def scale(self):
        return self.binding.dpi / 96


class WeChatScreen:
    def __init__(self):
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.user32.SetThreadDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
        self.user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        self.user32.GetDpiForWindow.argtypes = (wintypes.HWND,)
        self.dwm = ctypes.WinDLL("dwmapi", use_last_error=True)
        self.dwm.DwmGetWindowAttribute.argtypes = (wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)

    def binding(self):
        import pywintypes
        import win32gui
        import win32process

        if not on_unlocked_desktop():
            raise ConnectionChanged("请解锁桌面并打开微信窗口")
        active = win32gui.GetForegroundWindow()
        if not active:
            raise ConnectionChanged("请在倒计时结束前将微信窗口切到前台")
        handle = win32gui.GetAncestor(active, 3)
        _, pid = win32process.GetWindowThreadProcessId(handle)
        try:
            process = process_info(pid)
        except (OSError, pywintypes.error, ConnectionChanged) as error:
            raise ConnectionChanged("请在倒计时结束前将微信窗口切到前台") from error
        rect = wintypes.RECT()
        status = self.dwm.DwmGetWindowAttribute(handle, 9, ctypes.byref(rect), ctypes.sizeof(rect))
        bounds = rect.left, rect.top, rect.right, rect.bottom
        if status or rect.right - rect.left < 500 or rect.bottom - rect.top < 400:
            raise ConnectionChanged("请恢复微信窗口并适当放大窗口")
        return Binding(handle, process, bounds, self.user32.GetDpiForWindow(handle) or 96)

    def capture(self, expected=None):
        previous = self.user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        try:
            binding = self.binding()
            if expected and binding != expected:
                raise ConnectionChanged("微信窗口位置、缩放或进程已经变化，请重新预览")
            image = ImageGrab.grab(bbox=binding.bounds, all_screens=True, include_layered_windows=True)
            if self.binding() != binding:
                raise ConnectionChanged("截图时微信窗口发生变化，请重试")
            return Frame(binding, image)
        finally:
            if previous:
                self.user32.SetThreadDpiAwarenessContext(previous)

    def maximize_for_preview(self, stopped):
        import win32con
        import win32gui

        initial = self.capture().binding
        if stopped():
            raise ConnectionChanged("已暂停")
        win32gui.ShowWindow(initial.handle, win32con.SW_MAXIMIZE)
        previous_bounds = None
        for _ in range(12):
            time.sleep(.10)
            if stopped():
                raise ConnectionChanged("已暂停")
            frame = self.capture()
            if (frame.binding.handle, frame.binding.process) != (initial.handle, initial.process):
                raise ConnectionChanged("前台微信窗口已切换，请重新预览")
            if win32gui.IsZoomed(initial.handle) and frame.binding.bounds == previous_bounds:
                return frame
            previous_bounds = frame.binding.bounds
        raise ConnectionChanged("窗口尚未稳定，请调整微信窗口后使用截图预览")

    def wait_for_foreground(self, expected, stopped, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if stopped():
                raise ConnectionChanged("本次操作已暂停")
            try:
                active = self.binding()
            except ConnectionChanged:
                active = None
            if active and (expected is None or active == expected):
                return active
            if active and expected and active.handle == expected.handle:
                raise ConnectionChanged("微信窗口位置或缩放已变化，请重新预览")
            time.sleep(.15)
        raise ConnectionChanged("等待微信窗口切到前台超时")

    def click(self, binding, point, stopped, *, allow_menu_popup=False):
        import win32con

        flags = win32con.MOUSEEVENTF_LEFTDOWN | win32con.MOUSEEVENTF_LEFTUP
        self.mouse_action(binding, point, stopped, flags, 0, allow_menu_popup)

    def scroll_up(self, binding, point, stopped, *, notches=1):
        import win32con

        self.mouse_action(binding, point, stopped, win32con.MOUSEEVENTF_WHEEL, 120 * notches, False)

    def scroll_down(self, binding, point, stopped, *, notches=1):
        import win32con

        self.mouse_action(binding, point, stopped, win32con.MOUSEEVENTF_WHEEL, -120 * notches, False)

    def mouse_action(self, binding, point, stopped, flags, data, allow_menu_popup):
        import win32api
        import win32con
        import win32gui
        import win32process

        previous = self.user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        try:
            if stopped():
                raise ConnectionChanged("本次操作已暂停")
            if self.binding() != binding:
                raise ConnectionChanged("前台微信窗口的位置、缩放或进程发生变化，已停止")
            left, top, right, bottom = binding.bounds
            x, y = left + point[0], top + point[1]
            if not (left <= x < right and top <= y < bottom):
                raise ConnectionChanged("操作位置超出微信窗口")
            handle = win32gui.WindowFromPoint((x, y))
            root = win32gui.GetAncestor(handle, 2) if handle else 0
            owned_menu = root and allow_menu_popup and win32gui.GetWindow(root, win32con.GW_OWNER) == binding.handle
            if root and root != binding.handle and isinstance(allow_menu_popup, tuple):
                # Qt can expose the Moments menu as an unowned top-level popup.
                # Its physical bounds must match the menu verified in this frame.
                expected = tuple(value + offset for value, offset in
                                 zip(allow_menu_popup, (left, top, left, top)))
                tolerance = round(7 * binding.dpi / 96)
                owned_menu = owned_menu or all(abs(a - b) <= tolerance for a, b in
                                               zip(win32gui.GetWindowRect(root), expected))
            if root != binding.handle and not owned_menu:
                raise ConnectionChanged("微信操作位置被其他窗口覆盖")
            if win32process.GetWindowThreadProcessId(handle)[1] != binding.process[0]:
                raise ConnectionChanged("操作位置不属于同一微信进程")
            win32api.SetCursorPos((x, y))
            if stopped():
                raise ConnectionChanged("本次操作已暂停")
            win32api.mouse_event(flags, 0, 0, data, 0)
        finally:
            if previous:
                self.user32.SetThreadDpiAwarenessContext(previous)
