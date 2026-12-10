"""
Pre-flight Check page: one button answers "is the vision system really working and is it
really getting valid GPS from the flight controller?" before take-off.

Nothing is installed on the Jetson. Over SSH the app reads run.py's own journal and the
state of your saved services; the camera snapshot is taken directly by this PC over RTSP
(shown only, never saved).
"""
import threading
import time
from datetime import datetime

import cv2
from PyQt5.QtCore import QObject, Qt, pyqtSignal
from PyQt5.QtGui import QImage, QPixmap
from PyQt5.QtNetwork import QAbstractSocket, QNetworkInterface
from PyQt5.QtWidgets import (
    QComboBox, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton,
    QScrollArea, QSizePolicy, QVBoxLayout, QWidget
)

from .. import preflight_logic as logic
from .. import ssh, theme
from ..widgets import Card, Dot, hint, page_header, section_label
from .base import Page

GCS_IP = "192.168.144.20"
ICONS = {"ok": "✔", "error": "✖", "warn": "!", "idle": "–", "busy": "…", "info": "i"}


class CheckRow(QFrame):
    def __init__(self, title):
        super().__init__()
        self.setObjectName("InnerCard")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(12)
        self.icon = QLabel("–")
        self.icon.setFixedSize(28, 28)
        self.icon.setAlignment(Qt.AlignCenter)
        col = QVBoxLayout()
        col.setSpacing(2)
        self.title = QLabel(title)
        self.title.setStyleSheet("font-weight:700; font-size:14px;")
        self.detail = QLabel("Waiting…")
        self.detail.setObjectName("Hint")
        self.detail.setWordWrap(True)
        self.detail.setTextInteractionFlags(Qt.TextSelectableByMouse)
        col.addWidget(self.title)
        col.addWidget(self.detail)
        lay.addWidget(self.icon, 0, Qt.AlignTop)
        lay.addLayout(col, 1)
        self.set("idle", "Not run yet")

    def set(self, state, detail, title=None):
        color = {"ok": theme.OK, "error": theme.ERR, "warn": theme.WARN, "busy": theme.ACCENT,
                 "info": theme.INFO}.get(state, theme.IDLE)
        self.icon.setText(ICONS.get(state, "–"))
        self.icon.setStyleSheet(f"background:{color}; color:#0b0f15; border-radius:14px;"
                                f"font-weight:900; font-size:15px;")
        if title:
            self.title.setText(title)
        self.detail.setText(detail)
        self.state = state


