import json
import logging
import os
import sqlite3
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from PySide6.QtCore import QObject, QRunnable, QSettings, QSize, QThreadPool, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QComboBox, QFileDialog, QFormLayout, QFrame, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QMainWindow, QMenu, QMessageBox, QPlainTextEdit, QSystemTrayIcon, QTabWidget, QVBoxLayout, QWidget,
)

from branding import APP_NAME, APP_SLUG
from services.reports import API_PROVIDERS, ApiSummary, Ollama, record_text
from sources.files import preview_file
from storage import Archive, Record, data_dir, timestamp
from ui.archive import ArchivePage, FriendPage
from ui.theme import STYLE, app_icon, configure_theme
from ui.vision import VisualChatPage, VisualMomentsPage
from ui.widgets import actions, button, label

LABELS = {"messages": "聊天记录", "moments": "朋友圈归档"}
LOGGER = logging.getLogger(APP_SLUG)
LOGGER.addHandler(logging.NullHandler())


class TaskSignals(QObject):
    finished = Signal(object, object)


class Task(QRunnable):
    def __init__(self, work, signals, windows):
        super().__init__()
        self.work = work
        self.signals = signals
        self.windows = windows

    def run(self):
        cleanup = None
        try:
            if self.windows and sys.platform == "win32":
                from winrt.runtime import ApartmentType, init_apartment, uninit_apartment

                init_apartment(ApartmentType.MULTI_THREADED)
                cleanup = uninit_apartment
            reply = self.work()
        except Exception as error:
            self.signals.finished.emit(None, error)
        else:
            self.signals.finished.emit(reply, None)
        finally:
            if cleanup:
                cleanup()


