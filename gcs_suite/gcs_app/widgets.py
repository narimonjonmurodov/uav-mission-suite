"""Small reusable UI pieces."""
from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QMessageBox, QVBoxLayout, QWidget, QSizePolicy
)

from . import theme

STATE_COLORS = {
    "ok": theme.OK,
    "warn": theme.WARN,
    "error": theme.ERR,
    "info": theme.INFO,
    "idle": theme.IDLE,
    "busy": theme.ACCENT,
}


class Dot(QLabel):
    """Coloured status LED."""

    def __init__(self, state="idle", size=10, parent=None):
        super().__init__(parent)
        self._size = size
        self.setFixedSize(size, size)
        self.set_state(state)

    def set_state(self, state):
        color = STATE_COLORS.get(state, state)
        self.setStyleSheet(f"background:{color}; border-radius:{self._size // 2}px;")


class Pill(QLabel):
    """Rounded status badge, e.g. ACTIVE / FAILED."""

    def __init__(self, text="", state="idle", parent=None):
        super().__init__(text, parent)
        self.setAlignment(Qt.AlignCenter)
        self.set(text, state)

    def set(self, text, state="idle"):
        color = STATE_COLORS.get(state, state)
        self.setText(text)
        self.setStyleSheet(
            f"color:{color}; background: {theme.rgba(color, 40)}; border:1px solid {theme.rgba(color, 120)};"
            f"border-radius: 10px; padding: 3px 10px; font-weight:700; font-size:11px;"
        )


class Card(QFrame):
    def __init__(self, title=None, subtitle=None, parent=None, inner=False):
        super().__init__(parent)
        self.setObjectName("InnerCard" if inner else "Card")
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(18, 16, 18, 16)
        self.body.setSpacing(10)
        if title:
            t = QLabel(title)
            t.setObjectName("CardTitle")
            self.body.addWidget(t)
        if subtitle:
            s = QLabel(subtitle)
            s.setObjectName("Hint")
            s.setWordWrap(True)
            self.body.addWidget(s)


class StatusItem(QWidget):
    """Dot + text used in the bottom status strip."""

    def __init__(self, label, parent=None):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        self.dot = Dot("idle", 8)
        self.text = QLabel(label)
        self.text.setObjectName("StatusItem")
        lay.addWidget(self.dot)
        lay.addWidget(self.text)

    def set(self, state, text):
        self.dot.set_state(state)
        self.text.setText(text)


def page_header(title, subtitle):
    w = QWidget()
    lay = QVBoxLayout(w)
    lay.setContentsMargins(0, 0, 0, 4)
    lay.setSpacing(2)
    t = QLabel(title)
    t.setObjectName("PageTitle")
    s = QLabel(subtitle)
    s.setObjectName("PageSubtitle")
    s.setWordWrap(True)
    lay.addWidget(t)
    lay.addWidget(s)
    return w


def section_label(text):
    l = QLabel(text.upper())
    l.setObjectName("SectionLabel")
    return l


def hint(text):
    l = QLabel(text)
    l.setObjectName("Hint")
    l.setWordWrap(True)
    return l


def expanding(widget):
    widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
    return widget


def confirm(parent, title, text, ok_text="Yes", danger=True):
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Warning if danger else QMessageBox.Question)
    box.setWindowTitle(title)
    box.setText(text)
    yes = box.addButton(ok_text, QMessageBox.AcceptRole)
    box.addButton("Cancel", QMessageBox.RejectRole)
    box.setDefaultButton(box.buttons()[-1])  # Cancel is the safe default
    if danger:
        yes.setObjectName("Danger")
    box.exec_()
    return box.clickedButton() is yes
