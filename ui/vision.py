import hashlib
from io import BytesIO
from collections import Counter
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from threading import Event

from PIL import Image, ImageOps
from PySide6.QtCore import QPoint, QRect, QSettings, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QLabel, QLineEdit,
    QInputDialog, QListWidget, QMessageBox, QPlainTextEdit, QSizePolicy, QSpinBox, QSplitter, QVBoxLayout, QWidget,
)

from services.visual_chat import (
    MAX_CHAT_SCREENS, ChatPage, apply_time_context, collect_history, conversation_name, export_chat, preview_text,
    recognize_page, suggest_chat_area,
)
from services.visual_moments import (
    MAX_CONTINUOUS_LIKES, LikeCheckpoint, STATUS, archive_card, run_batch, run_continuous, scan,
)
from sources.vision import WeChatScreen, WindowsOCR
from sources.windows import ConnectionChanged
from storage import BEIJING
from ui.widgets import ROLE, actions, button, card, fill, label, new_table


def pixmap(image):
    handle = BytesIO()
    image.save(handle, format="PNG")
    picture = QPixmap()
    picture.loadFromData(handle.getvalue())
    return picture


class VisualTaskPage(QWidget):
    def __init__(self, app):
        super().__init__()
        self.app = app
        self.stopped = Event()

    def pause(self):
        self.stopped.set()

    def at_wechat(self, message, work, done, *, wait_in_worker=False):
        if self.app.busy:
            self.app.statusBar().showMessage("已有任务运行中")
            return
        self.stopped.clear()
        def start():
            if not wait_in_worker and self.stopped.wait(5):
                raise ConnectionChanged("已取消此次操作")
            return work()
        def finish(value):
            self.app.bring_forward()
            done(value)
        def failed(error):
            self.app.bring_forward()
            self.status.setText(str(error))
            if not isinstance(error, ConnectionChanged):
                self.app.message(str(error))
        seconds = 15 if wait_in_worker else 5
        status = message + f"。请在 {seconds} 秒内切换到微信，保持窗口可见。"
        self.status.setText(status)
        self.app.submit(status, start, finish, windows=True, on_error=failed)