class Window(QMainWindow):
    def __init__(self, archive, settings_dir=None, tray_enabled=True):
        super().__init__()
        self.archive = archive
        prefs = (settings_dir or data_dir()) / "settings.ini"
        self.settings = QSettings(str(prefs), QSettings.Format.IniFormat)
        self.busy = False
        self.exiting = False
        self.cancel_report = Event()
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self.pool.setExpiryTimeout(-1)
        self.signals = TaskSignals(self)
        self.signals.finished.connect(self.finished)
        self.setWindowTitle(APP_NAME)
        available = self.screen().availableGeometry()
        self.setMinimumSize(min(820, available.width() - 24), min(440, available.height() - 44))
        self.resize(min(1230, available.width() - 24), min(790, available.height() - 44))
        self.setWindowIcon(app_icon())
        body = QWidget(objectName="surface")
        self.setCentralWidget(body)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(14, 13, 14, 7)
        layout.setSpacing(11)
        header = QFrame(objectName="appHeader")
        top = QHBoxLayout(header)
        top.setContentsMargins(13, 9, 13, 9)
        top.setSpacing(9)
        logo = QLabel()
        logo.setPixmap(self.windowIcon().pixmap(QSize(36, 36), self.devicePixelRatioF()))
        top.addWidget(logo)
        top.addWidget(label(APP_NAME, "productName"), 1)
        top.addWidget(label("归档账号", "accountCaption"))
        self.account_control = QComboBox()
        self.account_control.setMinimumWidth(125)
        self.account_control.setMaximumWidth(210)
        top.addWidget(self.account_control)
        top.addWidget(button("打开数据目录", self.open_folder))
        layout.addWidget(header)
        self.tabs = QTabWidget(objectName="workspace")
        self.messages = ArchivePage(self, "messages")
        self.moments = ArchivePage(self, "moments")
        self.visual_moments = VisualMomentsPage(self)
        self.visual_chat = VisualChatPage(self)
        self.friends = FriendPage(self)
        self.tabs.addTab(self.messages, LABELS["messages"])
        self.tabs.addTab(self.moments, LABELS["moments"])
        self.tabs.addTab(self.visual_moments, "视觉朋友圈")
        self.tabs.addTab(self.visual_chat, "视觉聊天输出")
        self.tabs.addTab(self.friends, "好友核验")
        self.tabs.addTab(self.settings_page(), "设置")
        self.tabs.tabBar().hide()
        workspace = QHBoxLayout()
        workspace.setSpacing(11)
        workspace.addWidget(self.make_navigation())
        workspace.addWidget(self.tabs, 1)
        layout.addLayout(workspace, 1)
        self.tabs.setCurrentWidget(self.visual_moments)
        self.reload_accounts()
        self.account_control.currentIndexChanged.connect(self.account_changed)
        self.refresh()
        self.tray = QSystemTrayIcon(self.windowIcon(), self)
        if tray_enabled and QSystemTrayIcon.isSystemTrayAvailable():
            self.configure_tray()
        self.statusBar().showMessage("就绪 · 可截图预览朋友圈或采集聊天区域")

    def make_navigation(self):
        sidebar = QFrame(objectName="navigation")
        sidebar.setFixedWidth(148)
        menu = QVBoxLayout(sidebar)
        menu.setContentsMargins(8, 9, 8, 9)
        menu.setSpacing(4)
        self.navigation_buttons = QButtonGroup(self)
        for index in (2, 3, 0, 1, 4, 5):
            if index == 0:
                menu.addSpacing(10)
            if index == 4:
                menu.addStretch()
            entry = button(self.tabs.tabText(index), lambda _checked, page=index: self.tabs.setCurrentIndex(page))
            entry.setCursor(Qt.CursorShape.PointingHandCursor)
            entry.setCheckable(True)
            self.navigation_buttons.addButton(entry, index)
            menu.addWidget(entry)
        self.navigation_buttons.button(self.tabs.currentIndex()).setChecked(True)
        self.tabs.currentChanged.connect(self.select_navigation)
        return sidebar

    def select_navigation(self, index):
        if entry := self.navigation_buttons.button(index):
            entry.setChecked(True)
        if self.tabs.currentWidget() is self.moments:
            self.moments.load_recent()

    def settings_page(self):
        page = QWidget()
        container = QVBoxLayout(page)
        container.setContentsMargins(20, 20, 20, 20)
        container.addWidget(label("AI 摘要设置", "section"))
        form = QFormLayout()
        self.provider = QComboBox()
        self.provider.addItems(["Ollama", *API_PROVIDERS])
        self.provider.setCurrentText(str(self.settings.value("summary_provider", "Ollama")))
        self.model = QLineEdit()
        self.endpoint = QLineEdit()
        self.endpoint.setPlaceholderText("https://服务地址/v1")
        self.api_key = QLineEdit()
        self.api_key.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("摘要服务", self.provider)
        form.addRow("模型名称", self.model)
        form.addRow("接口地址", self.endpoint)
        form.addRow("API Key", self.api_key)
        container.addLayout(form)
        self.session_keys = {}
        def select_provider(name):
            remote = name in API_PROVIDERS
            base, default, env = API_PROVIDERS.get(name, ("", "", ""))
            self.settings.setValue("summary_provider", name)
            self.model.setText(str(self.settings.value(self.model_setting(), default)))
            self.model.setPlaceholderText("模型 ID" if remote else "ollama list 显示的名称")
            self.endpoint.setText(str(self.settings.value("summary_custom_url", "")) if name == "自定义" else base)
            self.endpoint.setReadOnly(name != "自定义")
            form.setRowVisible(self.endpoint, remote)
            form.setRowVisible(self.api_key, remote)
            self.api_key.setText(self.session_keys.get(name, ""))
            self.api_key.setPlaceholderText(f"本次运行有效，也可设置 {env}")
        def edit_endpoint(value):
            self.settings.setValue("summary_custom_url", value)
            self.session_keys.pop("自定义", None)
            self.api_key.clear()
        self.provider.currentTextChanged.connect(select_provider)
        self.model.textEdited.connect(lambda v: self.settings.setValue(self.model_setting(), v))
        self.endpoint.textEdited.connect(edit_endpoint)
        self.api_key.textEdited.connect(lambda v: self.session_keys.update({self.provider.currentText(): v}))
        select_provider(self.provider.currentText())
        container.addWidget(label("本地 Ollama 在本机生成摘要。选择 API 服务后，生成摘要会发送筛选记录的正文、作者、时间和会话名。"))
        container.addLayout(actions(button("用示例测试连接", self.test_summary_connection),
                                    button("停止生成报告", self.cancel_report.set)))
        container.addWidget(label("数据文件", "section"))
        container.addWidget(label(str(self.archive.path)))
        container.addStretch()
        return page

    def model_setting(self):
        name = self.provider.currentText()
        return "ollama_model" if name == "Ollama" else f"summary_model/{name}"

    def summary_model(self):
        name = self.provider.currentText()
        if name == "Ollama":
            return Ollama(self.model.text())
        return ApiSummary(name, self.model.text(), self.endpoint.text(), self.api_key.text())

    def test_summary_connection(self):
        model = self.get(self.summary_model)
        if model is None:
            return
        sample = [{"id": "M1", "author": "示例成员", "conversation": "测试会话",
                   "time": "2026-01-01 09:00", "text": "我负责整理会议纪要。"}]
        self.submit(f"正在用虚构消息测试 {model.model}",
                    lambda: model.complete(sample),
                    lambda _: self.message(f"{model.model} 已返回可解析的摘要。"))

    def configure_tray(self):
        menu = QMenu(self)
        menu.addAction(f"打开{APP_NAME}", self.bring_forward)
        menu.addAction("暂停视觉任务", self.pause_vision)
        menu.addAction("退出", self.quit_app)
        self.tray.setContextMenu(menu)
        self.tray.setToolTip(APP_NAME)
        self.tray.activated.connect(lambda reason: self.bring_forward()
                                    if reason == QSystemTrayIcon.ActivationReason.DoubleClick else None)
        self.tray.show()

    def bring_forward(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def pause_vision(self):
        self.visual_moments.pause()
        self.visual_chat.pause()

    @property
    def account(self):
        return self.account_control.currentData() or ""

    def reload_accounts(self):
        previous = self.account or str(self.settings.value("active_account", ""))
        self.account_control.blockSignals(True)
        self.account_control.clear()
        self.account_control.addItem("全部账号", "")
        accounts = self.archive.accounts()
        for account in accounts:
            self.account_control.addItem(account, account)
        self.account_control.setCurrentIndex(max(0, self.account_control.findData(previous)))
        self.account_control.blockSignals(False)
        self.visual_moments.load_accounts(accounts)

    def account_changed(self):
        self.visual_moments.update_account_label()
        self.settings.setValue("active_account", self.account)
        self.visual_moments.invalidate()
        self.refresh(reset=True)

    def refresh(self, reset=False):
        for page in (self.messages, self.moments):
            page.refresh(reset)
            if reset:
                page.display_records([], {"count": 0})
                page.stats = page.report = None
                page.stats_view.clear()
                page.report_view.clear()
        self.friends.refresh()
        if self.tabs.currentWidget() is self.moments:
            self.moments.load_recent()

    def submit(self, status, work, callback, *, windows=False, on_error=None):
        if self.busy or self.exiting:
            self.statusBar().showMessage("已有任务运行中")
            return False
        self.busy = True
        self.task_label = status
        self.on_task_done = callback
        self.on_task_error = on_error
        self.account_control.setDisabled(True)
        self.statusBar().showMessage(status)
        LOGGER.info("%s", status)
        self.pool.start(Task(work, self.signals, windows))
        return True

    @Slot(object, object)
    def finished(self, result, error):
        self.busy = False
        self.account_control.setEnabled(True)
        if self.exiting:
            QTimer.singleShot(0, QApplication.instance().quit)
            return
        self.statusBar().showMessage("就绪")
        if error is not None:
            LOGGER.warning("%s · %s", self.task_label, type(error).__name__)
            if self.on_task_error:
                self.on_task_error(error)
            else:
                self.message(str(error))
        else:
            LOGGER.info("%s · 完成", self.task_label)
            self.on_task_done(result)

    def get(self, work):
        try:
            return work()
        except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error) as error:
            self.message(str(error))
            return None

    def import_files(self):
        paths = QFileDialog.getOpenFileNames(self, "选择聊天或朋友圈导出文件", "", "JSON 导出 (*.json *.jsonl)")[0]
        if not paths:
            return
        account = self.account
        def read():
            return [preview_file(path, account) for path in paths]
        def need_account(error):
            if not account and "文件没有账号标识" in str(error):
                value, ok = QInputDialog.getText(self, "文件所属账号", "请输入这些文件所属的微信号或固定归档名称")
                if ok and value.strip():
                    self.submit("正在读取导出文件", lambda: [preview_file(path, value.strip()) for path in paths],
                                self.confirm_import)
            else:
                self.message(str(error))
        self.submit("正在读取导出文件", read, self.confirm_import, on_error=need_account)

    def confirm_import(self, previews):
        prompt = "\n\n".join(item.description() for item in previews)
        if not self.confirm("预览并确认导入", prompt):
            return
        def work():
            return sum(self.archive.ingest(item.dataset, item.records) for item in previews)
        self.submit("正在写入归档", work, self.after_import)

    def after_import(self, count):
        self.reload_accounts()
        self.refresh()
        self.statusBar().showMessage(f"已归档 · 新增 {count} 条")
        if (page := self.tabs.currentWidget()) in (self.messages, self.moments):
            page.search()
        self.message(f"归档完成，新增 {count} 条。")

    def output(self, name, types="JSON (*.json);;Markdown (*.md)"):
        suffix = Path(name).suffix
        file_types = types.split(";;")
        preferred = next((item for item in file_types if f"*{suffix})" in item), file_types[0])
        path, selected = QFileDialog.getSaveFileName(self, "保存到本机", name, types, preferred)
        if not path:
            return None
        output = Path(path)
        extension = selected.rsplit("*", 1)[-1].rstrip(")")
        return output if output.suffix else output.with_suffix(extension if extension.startswith(".") else suffix)

    def open_folder(self):
        self.get(lambda: os.startfile(str(self.archive.path.parent)))

    def open_context(self, ref):
        rows = self.get(lambda: self.archive.context(ref))
        if not rows:
            return
        parts = []
        for row in rows:
            marker = "▶ " if row["ref"] == ref else ""
            parts.append(f"{marker}{row['ref']}  {row['time']}  {row['actor']}  {row['title']}\n{record_text(row)}")
            if row["details"]:
                parts.append(json.dumps(row["details"], ensure_ascii=False, indent=2))
        self.text_dialog("原文与前后文", "\n\n".join(parts))

    def text_dialog(self, title, content, confirmation=False):
        from PySide6.QtWidgets import QDialog, QDialogButtonBox

        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        dialog.resize(720, 490)
        layout = QVBoxLayout(dialog)
        text = QPlainTextEdit()
        text.setReadOnly(True)
        text.setPlainText(content)
        layout.addWidget(text)
        if not confirmation:
            layout.addLayout(actions(button("复制全部", lambda: QApplication.clipboard().setText(content))))
        flags = QDialogButtonBox.StandardButton
        controls = QDialogButtonBox(flags.Ok | flags.Cancel if confirmation else flags.Close)
        controls.accepted.connect(dialog.accept)
        controls.rejected.connect(dialog.reject)
        layout.addWidget(controls)
        return dialog.exec() == QDialog.DialogCode.Accepted

    def confirm(self, title, content):
        return self.text_dialog(title, content, confirmation=True)

    def message(self, text):
        dialog = QMessageBox(self)
        dialog.setWindowTitle(APP_NAME)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(text)
        dialog.exec()

    def quit_app(self):
        if not self.visual_chat.flush_edits():
            self.bring_forward()
            return
        self.exiting = True
        self.pause_vision()
        self.cancel_report.set()
        if self.busy:
            self.statusBar().showMessage("正在等待当前操作结束")
        else:
            self.tray.hide()
            QApplication.instance().quit()

    def closeEvent(self, event: QCloseEvent):
        event.ignore()
        if self.tray.isVisible() and not self.exiting:
            self.hide()
        else:
            self.quit_app()