class PreflightRunner(QObject):
    row = pyqtSignal(str, str, str, str)  # key, state, title, detail
    done = pyqtSignal()

    def __init__(self, profile, services, vision, images_dir):
        super().__init__()
        self.profile, self.services, self.vision, self.images_dir = profile, services, vision, images_dir

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _emit(self, *a):
        try:
            self.row.emit(*a)
        except RuntimeError:
            pass

    def _run(self):
        try:
            self._checks()
        finally:
            try:
                self.done.emit()
            except RuntimeError:
                pass

    def _checks(self):
        p = self.profile
        self._emit("ssh", "busy", "Jetson reachable (SSH)", f"Connecting to {p['host']}…")
        try:
            client = ssh.connect(p, timeout=6)
        except Exception as e:  # noqa: BLE001
            self._emit("ssh", "error", "Jetson reachable (SSH)", str(e))
            for key, title in (("services", "Services running"), ("vision", "Vision pipeline (run.py)"),
                               ("fc", "Flight controller link"), ("fix", "GPS fix"),
                               ("sats", "Satellites"), ("pos", "GPS position"),
                               ("pending", "Images waiting on Jetson")):
                self._emit(key, "idle", title, "Not checked — Jetson not reachable.")
            return
        try:
            _, out, _ = ssh.run(client, "hostname; date +%s", timeout=6)
            lines = out.split()
            jetson_now = float(lines[-1]) if lines else time.time()
            self._emit("ssh", "ok", "Jetson reachable (SSH)", f"{p['username']}@{p['host']} ({lines[0] if lines else '?'})")

            # --- services
            if self.services:
                names = " ".join(ssh.q(s) for s in self.services)
                _, out, _ = ssh.run(client, f"systemctl is-active {names}", timeout=8)
                states = out.split()
                bad = [f"{s}: {st}" for s, st in zip(self.services, states) if st != "active"]
                summary = ",  ".join(f"{s} ✔" if st == "active" else f"{s} ✖ {st}"
                                     for s, st in zip(self.services, states))
                self._emit("services", "error" if bad else "ok", "Services running", summary or "—")
            else:
                self._emit("services", "warn", "Services running", "No services saved (add them on the Services page).")

            # --- run.py journal
            if not self.vision:
                self._emit("vision", "error", "Vision pipeline (run.py)",
                           "Choose which service runs run.py (the selector above).")
                for key, title in (("fc", "Flight controller link"), ("fix", "GPS fix"),
                                   ("sats", "Satellites"), ("pos", "GPS position")):
                    self._emit(key, "idle", title, "Not checked.")
            else:
                for key, title in (("vision", "Vision pipeline (run.py)"), ("fc", "Flight controller link")):
                    self._emit(key, "busy", title, "Reading journal…")
                code, out, err = ssh.run(
                    client,
                    f"journalctl -u {ssh.q(self.vision)} -n 400 --no-pager -o short-unix",
                    timeout=12, sudo_password=p.get("password", ""))
                if code != 0 and not out.strip():
                    msg = err.strip().splitlines()[-1] if err.strip() else f"exit code {code}"
                    self._emit("vision", "error", "Vision pipeline (run.py)", f"Cannot read journal: {msg}")
                else:
                    entries = logic.parse_journal(out)
                    status = logic.latest_status(entries)
                    for key, state, title, detail in logic.evaluate(status, jetson_now):
                        if key == "fc" and state == "ok":
                            fc = logic.latest_fc_info(entries)
                            if fc:
                                detail += f"  ·  {fc}"
                        if key == "vision" and state != "ok":
                            errs = logic.recent_errors(entries, jetson_now - 120)
                            if errs:
                                detail += "  ·  Recent: " + "  |  ".join(e[:120] for e in errs)
                        self._emit(key, state, title, detail)

            # --- images waiting on the Jetson
            if self.images_dir:
                _, out, _ = ssh.run(client, f"ls -1 {ssh.q(self.images_dir)} 2>/dev/null | "
                                            f"grep -cE '^[0-9]+\\.txt$' || true", timeout=6)
                try:
                    n = int(out.strip().splitlines()[-1])
                except (ValueError, IndexError):
                    n = -1
                if n < 0:
                    self._emit("pending", "warn", "Images waiting on Jetson", "Could not read the folder.")
                elif n == 0:
                    self._emit("pending", "ok", "Images waiting on Jetson", "0 — everything was delivered.")
                else:
                    self._emit("pending", "warn", "Images waiting on Jetson",
                               f"{n} pair(s) not delivered yet. If this number does not go down, check the "
                               f"transmitter service and that this PC is {GCS_IP}.")
            else:
                self._emit("pending", "idle", "Images waiting on Jetson",
                           "Skipped (optional: set the Jetson images folder on the Connection page).")
        finally:
            client.close()


class SnapshotGrabber(QObject):
    result = pyqtSignal(object, str)  # QImage or None, message

    def __init__(self, url):
        super().__init__()
        self.url = url

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        img, msg = None, ""
        cap = cv2.VideoCapture(self.url, cv2.CAP_FFMPEG)
        try:
            if not cap.isOpened():
                msg = f"Camera stream not reachable ({self.url})"
            else:
                frame, t_end = None, time.monotonic() + 8.0
                for _ in range(15):  # skip first frames (often grey before a key frame)
                    ok, f = cap.read()
                    if ok and f is not None:
                        frame = f
                    if time.monotonic() > t_end:
                        break
                if frame is None:
                    msg = "Stream opened but no frame received"
                else:
                    h, w, _ = frame.shape
                    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                    img = QImage(rgb.data, w, h, 3 * w, QImage.Format_RGB888).copy()
                    msg = f"{w}×{h} frame at {datetime.now().strftime('%H:%M:%S')} (not saved)"
        finally:
            cap.release()
        try:
            self.result.emit(img, msg)
        except RuntimeError:
            pass