class VisualMomentsPage(VisualTaskPage):
    def __init__(self, app):
        super().__init__(app)
        self.frame = None
        self.cards = {}
        self.states = {}
        self.displayed = QPixmap()
        self.account = QComboBox()
        self.account.setMinimumWidth(200)
        self.account.setMaximumWidth(320)
        self.account.currentIndexChanged.connect(
            lambda _: app.settings.setValue("visual_account", self.account.currentData() or ""))
        previous = str(app.settings.value("visual_account", "")).strip()
        if previous:
            app.archive.add_account(previous)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 13, 16, 13)
        layout.setSpacing(8)
        layout.addWidget(label("朋友圈连续点赞", "section"))
        layout.addWidget(label("可先拖动微信窗口边缘调整大小，或最大化预览。点赞期间请保持窗口大小和位置固定。"))
        rules = card(layout)
        self.like_limit = QSpinBox()
        self.like_limit.setRange(1, MAX_CONTINUOUS_LIKES)
        self.like_limit.setValue(10)
        self.like_limit.setSuffix(" 条")
        self.archive_also = QCheckBox("同时归档")
        self.like_mode = QComboBox()
        self.like_mode.addItem("一以贯之：连续点赞", False)
        self.like_mode.addItem("适可而止：每人赞一次", True)
        self.like_mode.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.like_mode.setCurrentIndex(int(app.settings.value("visual_one_per_author", False, type=bool)))
        self.like_mode.currentIndexChanged.connect(
            lambda _: app.settings.setValue("visual_one_per_author", bool(self.like_mode.currentData())))
        self.stop_mode = QComboBox()
        self.stop_mode.addItem("遇到第一条已赞动态即停止", "already")
        self.stop_mode.addItem("到上次点赞位置停止", "checkpoint")
        self.stop_mode.addItem("跳过已赞，继续点赞", "continue")
        self.stop_mode.setCurrentIndex(max(0, self.stop_mode.findData(app.settings.value("visual_stop_mode", "already"))))
        self.stop_mode.currentIndexChanged.connect(
            lambda _: app.settings.setValue("visual_stop_mode", self.stop_mode.currentData()))
        rules.addLayout(actions(label("点赞方式"), self.like_mode, label("本次上限"), self.like_limit))
        rules.addLayout(actions(label("停止方式"), self.stop_mode, self.archive_also))
        rules.addLayout(actions(button("连续下滑点赞", self.like_continuously, True), button("暂停", self.pause),
                                button("最大化微信并预览", lambda: self.preview(maximize=True))))
        archive_tools = card(layout)
        archive_tools.addLayout(actions(label("保存到"), self.account, button("新增账号", self.new_account),
                                        button("查看归档", self.open_archive)))
        archive_tools.addLayout(actions(button("截图预览", self.preview), button("全选预览", lambda: self.table.selectAll()),
                                 button("点赞并归档所选", self.like),
                                 button("仅归档所选", self.save_selected)))
        self.status = label("就绪", "taskStatus")
        layout.addWidget(self.status)
        self.table = new_table(["状态", "显示时间", "发布者", "识别正文"])
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.itemSelectionChanged.connect(self.show_selection)
        self.image = QLabel("选中一条动态查看截图", objectName="previewPane")
        self.image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.image.setMinimumWidth(162)
        split = QSplitter()
        split.setChildrenCollapsible(False)
        split.addWidget(self.table)
        split.addWidget(self.image)
        split.setSizes([590, 270])
        split.setStretchFactor(0, 2)
        split.setStretchFactor(1, 1)
        layout.addWidget(split, 1)

    def load_accounts(self, names):
        preferred = str(self.app.settings.value("visual_account", "")).strip()
        self.account.blockSignals(True)
        self.account.clear()
        self.account.addItem("跟随顶部账号", "")
        for name in names:
            self.account.addItem(name, name)
        self.update_account_label()
        self.account.setCurrentIndex(max(0, self.account.findData(preferred)))
        self.account.blockSignals(False)

    def update_account_label(self):
        self.account.setItemText(0, f"跟随顶部账号（{self.app.account or '本机默认归档'}）")

    def new_account(self):
        name, accepted = QInputDialog.getText(self, "新增归档账号", "本地归档名称（例如：工作号）")
        if not accepted:
            return
        saved = self.app.get(lambda: self.app.archive.add_account(name))
        if saved is not None:
            self.app.reload_accounts()
            self.account.setCurrentIndex(self.account.findData(saved))
            self.status.setText(f"已选择归档账号「{saved}」")

    def archive_account(self):
        return self.account.currentData() or self.app.account or "本机默认归档"

    def invalidate(self):
        self.pause()
        self.frame = None
        self.cards.clear()
        self.states.clear()
        self.table.setRowCount(0)
        self.status.setText("请重新截图预览")

    def pause(self):
        super().pause()
        self.status.setText("本次视觉点赞已暂停")

    def preview(self, *, maximize=False):
        if self.app.busy:
            self.app.statusBar().showMessage("已有任务运行中")
            return
        self.invalidate()
        self.image.setText("选中一条动态查看截图")
        self.displayed = QPixmap()

        def work():
            screen = WeChatScreen()
            frame = screen.maximize_for_preview(self.stopped.is_set) if maximize else screen.capture()
            return frame, scan(frame, WindowsOCR())
        def done(result):
            self.frame, cards = result
            self.cards = {card.key: card for card in cards}
            self.states.clear()
            self.render()
            self.show_selection()
            size = f"微信窗口 {self.frame.image.width} × {self.frame.image.height} 像素"
            self.status.setText(f"{size} · 识别到 {len(cards)} 条完整动态 · 微信 {self.frame.binding.process[2]}"
                                if cards else f"{size} · 未识别到完整动态。请拉高微信窗口或滚动至头像、时间和「···」同时可见。")
        self.at_wechat("准备截图预览", work, done)

    def render(self):
        fill(self.table, [((STATUS.get(self.states.get(key), "待选择"), card.display_time,
                            card.author, card.text or "图片或无可读正文"), key)
                          for key, card in self.cards.items()])

    def selected(self):
        cards = []
        for index in self.table.selectionModel().selectedRows():
            item = self.table.item(index.row(), 0)
            if item and (card := self.cards.get(item.data(ROLE))):
                cards.append(card)
        return cards

    def show_selection(self):
        selected = self.selected()
        if selected and self.frame:
            self.displayed = pixmap(self.frame.image.crop(selected[0].crop))
            self.show_image()
        else:
            self.displayed = QPixmap()
            self.image.setText("选中一条动态查看截图")

    def show_image(self):
        if not self.displayed.isNull():
            self.image.setPixmap(self.displayed.scaled(self.image.size(), Qt.AspectRatioMode.KeepAspectRatio,
                                                       Qt.TransformationMode.SmoothTransformation))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.show_image()

    def selection(self):
        cards = self.selected()
        if not cards or self.frame is None:
            self.app.message("请先截图并选中要处理的动态")
            return None
        return self.archive_account(), self.frame, cards

    def save_selected(self):
        selection = self.selection()
        if selection is None:
            return
        account, frame, cards = selection
        def work():
            return sum(archive_card(self.app.archive, account, frame, card, "archived") for card in cards)
        def done(count):
            for card in cards:
                self.states.setdefault(card.key, "archived")
            self.refresh_archive()
            self.status.setText(f"已归档所选动态 · 新增 {count} 条")
        self.app.submit("正在归档朋友圈截图", work, done)

    def choose_checkpoint_action(self, legacy):
        dialog = QMessageBox(self)
        dialog.setWindowTitle("选择本次停点")
        dialog.setText("上次点赞记录缺少发布时间。" if legacy else "此账号保存的停点无法读取。")
        dialog.setInformativeText("重建时只检查当前屏第一条完整动态，未赞时最多点一次，已赞时直接记录。确认成功后替换此账号的旧停点。")
        rebuild = dialog.addButton("用本屏首条重建", QMessageBox.ButtonRole.AcceptRole)
        locate = dialog.addButton("查找原停点", QMessageBox.ButtonRole.ActionRole) if legacy else None
        dialog.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(rebuild)
        dialog.exec()
        if dialog.clickedButton() == rebuild:
            return "rebuild"
        if locate is not None and dialog.clickedButton() == locate:
            return "locate"
        return "cancel"

    def like_continuously(self):
        if self.app.busy:
            self.app.statusBar().showMessage("已有任务运行中")
            return
        limit = self.like_limit.value()
        archive = self.app.archive if self.archive_also.isChecked() else None
        account = self.account.currentData() or self.app.account
        one_per_author = bool(self.like_mode.currentData())
        scope = hashlib.sha256(account.casefold().encode()).hexdigest()
        checkpoint_key = "visual_like_checkpoints/" + scope
        stop_requested = self.stop_mode.currentData() == "checkpoint"
        stop_on_already = self.stop_mode.currentData() == "already"
        checkpoint = None
        rebuild_stop = False
        if stop_requested:
            self.app.settings.sync()
            checkpoint = LikeCheckpoint.load(self.app.settings.value(checkpoint_key))
            if self.app.settings.contains(checkpoint_key) and (checkpoint is None or not checkpoint.posted_before):
                action = self.choose_checkpoint_action(checkpoint is not None)
                if action == "cancel":
                    return
                rebuild_stop = action == "rebuild"
        detail = (f"助手会在当前朋友圈自动向下浏览，给能确认目标的未赞动态点赞。\n"
                  f"本次最多点击 {limit} 次「赞」。保持微信在前台，可从托盘暂停。")
        if one_per_author:
            detail += "\n本次每位作者最多点一次。"
        if stop_on_already:
            detail += "\n确认遇到本轮开始前已赞的动态时停止。"
        detail += ("\n点击前菜单识别失败时，最多再试两次。仍无法确认就标记待复核，跳过该条并继续下滑。"
                   "\n点击后仍无法确认结果时也会标记待复核，有剩余次数就继续浏览。")
        if checkpoint:
            detail += "\n请从朋友圈顶部开始。时间明确晚于停点的动态会直接点赞；时间相近或旧停点缺少时间时，最多再下滑 8 次核对。遇到停点或更早的动态即停止。"
            if not checkpoint.posted_before:
                detail += "\n当前为旧版停点，首次找到后会自动补记时间。"
        elif stop_requested:
            detail += "\n当前还没有上次停点。本次按设定上限运行，并记录最后一个确认的新赞。"
        if archive is not None:
            account = account or "本机默认归档"
            detail += f"\n\n同时保存到归档账号　{account}"
        if not rebuild_stop and not self.app.confirm("确认开始连续点赞", detail):
            return
        settings_path = self.app.settings.fileName()

        def work():
            result = run_continuous(WeChatScreen(), WindowsOCR(), limit, self.stopped.is_set,
                                    archive=archive, account=account, one_per_author=one_per_author,
                                    stop_at=checkpoint, rebuild_stop=rebuild_stop, stop_on_already=stop_on_already)
            saved = True
            if result.checkpoint:
                settings = QSettings(settings_path, QSettings.Format.IniFormat)
                settings.setValue(checkpoint_key, asdict(result.checkpoint))
                settings.sync()
                saved = settings.status() == QSettings.Status.NoError
            return result, saved

        def done(value):
            result, saved = value
            if result.archived:
                self.refresh_archive()
            counts = Counter(state for _, state in result.outcomes)
            summary = [f"已确认点赞 {counts['liked']} 条"]
            if counts["already"]:
                summary.append(f"原已赞 {counts['already']} 条")
            for state in ("review_clicked", "review"):
                if counts[state]:
                    summary.append(f"{STATUS[state]} {counts[state]} 条")
            if result.extra_presses:
                summary.append(f"复核后补点 {result.extra_presses} 次")
            if result.skipped_authors:
                summary.append(f"每人限额跳过 {result.skipped_authors} 条")
            if archive is not None:
                summary.append(f"已归档 {result.archived} 条（{account}）")
            if result.archive_error:
                summary.append(f"归档错误：{result.archive_error}")
            if not saved:
                summary.append("本次停点未保存")
            elif stop_requested and checkpoint is None and result.checkpoint is None:
                summary.append("本次没有确认的新赞，尚未建立停点")
            self.status.setText(" · ".join([*summary, result.reason]))
            rows = [f"{author} · {STATUS[state]}" for author, state in result.outcomes]
            self.app.text_dialog("连续点赞结果", "\n".join([self.status.text(), *rows]))

        self.at_wechat("准备从本屏重建停点" if rebuild_stop else "准备连续下滑点赞", work, done, wait_in_worker=True)

    def like(self):
        selection = self.selection()
        if selection is None:
            return
        account, frame, cards = selection
        cards = sorted(cards, key=lambda card: card.menu[1])
        listing = "\n".join(f"{card.author} · {card.display_time} · {card.text[:55]}" for card in cards)
        if not self.app.confirm("确认点赞所选动态", f"选中的动态将保存到本地归档「{account}」。\n\n"
                                f"将依次检查选中的 {len(cards)} 条动态并点赞。\n\n{listing}"):
            return
        def work():
            return run_batch(self.app.archive, account, WeChatScreen(), frame,
                             cards, WindowsOCR(), self.stopped.is_set)
        def done(outcomes):
            self.states.update({key: state for key, _, state, _ in outcomes})
            self.refresh_archive()
            counts = Counter(state for _, _, state, _ in outcomes)
            summary = f"已归档 {len(outcomes)} 条"
            status = [f"{STATUS[state]} {counts[state]}"
                      for state in ("liked", "already", "review_clicked", "review", "hidden")
                      if counts[state]]
            self.status.setText(" · ".join([summary, *status]))
            if outcomes:
                self.app.text_dialog("视觉点赞结果", "\n".join(f"{author} · {STATUS[state]} · {note}"
                                                            for _, author, state, note in outcomes))
        self.at_wechat("将先保存所选截图，再依次点赞", work, done, wait_in_worker=True)

    def open_archive(self):
        if self.app.busy:
            return
        account = self.archive_account()
        control = self.app.account_control
        if control.findData(account) < 0:
            if self.app.get(lambda: self.app.archive.add_account(account)) is None:
                return
            self.app.reload_accounts()
        index = control.findData(account)
        if index < 0:
            self.app.message(f"未找到归档账号「{account}」")
            return
        control.setCurrentIndex(index)
        page = self.app.moments
        for edit in (page.start, page.end, page.keyword, page.kind):
            edit.clear()
        page.scopes.clearSelection()
        self.app.tabs.setCurrentWidget(page)

    def refresh_archive(self):
        self.app.reload_accounts()
        self.app.refresh()
        self.render()