def prepare():
    app = QApplication(sys.argv[:1])
    app.setApplicationName(APP_SLUG)
    app.setApplicationDisplayName(APP_NAME)
    configure_theme(app)
    app.setStyleSheet(STYLE)
    app.setWindowIcon(app_icon())
    app.setQuitOnLastWindowClosed(False)
    return app


def run(archive):
    app = prepare()
    handler = RotatingFileHandler(archive.path.parent / "assistant.log", maxBytes=256_000,
                                  backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOGGER.setLevel(logging.INFO)
    LOGGER.addHandler(handler)
    LOGGER.info("启动 · Python %s · %s", sys.version.split()[0], sys.platform)
    main = Window(archive)
    main.show()
    return app.exec()


def smoke_test(windows=False, ocr=False):
    app = prepare()
    with TemporaryDirectory() as temp:
        root = Path(temp)
        archive = Archive(root / "smoke.sqlite3")
        item = Record("test", "test-session", "测试会话", "测试用户", "sender",
                      timestamp("2026-11-30 09:00:00"), "text", "测试消息", "test", "id", {})
        archive.ingest("messages", [item])
        if windows:
            from pywinauto import Desktop

            assert Desktop(backend="uia") is not None
        window = Window(archive, settings_dir=root, tray_enabled=False)
        window.show()
        assert window.tabs.count() == 6
        assert not window.tabs.tabBar().isVisible()
        assert window.windowTitle() == APP_NAME and not window.windowIcon().isNull()
        for index in range(window.tabs.count()):
            window.navigation_buttons.button(index).click()
            assert window.tabs.currentIndex() == index
        window.tabs.setCurrentWidget(window.visual_moments)
        assert window.navigation_buttons.checkedId() == window.tabs.currentIndex()
        assert window.messages.table.columnCount() == 5
        window.messages.scopes.setCurrentRow(0)
        assert window.messages.filters().scopes == ("test-session",)
        filters = window.messages.filters()
        def work():
            if ocr:
                from PIL import Image, ImageDraw, ImageFont

                from sources.vision import WindowsOCR, compact

                image = Image.new("RGB", (360, 120), "white")
                font = ImageFont.truetype("msyh.ttc", 32)
                ImageDraw.Draw(image).text((18, 24), "视觉聊天测试", font=font, fill="black")
                assert "视觉聊天测试" in "".join(compact(line.text) for line in WindowsOCR().lines(image))
            return window.messages.search_result(filters)
        def done(result):
            window.messages.display_records(*result)
            found = window.messages.table.rowCount() == 1 and window.messages.table.item(0, 4).text() == "测试消息"
            app.exit(0 if found else 1)
        QTimer.singleShot(0, lambda: window.submit("正在检查", work, done, windows=ocr,
                                                   on_error=lambda _: app.exit(1)))
        QTimer.singleShot(8000 if ocr else 5000, lambda: app.exit(2))
        return app.exec()
