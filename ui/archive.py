import html
from datetime import datetime, timedelta

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QGridLayout, QInputDialog, QLineEdit, QListWidget, QListWidgetItem,
    QMessageBox, QSplitter, QTabWidget, QTextBrowser, QVBoxLayout, QWidget,
)

from services.reports import (
    ApiSummary, coverage, coverage_text, export_records, record_text, report_markdown, statistics,
    summarize, weekly, write_output,
)
from storage import BEIJING, Filters, show_time
from ui.widgets import ROLE, actions, button, fill, label, new_table


class ArchivePage(QWidget):
    def __init__(self, app, dataset):
        super().__init__()
        self.app, self.dataset = app, dataset
        self.stats = None
        self.report = None
        left = QWidget()
        rail = QVBoxLayout(left)
        rail.setContentsMargins(0, 0, 7, 0)
        rail.addWidget(label("会话" if dataset == "messages" else "作者", "section"))
        self.scopes = QListWidget()
        self.scopes.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.scopes.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        rail.addWidget(self.scopes, 1)
        rail.addWidget(label("未选择时使用全部。按 Ctrl 多选。"))
        rail.addWidget(button("清除选择", self.clear_scope))

        right = QWidget()
        layout = QVBoxLayout(right)
        layout.setContentsMargins(7, 0, 0, 0)
        layout.setSpacing(7)
        bar = QGridLayout()
        bar.setHorizontalSpacing(7)
        bar.setVerticalSpacing(6)
        self.start, self.end, self.keyword, self.kind = QLineEdit(), QLineEdit(), QLineEdit(), QLineEdit()
        for edit in (self.start, self.end):
            edit.setPlaceholderText("YYYY-MM-DD")
            edit.setMaximumWidth(135)
            edit.returnPressed.connect(self.search)
        self.keyword.setPlaceholderText("正文、发送者或会话")
        self.kind.setPlaceholderText("如 text")
        self.kind.setMaximumWidth(100)
        self.keyword.returnPressed.connect(self.search)
        self.kind.returnPressed.connect(self.search)
        for row, column, title, edit in (
            (0, 0, "开始", self.start), (0, 2, "结束", self.end),
            (1, 0, "搜索", self.keyword), (1, 2, "类型", self.kind),
        ):
            bar.addWidget(label(title), row, column)
            bar.addWidget(edit, row, column + 1)
        bar.setColumnStretch(1, 1)
        bar.addWidget(button("筛选", self.search, True), 1, 4)
        layout.addLayout(bar)
        self.info = label("导入 JSON / JSONL 后，按账号、日期和关键词筛选。")
        layout.addWidget(self.info)
        self.views = QTabWidget()
        self.table = new_table(["引用", "时间", "会话" if dataset == "messages" else "作者",
                                "发送者" if dataset == "messages" else "类型", "内容"])
        self.table.cellDoubleClicked.connect(self.detail)
        if dataset == "moments":
            records_page = QWidget()
            records_layout = QVBoxLayout(records_page)
            records_layout.setContentsMargins(0, 0, 0, 0)
            self.delete_button = button("删除选中记录", self.delete_selection)
            self.delete_button.setEnabled(False)
            self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
            self.table.itemSelectionChanged.connect(self.selection_changed)
            records_layout.addWidget(self.table)
            records_layout.addLayout(actions(self.delete_button, label("按 Ctrl 或 Shift 可多选")))
            self.views.addTab(records_page, "记录")
        else:
            self.views.addTab(self.table, "记录")

        stats_page, report_page = QWidget(), QWidget()
        stats_layout, report_layout = QVBoxLayout(stats_page), QVBoxLayout(report_page)
        self.stats_view = QTextBrowser()
        stats_layout.addWidget(self.stats_view, 1)
        stats_layout.addLayout(actions(button("导出统计 JSON", self.save_statistics)))
        self.views.addTab(stats_page, "统计")
        report_menu = [button("生成 AI 摘要", self.ai_report), button("历史报告", self.history),
                       button("导出报告", self.save_report)]
        if dataset == "moments":
            report_menu.insert(0, button("生成文字周报", self.weekly_report, True))
        report_layout.addLayout(actions(*report_menu))
        self.report_view = QTextBrowser()
        self.report_view.setOpenLinks(False)
        self.report_view.anchorClicked.connect(self.open_ref)
        report_layout.addWidget(self.report_view, 1)
        self.views.addTab(report_page, "报告")
        layout.addWidget(self.views, 1)
        menu = [button("导入 JSON", app.import_files), button("导出筛选结果", self.save_records),
                button("查看统计", self.show_stats), button("生成摘要", self.ai_report)]
        if dataset == "moments":
            menu[-1] = button("生成周报", self.weekly_report)
        layout.addLayout(actions(*menu))
        split = QSplitter()
        split.setHandleWidth(4)
        split.addWidget(left)
        split.addWidget(right)
        split.setSizes([148, 790])
        split.setStretchFactor(1, 1)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 13, 16, 13)
        outer.addWidget(label("聊天归档" if dataset == "messages" else "朋友圈归档", "section"))
        outer.addWidget(split, 1)

    def refresh(self, reset=False):
        selected = {item.data(ROLE) for item in self.scopes.selectedItems()} if not reset else set()
        self.scopes.clear()
        for row in self.app.archive.scopes(self.dataset, self.app.account):
            text = f"{row['title']}  ·  {row['count']:,}"
            if not self.app.account:
                text += f"  [{row['account']}]"
            item = QListWidgetItem(text)
            item.setToolTip(text + "\n" + row["account"] + " / " + row["scope"])
            key = (row["account"], row["scope"])
            item.setData(ROLE, key)
            self.scopes.addItem(item)
            item.setSelected(key in selected)

    def load_recent(self):
        filters = self.app.get(self.filters)
        if filters is None:
            return
        rows = self.app.archive.query(self.dataset, filters, limit=751)
        self.display_records(rows[:750], coverage(rows[:750]))
        if len(rows) > 750:
            self.info.setText("显示最近 750 条匹配记录，导出包含全部匹配记录")

    def clear_scope(self):
        self.scopes.clearSelection()
        self.search()

    def filters(self):
        selection = [item.data(ROLE) for item in self.scopes.selectedItems()]
        account = self.app.account
        if not account and selection:
            accounts = {item[0] for item in selection}
            if len(accounts) != 1:
                raise ValueError("请先选择同一账号下的会话或作者，或清除选择查看全部")
            account = accounts.pop()
        result = Filters(account, tuple(row[1] for row in selection), self.start.text().strip(),
                         self.end.text().strip(), self.keyword.text().strip(), self.kind.text().strip())
        result.dates
        return result

    def search(self):
        filters = self.app.get(self.filters)
        if filters is None:
            return
        def done(result):
            self.display_records(result[0], result[1])
        self.app.submit("正在筛选归档", lambda: self.search_result(filters), done)

    def search_result(self, filters):
        records = self.app.archive.query(self.dataset, filters)
        return records[:750], coverage(records)

    def display_records(self, records, info):
        if self.dataset == "moments":
            self.displayed_moments = {row["ref"]: row for row in records}
        fill(self.table, [
            ((r["ref"], r["time"], r["title"], r["actor"] if self.dataset == "messages" else r["kind"],
              record_text(r)), r["ref"])
            for r in records
        ])
        extra = f" · 最近 {len(records)} 条显示在表格，导出包含全部匹配记录" if info["count"] > len(records) else ""
        self.info.setText(coverage_text(info) + extra)
        self.views.setCurrentIndex(0)

    def selection_changed(self):
        count = len(self.table.selectionModel().selectedRows())
        self.delete_button.setEnabled(count > 0)
        self.delete_button.setText(f"删除选中记录（{count}）" if count else "删除选中记录")

    def delete_selection(self):
        if self.app.busy:
            self.app.statusBar().showMessage("请等待当前任务完成后再删除")
            return
        refs = [self.table.item(i.row(), 0).data(ROLE) for i in self.table.selectionModel().selectedRows()]
        if not refs:
            return
        rows = [self.displayed_moments[ref] for ref in refs]
        preview = "\n".join(f"{r['ref']}　{r['actor']}　{r['time']}" for r in rows[:5])
        dialog = QMessageBox(self)
        dialog.setWindowTitle("删除本地朋友圈归档")
        dialog.setText(f"删除选中的 {len(rows)} 条本地记录？")
        dialog.setInformativeText(preview + "\n\n截图文件保留在数据目录。")
        remove = dialog.addButton("删除记录", QMessageBox.ButtonRole.DestructiveRole)
        cancel = dialog.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(cancel)
        dialog.exec()
        if dialog.clickedButton() != remove:
            return
        def done(count):
            self.stats = self.report = None
            self.stats_view.clear()
            self.report_view.clear()
            self.app.reload_accounts()
            self.app.refresh()
            self.app.statusBar().showMessage(f"已删除 {count} 条本地朋友圈记录")
        self.app.submit("正在删除选中的朋友圈记录", lambda: self.app.archive.delete_moments(rows), done)

    def detail(self, index, _column):
        self.app.open_context(self.table.item(index, 0).data(ROLE))

    def open_ref(self, url):
        if url.scheme() == "ref":
            self.app.open_context(url.path())

    def show_stats(self):
        filters = self.app.get(self.filters)
        if filters is None:
            return
        self.app.submit("正在统计归档", lambda: statistics(self.app.archive.query(self.dataset, filters)),
                        self.display_stats)

    def display_stats(self, info):
        self.stats = info
        parts = [f"<h2>{html.escape(coverage_text(info['coverage']))}</h2>"]
        for name, entries in (
            ("发送者" if self.dataset == "messages" else "作者",
             [(f"{r['name']} [{r['account']} / {r['id']}]", r["count"]) for r in info["senders"]]),
            ("会话" if self.dataset == "messages" else "作者归档",
             [(f"{r['name']} [{r['account']} / {r['id']}]", r["count"]) for r in info["sessions"]]),
            ("日期", info["days"].items()), ("时段", info["hours"].items()), ("消息类型", info["types"].items()),
        ):
            cells = "".join(f"<tr><td>{html.escape(key)}</td><td align='right'>{count:,}</td></tr>"
                            for key, count in entries)
            if cells:
                parts.append(f"<h3>{name}</h3><table cellspacing='6' width='92%'>{cells}</table>")
        self.stats_view.setHtml("".join(parts))
        self.views.setCurrentIndex(1)

    def save_statistics(self):
        if self.stats is None:
            self.app.message("请先生成统计")
            return
        path = self.app.output("聊天统计.json", "JSON (*.json)")
        if path:
            self.app.get(lambda: write_output(path, self.stats))

    def save_records(self):
        filters = self.app.get(self.filters)
        if filters is None:
            return
        path = self.app.output("聊天记录.json" if self.dataset == "messages" else "朋友圈归档.json")
        if not path:
            return
        def work():
            rows = self.app.archive.query(self.dataset, filters)
            export_records(self.dataset, rows, path)
            return len(rows)
        self.app.submit("正在导出原文", work, lambda count: self.app.statusBar().showMessage(f"已导出 {count} 条至 {path}"))

    def ai_report(self):
        model = self.app.get(self.app.summary_model)
        if model is None:
            return
        self.request_report(model)

    def weekly_report(self):
        self.request_report(None)

    def request_report(self, model):
        if model is None and not self.start.text().strip() and not self.end.text().strip():
            today = datetime.now(BEIJING).date()
            self.start.setText((today - timedelta(days=6)).isoformat())
            self.end.setText(today.isoformat())
        filters = self.app.get(self.filters)
        if filters is None:
            return
        if isinstance(model, ApiSummary):
            scope = "、".join(filters.scopes) or "全部作者或会话"
            detail = (f"使用 {model.provider} 的 {model.model} 生成摘要。\n"
                      f"接口　{model.url}\n"
                      "发送内容包括记录编号、正文、作者、时间和会话或动态标题。\n\n"
                      f"账号　{filters.account or '全部'}\n范围　{scope}\n"
                      f"日期　{filters.start or '不限'} ～ {filters.end or '不限'}\n"
                      f"关键词　{filters.keyword or '不限'}　类型　{filters.kind or '不限'}")
            if not self.app.confirm("生成 API 摘要", detail):
                return
        self.views.setCurrentIndex(2)
        self.app.cancel_report.clear()
        def work():
            rows = self.app.archive.query(self.dataset, filters)
            report = summarize(rows, model, self.app.cancel_report.is_set) if model else weekly(rows)
            self.app.archive.save_summary(self.dataset, filters, report["model"], report)
            return report
        self.app.submit("正在生成报告", work, self.display_report)

    def display_report(self, report):
        self.report = report
        text = [f"<h2>{html.escape(coverage_text(report['coverage']))}</h2>",
                f"<p>{html.escape(report['model'])}</p>"]
        for name, heading in (("topics", "主题"), ("decisions", "决定"), ("tasks", "待办"),
                              ("representatives", "代表性动态")):
            if name not in report:
                continue
            text.append(f"<h3>{heading}</h3>")
            if not report[name]:
                text.append("<p>无可引用条目</p>")
            for item in report[name]:
                rendered = html.escape(item["text"]).replace("\n", "<br>")
                if name == "tasks":
                    rendered += f" · 负责人 {html.escape(item['owner'])} · 截止 {html.escape(item['deadline'])}"
                refs = "、".join(f"<a href='ref:{html.escape(ref)}'>{html.escape(ref)}</a>" for ref in item["source_ids"])
                text.append(f"<p>{rendered}　{refs}</p>")
                text.extend(f"<p>{html.escape(url)}</p>" for url in item.get("links", []))
        if report.get("excluded"):
            text.append(f"<p>已移除 {report['excluded']} 条缺少有效引用的模型结果。</p>")
        self.report_view.setHtml("".join(text))
        self.views.setCurrentIndex(2)

    def save_report(self):
        if not self.report:
            self.app.message("请先生成或打开报告")
            return
        path = self.app.output("归档报告.md")
        if path:
            self.app.get(lambda: write_output(path, report_markdown(self.report) if path.suffix.lower() == ".md" else self.report))

    def history(self):
        reports = self.app.archive.summaries(self.dataset, self.app.account)
        if not reports:
            self.app.message("尚无历史报告")
            return
        labels = [f"#{r['id']} · {show_time(r['created_at'])} · {r['model']}" for r in reports]
        chosen, ok = QInputDialog.getItem(self, "历史报告", "选择报告", labels, 0, False)
        if ok:
            self.display_report(self.app.archive.summary(reports[labels.index(chosen)]["id"]))


class FriendPage(QWidget):
    def __init__(self, app):
        super().__init__()
        self.app = app
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.addWidget(label("好友关系待核验", "section"))
        layout.addWidget(label("仅列出归档中的微信系统提示。历史提示反映当时的发送状态，当前关系须在微信中核实。"))
        layout.addLayout(actions(button("刷新", self.refresh)))
        self.table = new_table(["会话", "状态", "提示时间", "原文"])
        self.table.cellDoubleClicked.connect(self.detail)
        layout.addWidget(self.table, 1)

    def refresh(self):
        evidence = self.app.archive.evidence(self.app.account)
        rows = [((r["title"], r["status"], r["time"], r["body"]), r["ref"]) for r in evidence]
        found = {(r["account"], r["scope"]) for r in evidence}
        rows.extend(((r["title"], "未核实", "", ""), "") for r in self.app.archive.scopes("messages", self.app.account)
                    if not r["scope"].endswith("@chatroom") and (r["account"], r["scope"]) not in found)
        fill(self.table, rows)

    def detail(self, row, _column):
        ref = self.table.item(row, 0).data(ROLE)
        if ref:
            self.app.open_context(ref)
