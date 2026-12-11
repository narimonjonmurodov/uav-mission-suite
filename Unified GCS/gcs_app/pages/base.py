"""Base class for every page."""
from PyQt5.QtWidgets import QVBoxLayout, QWidget


class Page(QWidget):
    def __init__(self, ctx, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.root = QVBoxLayout(self)
        self.root.setContentsMargins(24, 20, 24, 20)
        self.root.setSpacing(16)

    def on_enter(self):
        """Called when the page becomes visible."""

    def on_leave(self):
        """Called when the user switches to another page."""

    def shutdown(self):
        """Called once when the app closes: stop threads, close sockets."""
