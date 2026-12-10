"""Main window: top navigation bar, page stack, live status strip."""
import os
from datetime import datetime

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtGui import QIcon, QKeySequence, QPixmap
from PyQt5.QtWidgets import (
    QButtonGroup, QFrame, QHBoxLayout, QLabel, QMainWindow, QMessageBox, QPushButton,
    QShortcut, QStackedWidget, QVBoxLayout, QWidget
)

from . import theme
from .context import AppContext
from .pages.connection import ConnectionPage
from .pages.detections import DetectionsPage
from .pages.gimbal import GimbalPage
from .pages.preflight import PreflightPage
from .pages.services import ServicesPage
from .pages.terminal import TerminalPage
from .widgets import Pill, StatusItem

ASSETS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets")


class MainWindow(QMainWindow):
    PAGES = [
        ("Connection", ConnectionPage),
        ("Detections", DetectionsPage),
        ("Gimbal", GimbalPage),
        ("Services", ServicesPage),
        ("Pre-flight Check", PreflightPage),
        ("Terminal", TerminalPage),
    ]

    def __init__(self):
        super().__init__()
        self.ctx = AppContext()
        self.setWindowTitle("Unified GCS")
        logo = os.path.join(ASSETS, "logo.png")
        if os.path.exists(logo):
            self.setWindowIcon(QIcon(logo))
        self.resize(1480, 900)
        self.setMinimumSize(1100, 680)
        self.setStyleSheet(theme.STYLESHEET)

        root = QWidget()
        root.setObjectName("Root")
        self.setCentralWidget(root)
        lay = QVBoxLayout(root)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        lay.addWidget(self._build_top_bar(logo))
        self.stack = QStackedWidget()
        lay.addWidget(self.stack, 1)
        lay.addWidget(self._build_status_strip())

        self.pages = []
        for i, (name, cls) in enumerate(self.PAGES):
            page = cls(self.ctx)
            self.pages.append(page)
            self.stack.addWidget(page)
            QShortcut(QKeySequence(f"Ctrl+{i + 1}"), self, activated=lambda i=i: self.open_page(i))

        self.ctx.status.connect(self._on_status)
        self.ctx.navigate.connect(self.open_page)
        self.ctx.jetson_changed.connect(self._refresh_jetson_chip)
        self._refresh_jetson_chip()

        # Detection receiver: the app opens STOPPED; Start / Stop are on the Detections page.
        # While stopped, pairs wait safely on the Jetson (air_transmitter.py keeps them).
        self.ctx.receiver.status_changed.connect(self._on_receiver_status)
        self._on_receiver_status("stopped", "STOPPED")

        self._clock = QTimer(self, timeout=self._tick)
        self._clock.start(1000)
        self._tick()

        start = 0 if not self.ctx.config.jetson() else int(self.ctx.config.get("ui", "last_page", 1) or 0)
        self.open_page(min(max(start, 0), len(self.pages) - 1))
        if self.ctx.config.load_error:
            QTimer.singleShot(300, lambda: QMessageBox.warning(self, "Settings", self.ctx.config.load_error))

    # ------------------------------------------------------------------ layout
    def _build_top_bar(self, logo):
        bar = QFrame()
        bar.setObjectName("TopBar")
        h = QHBoxLayout(bar)
        h.setContentsMargins(16, 0, 16, 0)
        h.setSpacing(4)
        if os.path.exists(logo):
            img = QLabel()
            img.setPixmap(QPixmap(logo).scaled(34, 34, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            h.addWidget(img)
            h.addSpacing(8)
        titles = QVBoxLayout()
        titles.setSpacing(0)
        t = QLabel("Unified GCS")
        t.setObjectName("AppTitle")
        s = QLabel("Detection · Gimbal · Jetson tools")
        s.setObjectName("AppSubtitle")
        titles.addWidget(t)
        titles.addWidget(s)
        h.addLayout(titles)
        h.addSpacing(28)

        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        for i, (name, _) in enumerate(self.PAGES):
            b = QPushButton(name)
            b.setObjectName("NavButton")
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            b.setToolTip(f"{name}  (Ctrl+{i + 1})")
            b.clicked.connect(lambda _=False, i=i: self.open_page(i))
            self.nav_group.addButton(b, i)
            h.addWidget(b)
        h.addStretch(1)
        self.jetson_chip = Pill("JETSON: NOT SET", "idle")
        self.jetson_chip.setCursor(Qt.PointingHandCursor)
        self.jetson_chip.mousePressEvent = lambda e: self.open_page(0)
        h.addWidget(self.jetson_chip, 0, Qt.AlignVCenter)
        return bar

    def _build_status_strip(self):
        strip = QFrame()
        strip.setObjectName("StatusStrip")
        h = QHBoxLayout(strip)
        h.setContentsMargins(16, 6, 16, 6)
        h.setSpacing(22)
        self.status_items = {
            "receiver": StatusItem("Receiver: starting"),
            "images": StatusItem("Images: 0"),
            "video": StatusItem("Camera video: off"),
            "services": StatusItem("Services watched: 0"),
            "preflight": StatusItem("Pre-flight: not run"),
            "terminal": StatusItem("Terminal: closed"),
        }
        for item in self.status_items.values():
            h.addWidget(item)
        h.addStretch(1)
        self.clock = QLabel()
        self.clock.setObjectName("StatusItem")
        h.addWidget(self.clock)
        return strip

    # ------------------------------------------------------------------ behaviour
    def open_page(self, index):
        current = self.stack.currentIndex()
        if current == index and self.nav_group.button(index).isChecked():
            return
        if 0 <= current < len(self.pages) and current != index:
            self.pages[current].on_leave()
        self.stack.setCurrentIndex(index)
        self.nav_group.button(index).setChecked(True)
        self.pages[index].on_enter()
        if self.ctx.config.jetson():
            self.ctx.config.set("ui", "last_page", index)

    def _on_status(self, key, state, text):
        item = self.status_items.get(key)
        if item:
            item.set(state, text)

    def _on_receiver_status(self, state, text):
        mapping = {"linked": "ok", "listening": "info", "error": "error", "stopped": "warn"}
        if state == "stopped":
            text = "STOPPED — press Start on Detections"
        else:
            text = text.title()
        self._on_status("receiver", mapping.get(state, "idle"), f"Receiver: {text}")

    def _refresh_jetson_chip(self):
        p = self.ctx.config.jetson()
        if p:
            self.jetson_chip.set(f"JETSON: {p['username']}@{p['host']}", "ok")
            self.jetson_chip.setToolTip(f"Saved login '{p.get('name', '')}', verified {p.get('verified_at', '')}")
        else:
            self.jetson_chip.set("JETSON: NOT SET — click to add", "warn")
            self.jetson_chip.setToolTip("Open the Connection page to save the Jetson login")

    def _tick(self):
        self.clock.setText(datetime.now().strftime("%Y-%m-%d  %H:%M:%S"))
        rx = self.ctx.receiver
        last = rx.last_rx_time.strftime("%H:%M:%S") if rx.last_rx_time else "—"
        self._on_status("images", "ok" if rx.received_count else "idle",
                        f"Images this run: {rx.received_count}  (last {last})")

    def closeEvent(self, event):
        for page in self.pages:
            try:
                page.shutdown()
            except Exception:
                pass
        self.ctx.receiver.stop(grace_s=3.0)
        self.ctx.streetmap.shutdown()
        event.accept()