class PreflightPage(Page):
    ROWS = [
        ("ssh", "Jetson reachable (SSH)"),
        ("services", "Services running"),
        ("vision", "Vision pipeline (run.py)"),
        ("fc", "Flight controller link"),
        ("fix", "GPS fix"),
        ("sats", "Satellites"),
        ("pos", "GPS position"),
        ("receiver", "Image delivery to this PC"),
        ("pending", "Images waiting on Jetson"),
        ("camera", "Camera snapshot"),
    ]
    REQUIRED = {"ssh", "services", "vision", "fc", "fix", "sats", "pos", "receiver", "camera"}

    def __init__(self, ctx):
        super().__init__(ctx)
        self._busy = 0
        self._runner = None
        self._grabber = None
        self.root.addWidget(page_header(
            "Pre-flight Check",
            "One click before take-off: is run.py running, is it getting valid GPS from the flight "
            "controller, can images reach this PC, and does the camera give a picture?"))

        top = Card()
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.addWidget(QLabel("Service that runs run.py"), 0, 0)
        self.vision_combo = QComboBox()
        self.vision_combo.setMinimumWidth(260)
        self.vision_combo.currentIndexChanged.connect(self._vision_selected)
        grid.addWidget(self.vision_combo, 0, 1)
        grid.addWidget(QLabel("Jetson images folder"), 1, 0)
        self.images_dir_lbl = QLabel()
        self.images_dir_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.images_dir_lbl.setToolTip("Set on the Connection page (one setting for the whole app)")
        grid.addWidget(self.images_dir_lbl, 1, 1)
        self._show_images_dir()
        ctx.images_dir_changed.connect(self._show_images_dir)
        grid.setColumnStretch(2, 1)
        self.btn_run = QPushButton("Run pre-flight check")
        self.btn_run.setObjectName("Primary")
        self.btn_run.setProperty("class", "Big")
        self.btn_run.setStyleSheet("font-size:15px; padding:14px 26px;")
        self.btn_run.setCursor(Qt.PointingHandCursor)
        self.btn_run.clicked.connect(self.run_check)
        grid.addWidget(self.btn_run, 0, 3, 2, 1)
        top.body.addLayout(grid)
        self.root.addWidget(top)

        self.verdict = QLabel("Press “Run pre-flight check”.")
        self.verdict.setAlignment(Qt.AlignCenter)
        self._set_verdict("idle", "NOT CHECKED", "Press “Run pre-flight check”.")
        self.root.addWidget(self.verdict)

        body = QHBoxLayout()
        body.setSpacing(16)
        rows_w = QWidget()
        rows_l = QVBoxLayout(rows_w)
        rows_l.setContentsMargins(0, 0, 6, 0)
        rows_l.setSpacing(8)
        self.rows = {}
        for key, title in self.ROWS:
            r = CheckRow(title)
            self.rows[key] = r
            rows_l.addWidget(r)
        rows_l.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        rows_w.setObjectName("Transparent")
        rows_w.setStyleSheet("QWidget#Transparent { background: transparent; }")
        scroll.viewport().setAutoFillBackground(False)
        scroll.setStyleSheet("QScrollArea { background: transparent; }")
        scroll.setWidget(rows_w)
        body.addWidget(scroll, 3)

        snap = Card("Camera snapshot")
        self.snapshot = QLabel("No snapshot yet")
        self.snapshot.setAlignment(Qt.AlignCenter)
        self.snapshot.setMinimumSize(420, 240)
        self.snapshot.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.snapshot.setStyleSheet("background:#000; border-radius:6px; color:#8b949e;")
        snap.body.addWidget(self.snapshot, 1)
        self.snap_info = hint("Taken directly from the camera by this PC. Shown only, never saved.")
        snap.body.addWidget(self.snap_info)
        body.addWidget(snap, 2)
        self.root.addLayout(body, 1)

        ctx.services_changed.connect(self._fill_services)
        self._fill_services()
        self._snap_img = None

    # ---------------------------------------------------------------- settings
    def _fill_services(self):
        saved = self.ctx.config.get("preflight", "vision_service", "")
        self.vision_combo.blockSignals(True)
        self.vision_combo.clear()
        services = self.ctx.config.services()
        if not services:
            self.vision_combo.addItem("— add services on the Services page —", "")
        else:
            self.vision_combo.addItem("— select —", "")
            for s in services:
                self.vision_combo.addItem(s, s)
            idx = self.vision_combo.findData(saved)
            if idx < 0:  # guess: a name that looks like the vision service
                idx = next((i for i in range(1, self.vision_combo.count())
                            if any(k in self.vision_combo.itemData(i).lower() for k in ("vision", "mission"))), 0)
            self.vision_combo.setCurrentIndex(idx)
        self.vision_combo.blockSignals(False)
        self._vision_selected()

    def _vision_selected(self, *_):
        self.ctx.config.set("preflight", "vision_service", self.vision_combo.currentData() or "")

    # ---------------------------------------------------------------- run
    def _set_verdict(self, state, big, small):
        color = {"ok": theme.OK, "error": theme.ERR, "busy": theme.ACCENT, "warn": theme.WARN}.get(state, theme.IDLE)
        self.verdict.setText(f"<span style='font-size:22px; font-weight:800; color:{color}'>{big}</span>"
                             f"<br><span style='color:{theme.MUTED}'>{small}</span>")
        self.verdict.setStyleSheet(f"background:{theme.rgba(color, 30)}; border:1px solid {theme.rgba(color, 120)};"
                                   f"border-radius:10px; padding:12px;")

    def run_check(self):
        profile = self.ctx.config.jetson()
        if not profile:
            self._set_verdict("error", "NO JETSON LOGIN", "Save the Jetson login on the Connection page first.")
            return
        for key, title in self.ROWS:
            self.rows[key].set("busy", "Checking…", title)
        self.btn_run.setEnabled(False)
        self.btn_run.setText("Checking…")
        self._set_verdict("busy", "CHECKING…", "This takes a few seconds.")
        self.ctx.set_status("preflight", "busy", "Pre-flight: running")
        self._busy = 2

        self._check_receiver()

        self._runner = PreflightRunner(profile, self.ctx.config.services(),
                                       self.vision_combo.currentData() or "",
                                       self.ctx.config.images_dir())
        self._runner.row.connect(self._on_row)
        self._runner.done.connect(self._one_done)
        self._runner.start()

        url = f"rtsp://{self.ctx.config.camera_ip()}:8554/main.264"
        self._grabber = SnapshotGrabber(url)
        self._grabber.result.connect(self._on_snapshot)
        self._grabber.start()

    def _show_images_dir(self):
        path = self.ctx.config.images_dir()
        self.images_dir_lbl.setText(path if path else
                                    f"<span style='color:{theme.MUTED}'>not set — optional, set it on the "
                                    f"Connection page</span>")

    def _check_receiver(self):
        ips = [e.ip().toString() for i in QNetworkInterface.allInterfaces() for e in i.addressEntries()
               if e.ip().protocol() == QAbstractSocket.IPv4Protocol]
        rx = self.ctx.receiver
        problems = []
        if not rx.is_running():
            problems.append("receiving is STOPPED - press Start on the Detections page")
        if GCS_IP not in ips:
            problems.append(f"this PC does not have IP {GCS_IP}")
        if problems:
            msg = "; ".join(problems)
            self.rows["receiver"].set("error", msg[0].upper() + msg[1:] + ".")
        else:
            last = rx.last_rx_time.strftime("%H:%M:%S") if rx.last_rx_time else "none yet"
            self.rows["receiver"].set("ok", f"Listening on TCP {rx.port} at {GCS_IP} · images this run: "
                                            f"{rx.received_count} (last {last})")

    def _on_row(self, key, state, title, detail):
        if key in self.rows:
            self.rows[key].set(state, detail, title)

    def _on_snapshot(self, img, msg):
        if img is None:
            self.rows["camera"].set("error", msg)
            self.snapshot.setText(msg)
            self._snap_img = None
        else:
            self.rows["camera"].set("ok", msg)
            self._snap_img = QPixmap.fromImage(img)
            self._show_snapshot()
        self.snap_info.setText(msg)
        self._one_done()

    def _show_snapshot(self):
        if self._snap_img is not None:
            self.snapshot.setPixmap(self._snap_img.scaled(self.snapshot.size(), Qt.KeepAspectRatio,
                                                          Qt.SmoothTransformation))

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._show_snapshot()

    def _one_done(self):
        self._busy -= 1
        if self._busy > 0:
            return
        self.btn_run.setEnabled(True)
        self.btn_run.setText("Run again")
        failed = [self.rows[k].title.text() for k in self.REQUIRED if self.rows[k].state == "error"]
        warns = [self.rows[k].title.text() for k, _ in self.ROWS if self.rows[k].state == "warn"]
        stamp = datetime.now().strftime("%H:%M:%S")
        if failed:
            self._set_verdict("error", f"NOT READY — {len(failed)} problem(s)",
                              f"Checked {stamp}: " + ", ".join(failed))
            self.ctx.set_status("preflight", "error", f"Pre-flight: NOT READY ({stamp})")
        else:
            note = f" · warnings: {', '.join(warns)}" if warns else ""
            self._set_verdict("ok", "READY FOR FLIGHT", f"All required checks passed at {stamp}{note}")
            self.ctx.set_status("preflight", "ok", f"Pre-flight: READY ({stamp})")