class CropCanvas(QWidget):
    def __init__(self, image, default):
        super().__init__()
        self.image = pixmap(image)
        self.bounds = image.size
        self.marked = default
        self.start = None
        self.setMinimumSize(260, 160)
        self.setCursor(Qt.CursorShape.CrossCursor)

    def picture_rect(self):
        size = self.image.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
        return QRect((self.width() - size.width()) // 2, (self.height() - size.height()) // 2,
                     size.width(), size.height())

    def paintEvent(self, _event):
        rect = self.picture_rect()
        with QPainter(self) as painter:
            painter.drawPixmap(rect, self.image)
            selection = self.drag_rect()
            pen = QPen(QColor("#087567"), 3)
            painter.setPen(pen)
            painter.setBrush(QColor(8, 117, 103, 35))
            painter.drawRect(selection)

    def drag_rect(self):
        rect = self.picture_rect()
        width, height = self.bounds
        left, top, right, bottom = self.marked
        return QRect(QPoint(rect.left() + round(left / width * rect.width()),
                            rect.top() + round(top / height * rect.height())),
                     QPoint(rect.left() + round(right / width * rect.width()),
                            rect.top() + round(bottom / height * rect.height())))

    def image_point(self, position):
        rect = self.picture_rect()
        px = min(rect.right() + 1, max(rect.left(), position.x())) - rect.left()
        py = min(rect.bottom() + 1, max(rect.top(), position.y())) - rect.top()
        return (round(px / rect.width() * self.bounds[0]),
                round(py / rect.height() * self.bounds[1]))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.picture_rect().contains(event.position().toPoint()):
            self.start = self.image_point(event.position().toPoint())

    def mouseMoveEvent(self, event):
        if self.start is not None:
            x, y = self.image_point(event.position().toPoint())
            a, b = self.start
            self.marked = min(x, a), min(y, b), max(x, a), max(y, b)
            self.update()

    def mouseReleaseEvent(self, event):
        if self.start is not None:
            self.mouseMoveEvent(event)
            self.start = None


