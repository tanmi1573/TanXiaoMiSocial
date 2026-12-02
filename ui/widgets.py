import html

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QFrame, QHBoxLayout, QHeaderView, QLabel, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout,
)

ROLE = Qt.ItemDataRole.UserRole


def label(text, style="muted"):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setObjectName(style)
    widget.setWordWrap(True)
    return widget


def button(text, callback, primary=False):
    control = QPushButton(text)
    control.clicked.connect(callback)
    control.setProperty("primary", primary)
    return control


def new_table(headers):
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setWordWrap(False)
    table.verticalHeader().hide()
    table.verticalHeader().setDefaultSectionSize(33)
    table.setAlternatingRowColors(True)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    table.horizontalHeader().setStretchLastSection(True)
    widths = {"时间": 142, "提示时间": 142, "会话": 92, "作者": 92, "发送者": 70}
    for index, title in enumerate(headers):
        if title in widths:
            table.horizontalHeader().setSectionResizeMode(index, QHeaderView.ResizeMode.Interactive)
            table.setColumnWidth(index, widths[title])
    return table


def fill(table, rows):
    table.clearContents()
    table.setRowCount(len(rows))
    for index, (cells, key) in enumerate(rows):
        for column, text in enumerate(cells):
            cell = QTableWidgetItem(str(text).replace("\n", " ")[:400])
            cell.setToolTip(html.escape(str(text)[:400]))
            if column == 0:
                cell.setData(ROLE, key)
            table.setItem(index, column, cell)


def actions(*controls):
    layout = QHBoxLayout()
    layout.setSpacing(7)
    for control in controls:
        layout.addWidget(control)
    layout.addStretch()
    return layout


def card(layout):
    frame = QFrame(objectName="card")
    contents = QVBoxLayout(frame)
    contents.setContentsMargins(11, 9, 11, 9)
    contents.setSpacing(7)
    layout.addWidget(frame)
    return contents
