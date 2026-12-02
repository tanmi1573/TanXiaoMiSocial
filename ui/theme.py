from pathlib import Path

from PySide6.QtCore import QDir, Qt
from PySide6.QtGui import QColor, QIcon, QPalette


STYLE = """
QWidget {
    font-family: "Microsoft YaHei UI";
    font-size: 13px;
}
QMainWindow, QWidget#surface { background: #f2f3ed; }
QFrame#appHeader { background: #203c33; border-radius: 12px; }
QLabel#productName { color: #fafcf8; font-size: 19px; font-weight: 700; }
QLabel#accountCaption { color: #e6eee5; }
QFrame#appHeader QComboBox, QFrame#appHeader QPushButton {
    color: #fafcf8; background: #304f42; border-color: #496952;
}
QFrame#appHeader QPushButton:hover { background: #496952; border-color: #94ad96; }
QFrame#appHeader QComboBox:focus { border-color: #94ad96; }
QFrame#navigation, QFrame#card { background: #ffffff; border: 1px solid #d6ded1; border-radius: 11px; }
QFrame#navigation { background: #203c33; border-color: #203c33; }
QFrame#navigation QPushButton {
    text-align: left; padding: 9px 13px; border: 1px solid transparent; background: transparent;
    color: #e6eee5; font-weight: 600;
}
QFrame#navigation QPushButton:hover { background: #304f42; }
QFrame#navigation QPushButton:checked { background: #d9e8d5; color: #233e2c; font-weight: 700; }
QFrame#navigation QPushButton:focus { border-color: #446d50; }
QLabel#section { color: #203c33; font-size: 19px; font-weight: 700; }
QLabel#muted { color: #566557; }
QLabel#taskStatus {
    color: #33583f; background: #eaf0e6; border: 1px solid #d6ded1; border-radius: 6px;
    padding: 6px 9px;
}
QLabel#previewPane {
    color: #566557; background: #f9faf6; border: 1px solid #d6ded1; border-radius: 8px;
}
QDialog, QMessageBox { background: #f2f3ed; }
QStatusBar { background: #f2f3ed; color: #566557; }
QStatusBar::item { border: none; }
QSplitter::handle { background: #d6ded1; }
QLineEdit, QPlainTextEdit, QComboBox, QSpinBox, QListView, QTableView, QTextBrowser {
    background: #ffffff; color: #25392b; border: 1px solid #d6ded1; border-radius: 6px;
    padding: 6px 7px; selection-background-color: #d9e8d5; selection-color: #233e2c;
}
QComboBox { combobox-popup: 0; padding-right: 20px; min-height: 18px; }
QComboBox::drop-down { subcontrol-origin: border; subcontrol-position: right center; width: 24px; border: 0; }
QComboBox::down-arrow, QSpinBox::down-arrow { image: url(controls:down.png); width: 10px; height: 7px; }
QFrame#appHeader QComboBox::down-arrow { image: url(controls:down-light.png); }
QComboBox QAbstractItemView {
    background: #ffffff; color: #25392b; border: 1px solid #a8b7a4; border-radius: 0;
    outline: 0; padding: 3px; selection-background-color: #d9e8d5; selection-color: #233e2c;
}
QComboBox QAbstractItemView::item { padding: 4px 8px; border: none; border-radius: 4px; }
QComboBox QAbstractItemView::item:selected { background: #d9e8d5; color: #233e2c; }
QSpinBox { padding-right: 26px; min-width: 48px; min-height: 20px; }
QSpinBox::up-button, QSpinBox::down-button {
    subcontrol-origin: border; width: 23px; background: #eaf0e6; border-left: 1px solid #d6ded1;
}
QSpinBox::up-button { subcontrol-position: top right; border-top-right-radius: 6px; }
QSpinBox::down-button { subcontrol-position: bottom right; border-bottom-right-radius: 6px; }
QSpinBox::up-button:hover, QSpinBox::down-button:hover { background: #d9e8d5; }
QSpinBox::up-arrow { image: url(controls:up.png); width: 10px; height: 7px; }
QSpinBox QLineEdit { border: 0; padding: 0; background: transparent; }
QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QSpinBox:focus, QListView:focus {
    border-color: #446d50;
}
QListView::item { min-height: 25px; padding: 3px 5px; }
QListView::item:hover:!selected { background: #eaf0e6; }
QPushButton {
    padding: 7px 11px; border: 1px solid #d6ded1; border-radius: 7px;
    background: #ffffff; color: #25392b;
}
QPushButton:hover { background: #eaf0e6; border-color: #94ad96; }
QPushButton:focus { border-color: #446d50; }
QPushButton:pressed { background: #d9e8d5; }
QPushButton:disabled { background: #e5eae1; color: #657566; border-color: #e5eae1; }
QPushButton[primary="true"] { background: #446d50; color: #ffffff; border-color: #446d50; font-weight: 700; }
QPushButton[primary="true"]:hover { background: #33583f; border-color: #33583f; }
QPushButton[primary="true"]:focus { border-color: #233e2c; }
QPushButton[primary="true"]:disabled { background: #94ad96; border-color: #94ad96; }
QCheckBox { color: #25392b; spacing: 6px; }
QCheckBox::indicator { width: 15px; height: 15px; border: 1px solid #859683; border-radius: 3px; background: white; }
QCheckBox::indicator:hover { border-color: #446d50; background: #eaf0e6; }
QCheckBox::indicator:checked { background: #446d50; border-color: #446d50; image: url(controls:check.png); }
QCheckBox::indicator:disabled { border-color: #bcc7b8; background: #e5eae1; }
QTabWidget#workspace::pane { border: 1px solid #d6ded1; background: #f9faf6; border-radius: 11px; }
QTabWidget::pane { border: 1px solid #d6ded1; border-radius: 7px; }
QTabBar::tab { padding: 6px 14px; color: #566557; border-bottom: 2px solid transparent; }
QTabBar::tab:selected { color: #33583f; border-bottom-color: #446d50; font-weight: 700; }
QHeaderView::section {
    background: #eaf0e6; color: #33583f; padding: 6px;
    border: none; border-bottom: 1px solid #d6ded1; font-weight: 600;
}
QTableView { alternate-background-color: #f9faf6; gridline-color: #e5eae1; }
QToolTip { background: #203c33; color: #ffffff; border: 0; padding: 4px 6px; }
"""


def configure_theme(app):
    QDir.addSearchPath("controls", str(Path(__file__).resolve().parents[1] / "assets"))
    app.styleHints().setColorScheme(Qt.ColorScheme.Light)
    app.setStyle("Fusion")
    palette = app.style().standardPalette()
    for role, color in (
        (QPalette.ColorRole.Base, "#ffffff"),
        (QPalette.ColorRole.Button, "#f9faf6"),
        (QPalette.ColorRole.Window, "#f2f3ed"),
        (QPalette.ColorRole.WindowText, "#25392b"),
        (QPalette.ColorRole.Text, "#25392b"),
        (QPalette.ColorRole.ButtonText, "#25392b"),
        (QPalette.ColorRole.Highlight, "#d9e8d5"),
        (QPalette.ColorRole.HighlightedText, "#233e2c"),
    ):
        palette.setColor(QPalette.ColorGroup.Active, role, QColor(color))
        palette.setColor(QPalette.ColorGroup.Inactive, role, QColor(color))
    app.setPalette(palette)


def app_icon():
    return QIcon(str(Path(__file__).resolve().parents[1] / "assets" / "app-icon.png"))