class VisualChatPage(VisualTaskPage):
    def __init__(self, app):
        super().__init__(app)
        self.pages = []
        self.last_area = None
        self.active = -1
        self.saved_id = None
        self.conversation = ""
        self.unsaved = False
        self.save_timer = QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.setInterval(420)
        self.save_timer.timeout.connect(self.save)
        QApplication.instance().aboutToQuit.connect(self.flush_edits)
        self.title = QLineEdit()
        self.title.setPlaceholderText("会话名称，可自动识别")
        self.title.setMaximumWidth(420)
        self.title.textEdited.connect(lambda _: self.queue_save())
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 13, 16, 13)
        layout.setSpacing(8)
        layout.addWidget(label("视觉聊天输出", "section"))
        layout.addWidget(label("按「我」「对方」和时间整理微信聊天，识别结果自动保存到本机。"))
        collection = card(layout)
        self.saved = QComboBox()
        self.saved.setMinimumWidth(145)
        self.saved.setMaximumWidth(340)
        self.load_saved_titles()
        self.saved.activated.connect(self.select_saved)
        conversation = QHBoxLayout()
        conversation.addWidget(label("本机聊天记录"))
        conversation.addWidget(self.saved, 1)
        conversation.addWidget(self.title, 2)
        conversation.addStretch(1)
        collection.addLayout(conversation)
        self.page_limit = QSpinBox()
        self.page_limit.setRange(1, MAX_CHAT_SCREENS)
        self.page_limit.setValue(40)
        self.page_limit.setSuffix(" 屏")
        self.page_limit.setToolTip("本次最大采集屏数，含开始时的第一屏")
        collection.addLayout(actions(button("自动向上读取", lambda: self.capture(automatic=True), True),
                                     label("上限"), self.page_limit, button("暂停", self.pause)))
        layout.addLayout(actions(button("截图当前聊天", self.capture),
                                 button("从截图文件识别", self.open_image), button("导出聊天记录", self.export)))
        self.status = label("等待采集", "taskStatus")
        layout.addWidget(self.status)
        self.listing = QListWidget()
        self.listing.currentRowChanged.connect(self.open_page)
        self.editor = QPlainTextEdit()
        self.editor.setPlaceholderText("这里显示识别出的文字")
        self.editor.textChanged.connect(self.edit_page)
        split = QSplitter()
        split.setChildrenCollapsible(False)
        split.addWidget(self.listing)
        split.addWidget(self.editor)
        split.setSizes([166, 700])
        split.setStretchFactor(1, 1)
        layout.addWidget(split, 1)

    def load_saved_titles(self):
        self.saved.clear()
        self.saved.addItem("新建记录", None)
        for number, title in self.app.archive.visual_chats():
            self.saved.addItem(title, number)
        self.saved.setCurrentIndex(max(0, self.saved.findData(self.saved_id)))

    def select_saved(self, index):
        number = self.saved.itemData(index)
        if number == self.saved_id:
            return
        if not self.flush_edits():
            self.saved.setCurrentIndex(self.saved.findData(self.saved_id))
            return
        stored = self.app.get(lambda: self.app.archive.visual_chat(number)) if number is not None else None
        if number is not None and stored is None:
            self.load_saved_titles()
            return
        self.saved_id = number
        title, self.conversation, pages = stored or ("", "", [])
        self.pages = [ChatPage.load(value) for value in pages]
        self.title.setText(title)
        self.load_saved_titles()
        self.render_pages(0)
        self.status.setText(f"已打开本机记录 · {len(self.pages)} 页" if stored else "等待采集")

    def queue_save(self):
        if self.pages:
            self.unsaved = True
            self.status.setText("校对内容等待保存")
            self.save_timer.start()

    def flush_edits(self):
        self.save_timer.stop()
        return not self.unsaved or self.save()

    def save(self):
        if not self.pages:
            return False
        title = self.title.text().strip() or self.conversation or "未命名聊天记录"
        number = self.app.get(lambda: self.app.archive.save_visual_chat(
            self.saved_id, title, self.conversation, [asdict(page) for page in self.pages]))
        if number is None:
            self.unsaved = True
            self.status.setText("保存失败。校对内容仍在编辑框内，可继续编辑或导出。")
            return False
        self.unsaved = False
        self.status.setText("已保存到本机")
        if number != self.saved_id or self.saved.currentText() != title:
            self.saved_id = number
            self.load_saved_titles()
        return True

    def capture(self, automatic=False):
        limit = self.page_limit.value() if automatic else None

        def work():
            screen = WeChatScreen()
            expected = screen.wait_for_foreground(None, self.stopped.is_set)
            frame = screen.capture(expected)
            area = suggest_chat_area(frame.image, frame.scale)
            name = conversation_name(frame, area, WindowsOCR())
            if name in {"发现", "朋友圈", "视频号", "搜一搜", "通讯录"}:
                raise ValueError("请切换到微信聊天，并打开目标会话")
            return frame, area, name, int(datetime.now(BEIJING).timestamp())

        def preview(result):
            frame, area, name, moment = result
            self.crop(frame.image, moment, "微信窗口截图", frame, limit, area, name)

        self.at_wechat("准备截图当前聊天", work, preview, wait_in_worker=True)

    def open_image(self):
        name = QFileDialog.getOpenFileName(self, "打开聊天截图", "", "图像 (*.png *.jpg *.jpeg *.bmp)")[0]
        if not name:
            return
        def load():
            with Image.open(name) as picture:
                return ImageOps.exif_transpose(picture).convert("RGB")
        image = self.app.get(load)
        if image is not None:
            self.crop(image, int(datetime.now(BEIJING).timestamp()), "截图文件")

    def crop(self, image, captured_at, source, initial=None, limit=None, default=None, name=""):
        w, h = image.size
        pane = default if initial is not None else None
        if default is None:
            default = (0, 0, w, h)
        if self.last_area and self.last_area[:3] == (image.size, source, pane):
            default = self.last_area[3]
        dialog = QDialog(self)
        dialog.setWindowTitle("框选要识别的聊天区域")
        available = self.screen().availableGeometry()
        dialog.resize(min(970, available.width() - 32), min(740, available.height() - 56))
        layout = QVBoxLayout(dialog)
        instruction = "请让框选区域覆盖消息栏的左右边缘及中间时间，避开标题和输入框。"
        if limit is not None:
            instruction += f" 确认后切回同一聊天，自动向上采集最多 {limit} 屏。"
        layout.addWidget(label(instruction))
        canvas = CropCanvas(image, default)
        layout.addWidget(canvas, 1)
        controls = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        controls.accepted.connect(dialog.accept)
        controls.rejected.connect(dialog.reject)
        layout.addWidget(controls)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        area = canvas.marked
        self.last_area = image.size, source, pane, area
        if limit is not None:
            def work():
                screen = WeChatScreen()
                screen.wait_for_foreground(initial.binding, self.stopped.is_set)
                return collect_history(screen, initial, area, WindowsOCR(), limit, self.stopped.is_set, pane=pane)
            self.at_wechat("准备自动向上读取", work, lambda result: self.add_batch(result, name), wait_in_worker=True)
            return
        scale = initial.scale if initial is not None else 1
        self.app.submit("正在识别聊天截图",
                        lambda: recognize_page(image, area, source, captured_at, WindowsOCR(), scale, pane=pane),
                        lambda page: self.add_batch(([page], "已读取当前截图"), name), windows=True)

    def add_batch(self, result, name):
        pages, reason = result
        if not pages:
            self.status.setText(f"没有可保存的聊天文字 · {reason}")
            return
        self.save_timer.stop()
        if name:
            if compact_name(self.conversation) != compact_name(name) and self.conversation:
                if not self.flush_edits():
                    return
                self.saved_id = None
                self.pages = []
                self.title.setText(name)
            self.conversation = name
        if not self.title.text().strip():
            self.title.setText(name or "截图聊天记录")
        positions = {page.key: index for index, page in enumerate(self.pages)}
        insertion = len(self.pages)
        additions = []
        for page in reversed(pages):
            if page.key in positions:
                insertion = positions[page.key]
            else:
                additions.append((insertion, page))
        for index, page in additions:
            self.pages.insert(index, page)
        apply_time_context(self.pages)
        self.render_pages(0)
        count = sum(len(page.entries) for page in self.pages)
        saved = "已保存到本机" if self.save() else "本机保存失败"
        self.status.setText(f"新增 {len(additions)} 页 · 共 {count} 项 · {saved} · {reason}")

    def render_pages(self, index):
        self.listing.blockSignals(True)
        self.listing.clear()
        for number, page in enumerate(self.pages, 1):
            self.listing.addItem(f"第 {number} 页 · {len(page.entries)} 项")
        self.listing.blockSignals(False)
        if self.pages:
            self.listing.setCurrentRow(index)
        else:
            self.open_page(-1)

    def open_page(self, index):
        self.active = index
        self.editor.blockSignals(True)
        self.editor.setPlainText(preview_text(self.pages[index]) if index >= 0 else "")
        self.editor.blockSignals(False)

    def edit_page(self):
        if self.active >= 0:
            self.pages[self.active].edited_text = self.editor.toPlainText()
            self.queue_save()

    def export(self):
        title = self.title.text().strip()
        if not title or not self.pages:
            self.app.message("请填写会话名称并至少采集一页聊天")
            return
        self.flush_edits()
        path = self.app.output("聊天截图记录.md", "Markdown (*.md);;纯文本 (*.txt);;JSON (*.json)")
        if path:
            def work():
                export_chat(path, title, self.pages)
                self.status.setText(f"已导出 {len(self.pages)} 页至 {path}")
            self.app.get(work)


def compact_name(value):
    return "".join(value.split()).casefold()
