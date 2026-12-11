"""Terminal page: one click opens an SSH shell on the Jetson using the saved login."""
from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QHBoxLayout, QLabel, QPushButton

from ..terminal_widget import TerminalWidget
from ..widgets import Card, Pill, hint
from .base import Page


class TerminalPage(Page):
    def __init__(self, ctx):
        super().__init__(ctx)
        self.root.setSpacing(10)
        bar = QHBoxLayout()
        title = QLabel("Jetson terminal")
        title.setObjectName("PageTitle")
        bar.addWidget(title)
        bar.addSpacing(12)
        self.pill = Pill("DISCONNECTED", "idle")
        bar.addWidget(self.pill)
        bar.addStretch(1)
        self.btn_connect = QPushButton("Connect")
        self.btn_connect.setObjectName("Primary")
        self.btn_connect.setMinimumWidth(130)
        self.btn_connect.setCursor(Qt.PointingHandCursor)
        self.btn_connect.clicked.connect(self._toggle)
        for text, fn, tip in (("Copy", lambda: self.term.copy(), "Ctrl+Shift+C"),
                              ("Paste", lambda: self.term.paste(), "Ctrl+Shift+V"),
                              ("A−", lambda: self.term.set_font_size(-1), "Smaller text (Ctrl+-)"),
                              ("A+", lambda: self.term.set_font_size(+1), "Bigger text (Ctrl+=)"),
                              ("Clear", lambda: self.term.clear_screen(), "Clear screen")):
            b = QPushButton(text)
            b.setObjectName("Chip")
            b.setToolTip(tip)
            b.setFocusPolicy(Qt.NoFocus)
            b.clicked.connect(fn)
            bar.addWidget(b)
        bar.addSpacing(8)
        bar.addWidget(self.btn_connect)
        self.root.addLayout(bar)

        card = Card()
        card.body.setContentsMargins(4, 4, 4, 4)
        self.term = TerminalWidget()
        self.term.status.connect(self._on_status)
        card.body.addWidget(self.term, 1)
        self.root.addWidget(card, 1)
        self.root.addWidget(hint(
            "Select text with the mouse → Ctrl+Shift+C to copy · Ctrl+Shift+V or middle-click to paste · "
            "Ctrl+C stops the running command · mouse wheel / Shift+PgUp scrolls back · right-click for menu."))
        ctx.jetson_changed.connect(self._refresh_button)
        self._refresh_button()

    def _refresh_button(self):
        has = bool(self.ctx.config.jetson())
        self.btn_connect.setEnabled(has or self.term.is_connected())
        self.btn_connect.setToolTip("" if has else "Save the Jetson login on the Connection page first")

    def _toggle(self):
        if self.term.is_connected():
            self.term.disconnect_ssh()
        else:
            profile = self.ctx.config.jetson()
            if not profile:
                self._on_status("error", "No saved Jetson login — open the Connection page")
                return
            self.term.connect_ssh(profile)
        self._refresh_button()

    def _on_status(self, state, text):
        self.pill.set(text if len(text) < 60 else text[:58] + "…", state)
        connected = self.term.is_connected()
        self.btn_connect.setText("Disconnect" if connected else "Connect")
        self.btn_connect.setObjectName("Stop" if connected else "Primary")
        self.btn_connect.setStyle(self.btn_connect.style())
        self.ctx.set_status("terminal", state if connected else "idle",
                            f"Terminal: {'connected' if connected and state == 'ok' else ('connecting' if connected else 'closed')}")
        self._refresh_button()

    def on_enter(self):
        self.term.setFocus()

    def shutdown(self):
        self.term.shutdown()
