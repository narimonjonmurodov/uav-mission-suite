"""
Detections page = the original GroundControlStation UI (same features),
connected to the fixed DatalinkReceiver (Start / Stop on this page; the app opens stopped).
"""
import os
from datetime import datetime

from PyQt5.QtCore import QFileSystemWatcher, QRectF, Qt, QTimer, pyqtSignal, QUrl
from PyQt5.QtGui import QColor, QCursor, QDesktopServices, QPainter, QPixmap
from PyQt5.QtWidgets import (
    QCheckBox, QComboBox, QFrame, QGraphicsPixmapItem, QGraphicsScene, QGraphicsView,
    QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPlainTextEdit, QPushButton,
    QSplitter, QVBoxLayout, QWidget
)

from .. import jetson_images, ssh, theme
from ..config import data_dir
from ..street_window import StreetMapWindow
from ..tasks import run_task
from ..receiver import parse_txt_file
from ..widgets import Card, Pill, confirm, section_label
from .base import Page


class ZoomableImageViewer(QGraphicsView):
    zoom_changed = pyqtSignal(float)

    def __init__(self):
        super().__init__()
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self._pixmap_item = QGraphicsPixmapItem()
        self._pixmap_item.setTransformationMode(Qt.SmoothTransformation)
        self._scene.addItem(self._pixmap_item)
        self.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        self.setDragMode(QGraphicsView.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.AnchorUnderMouse)
        self.setBackgroundBrush(QColor("#06090d"))
        self.setFrameShape(QFrame.NoFrame)
        self._current_zoom = 1.0

    def set_image(self, jpg_path):
        if not jpg_path or not os.path.exists(jpg_path):
            self._pixmap_item.setPixmap(QPixmap())
            return
        pixmap = QPixmap(jpg_path)
        if not pixmap.isNull():
            self._pixmap_item.setPixmap(pixmap)
            self._scene.setSceneRect(QRectF(pixmap.rect()))
            self.fit_to_window()

    def fit_to_window(self):
        if not self._pixmap_item.pixmap().isNull():
            self.resetTransform()
            self.fitInView(self._pixmap_item, Qt.KeepAspectRatio)
            self._current_zoom = 1.0
            self.zoom_changed.emit(self._current_zoom)

    def scale_by(self, factor):
        if not self._pixmap_item.pixmap().isNull():
            new_zoom = self._current_zoom * factor
            if 0.5 <= new_zoom <= 20.0:
                self.scale(factor, factor)
                self._current_zoom = new_zoom
                self.zoom_changed.emit(self._current_zoom)

    def wheelEvent(self, event):
        self.scale_by(1.25 if event.angleDelta().y() > 0 else 0.8)

    def mouseDoubleClickEvent(self, event):
        self.fit_to_window()
        super().mouseDoubleClickEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if abs(self._current_zoom - 1.0) < 1e-6:
            self.fit_to_window()


class DetectionsPage(Page):
    def __init__(self, ctx):
        super().__init__(ctx)
        self.base_dir = data_dir()
        os.makedirs(self.base_dir, exist_ok=True)
        self.captures = {}
        self._coords = {}            # seq_id -> (lat, lon), parsed once (map dots never re-read files)
        self.current_coords = None
        self.current_seq_id = None
        self._map_window = None
        self.active_session_dir = None
        self._receiving = False      # app opens STOPPED (pairs wait on the Jetson)
        self._rx_busy = False        # Start/Stop in progress
        self._queue_busy = False     # Check/Clear SSH command in progress

        self._build_ui()

        self._sync_timer = QTimer(self)
        self._sync_timer.setSingleShot(True)
        self._sync_timer.timeout.connect(self._sync_folder_state)
        self.watcher = QFileSystemWatcher(self)
        self.watcher.directoryChanged.connect(self.trigger_sync)

        self._populate_sessions_dropdown()
        rx = ctx.receiver
        rx.capture_ready.connect(self.on_live_capture_received)
        rx.status_changed.connect(self._on_link_status)
        rx.log.connect(self._append_log)
        if self.active_session_dir:
            self._sync_folder_state()

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        self.root.setSpacing(12)
        header = QFrame()
        header.setObjectName("Card")
        h = QHBoxLayout(header)
        h.setContentsMargins(16, 10, 16, 10)
        title = QLabel("Human detections")
        title.setObjectName("CardTitle")
        h.addWidget(title)
        h.addSpacing(18)
        h.addWidget(section_label("Session"))
        self.session_selector = QComboBox()
        self.session_selector.setMinimumWidth(260)
        self.session_selector.currentIndexChanged.connect(self.on_session_changed)
        h.addWidget(self.session_selector)
        btn_folder = QPushButton("Open folder")
        btn_folder.setObjectName("Chip")
        btn_folder.clicked.connect(self._open_folder)
        h.addWidget(btn_folder)
        h.addStretch(1)
        self.auto_select_cb = QCheckBox("Auto-display latest")
        self.auto_select_cb.setChecked(True)
        h.addWidget(self.auto_select_cb)
        h.addSpacing(12)
        self.link_badge = Pill("STOPPED", "warn")
        h.addWidget(self.link_badge)
        self.root.addWidget(header)
        self.root.addWidget(self._build_control_bar())

        splitter = QSplitter(Qt.Horizontal)

        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.addWidget(section_label("Detection log"))
        self.capture_list = QListWidget()
        self.capture_list.currentItemChanged.connect(self.on_item_selected)
        ll.addWidget(self.capture_list, 1)
        self.count_label = QLabel("0 images")
        self.count_label.setObjectName("Hint")
        ll.addWidget(self.count_label)

        center = Card()
        self.viewer = ZoomableImageViewer()
        toolbar = QHBoxLayout()
        for text, fn in (("Zoom +", lambda: self.viewer.scale_by(1.3)),
                         ("Zoom −", lambda: self.viewer.scale_by(0.77)),
                         ("Fit", self.viewer.fit_to_window)):
            b = QPushButton(text)
            b.setObjectName("Chip")
            b.clicked.connect(fn)
            toolbar.addWidget(b)
        toolbar.addStretch(1)
        self.zoom_label = QLabel("1.0×  ·  wheel = zoom, drag = pan, double-click = fit")
        self.zoom_label.setObjectName("Hint")
        toolbar.addWidget(self.zoom_label)
        self.viewer.zoom_changed.connect(
            lambda z: self.zoom_label.setText(f"{z:.1f}×  ·  wheel = zoom, drag = pan, double-click = fit"))
        center.body.addLayout(toolbar)
        center.body.addWidget(self.viewer, 1)

        right = Card("Aircraft GPS telemetry")
        self.lbl_id = QLabel("Capture: —")
        self.lbl_time = QLabel("Time: —")
        self.lbl_conf = QLabel("AI confidence: —")
        self.lbl_alt = QLabel("Altitude: —")
        self.lbl_hdg = QLabel("Heading: —")
        self.lbl_gps = Pill("GPS —", "idle")
        for lbl in (self.lbl_id, self.lbl_time, self.lbl_conf, self.lbl_alt, self.lbl_hdg):
            lbl.setWordWrap(True)
            right.body.addWidget(lbl)
        right.body.addWidget(self.lbl_gps, 0, Qt.AlignLeft)
        right.body.addWidget(section_label("Coordinates"))
        self.btn_coords_link = QPushButton("NO DATA")
        self.btn_coords_link.setStyleSheet(
            f"text-align:left; font-family:{theme.MONO}; font-size:13px; padding:10px;"
            f"background:#06090d; border:1px solid {theme.ACCENT}; color:#93c5fd;")
        self.btn_coords_link.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_coords_link.setToolTip("Open this image's position in the offline map (no internet needed)")
        self.btn_coords_link.clicked.connect(lambda: self.open_offline_map())
        self.btn_coords_link.setEnabled(False)
        right.body.addWidget(self.btn_coords_link)
        self.btn_offline_map = QPushButton("Offline map")
        self.btn_offline_map.setObjectName("Primary")
        self.btn_offline_map.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_offline_map.setToolTip("Open THIS image's position in the built-in offline map (no internet needed)")
        self.btn_offline_map.clicked.connect(lambda: self.open_offline_map())  # not clicked(bool)->activate
        self.btn_offline_map.setEnabled(False)
        right.body.addWidget(self.btn_offline_map)
        right.body.addWidget(section_label("Raw .txt"))
        self.lbl_raw_txt = QPlainTextEdit()
        self.lbl_raw_txt.setObjectName("LogView")
        self.lbl_raw_txt.setReadOnly(True)
        self.lbl_raw_txt.setMaximumHeight(190)
        right.body.addWidget(self.lbl_raw_txt)
        right.body.addWidget(section_label("Datalink log"))
        self.link_log = QPlainTextEdit()
        self.link_log.setObjectName("LogView")
        self.link_log.setReadOnly(True)
        self.link_log.setMaximumBlockCount(300)
        right.body.addWidget(self.link_log, 1)

        splitter.addWidget(left)
        splitter.addWidget(center)
        splitter.addWidget(right)
        splitter.setSizes([280, 760, 380])
        splitter.setChildrenCollapsible(False)
        self.root.addWidget(splitter, 1)

    def _build_control_bar(self):
        bar = QFrame()
        bar.setObjectName("Card")
        h = QHBoxLayout(bar)
        h.setContentsMargins(16, 8, 16, 8)
        h.setSpacing(8)
        h.addWidget(section_label("Receiving"))
        self.btn_rx_start = QPushButton("▶  Start")
        self.btn_rx_start.setObjectName("Success")
        self.btn_rx_start.setToolTip("Start receiving N.jpg + N.txt from the Jetson into a NEW session folder")
        self.btn_rx_start.clicked.connect(self.start_receiving)
        self.btn_rx_stop = QPushButton("■  Stop")
        self.btn_rx_stop.setObjectName("Danger")
        self.btn_rx_stop.setToolTip("Pause receiving. New pairs wait safely on the Jetson until you press Start.\n"
                                    "A pair that is arriving right now is finished first.")
        self.btn_rx_stop.clicked.connect(self.stop_receiving)
        for b in (self.btn_rx_start, self.btn_rx_stop):
            b.setCursor(QCursor(Qt.PointingHandCursor))
            h.addWidget(b)
        self.rx_state_lbl = QLabel()
        h.addSpacing(6)
        h.addWidget(self.rx_state_lbl)
        h.addStretch(1)
        h.addWidget(section_label("Jetson queue"))
        self.queue_lbl = QLabel("— press Check")
        self.queue_lbl.setToolTip("Pairs still waiting in the Jetson images folder (not delivered yet)")
        h.addWidget(self.queue_lbl)
        self.btn_queue_check = QPushButton("⟳  Check")
        self.btn_queue_check.setObjectName("Chip")
        self.btn_queue_check.setToolTip("Ask the Jetson once (one small SSH command) how many pairs are waiting")
        self.btn_queue_check.clicked.connect(self.check_queue)
        self.btn_queue_clear = QPushButton("Clear…")
        self.btn_queue_clear.setObjectName("Danger")
        self.btn_queue_clear.clicked.connect(self.clear_queue)
        for b in (self.btn_queue_check, self.btn_queue_clear):
            b.setCursor(QCursor(Qt.PointingHandCursor))
            h.addWidget(b)
        self._update_rx_controls()
        return bar

    # ------------------------------------------------------------------ start / stop / clear
    def _update_rx_controls(self):
        busy = self._rx_busy
        self.btn_rx_start.setEnabled(not busy and not self._receiving)
        self.btn_rx_stop.setEnabled(not busy and self._receiving)
        if not busy:
            self.btn_rx_start.setText("▶  Start")
            self.btn_rx_stop.setText("■  Stop")
        if self._receiving:
            self.rx_state_lbl.setText(f"<b style='color:{theme.OK}'>RECEIVING</b>")
        else:
            self.rx_state_lbl.setText(f"<b style='color:{theme.WARN}'>STOPPED</b>"
                                      f"<span style='color:{theme.MUTED}'> — pairs wait on the Jetson</span>")
        self.btn_queue_check.setEnabled(not self._queue_busy)
        can_clear = not self._queue_busy and not self._receiving and not busy
        self.btn_queue_clear.setEnabled(can_clear)
        self.btn_queue_clear.setToolTip(
            "Delete all waiting N.jpg / N.txt pairs in the Jetson images folder (asks first)"
            if can_clear else "Press Stop first - Clear only works while receiving is stopped")

    def start_receiving(self):
        if self._receiving or self._rx_busy:
            return
        self.ctx.receiver.start()
        self._receiving = True
        self._local_log("Start pressed: receiving into a new session (folder appears with the first pair)")
        self._update_rx_controls()

    def stop_receiving(self):
        if not self._receiving or self._rx_busy:
            return
        self._rx_busy = True
        self.btn_rx_stop.setText("Stopping…")
        self._update_rx_controls()
        run_task(self.ctx.receiver.stop, self._after_stop)

    def _after_stop(self, _res, err):
        self._rx_busy = False
        self._receiving = False
        if err is not None:
            self._local_log(f"Stop problem: {type(err).__name__}: {err}")
        self._update_rx_controls()

    def _queue_job(self, fn, on_done):
        profile = self.ctx.config.jetson()
        path = self.ctx.config.images_dir()
        if not profile:
            self._queue_msg("error", "No Jetson login — save it on the Connection page")
            return
        if not path:
            self._queue_msg("error", "Jetson images folder not set — set it on the Connection page")
            return
        self._queue_busy = True
        self._update_rx_controls()
        run_task(fn, lambda res, err: self._queue_done(on_done, res, err), profile, path)

    def _queue_done(self, on_done, res, err):
        self._queue_busy = False
        self._update_rx_controls()
        if err is not None:
            msg = str(err) if isinstance(err, (ssh.SSHError, jetson_images.FolderError)) \
                else f"{type(err).__name__}: {err}"
            self._queue_msg("error", msg)
            self._local_log(f"Jetson queue: {msg}")
            return
        on_done(res)

    def _queue_msg(self, state, text):
        color = {"ok": theme.OK, "warn": theme.WARN, "error": theme.ERR}.get(state, theme.MUTED)
        self.queue_lbl.setText(f"<span style='color:{color}'>{text}</span>")

    def check_queue(self):
        if self._queue_busy:
            return
        self.queue_lbl.setText("checking…")
        self._queue_job(jetson_images.inspect, self._show_queue)

    def _show_queue(self, res):
        self._queue_msg("ok" if res.get("pairs", 0) == 0 else "warn",
                        f"{jetson_images.describe(res)}  ({datetime.now().strftime('%H:%M:%S')})")

    def clear_queue(self):
        if self._queue_busy or self._receiving or self._rx_busy:
            return
        self.queue_lbl.setText("checking folder…")
        # 1) check the folder still exists and count, 2) ask, 3) delete
        self._queue_job(jetson_images.inspect, self._confirm_clear)

    def _confirm_clear(self, res):
        self._show_queue(res)
        total = res.get("pairs", 0) * 2 + res.get("orphan_jpg", 0) + res.get("orphan_txt", 0) + res.get("tmp", 0)
        if total == 0:
            self._queue_msg("ok", "Nothing to clear — the Jetson images folder has no captures")
            return
        path = self.ctx.config.images_dir()
        lines = [f"Delete everything waiting in the Jetson images folder?\n\n{path}\n",
                 f"•  {res.get('pairs', 0)} pairs (N.jpg + N.txt), {jetson_images.human_size(res.get('bytes', 0))}"]
        if res.get("orphan_jpg") or res.get("orphan_txt"):
            lines.append(f"•  {res.get('orphan_jpg', 0) + res.get('orphan_txt', 0)} incomplete file(s) "
                         f"(image without .txt / .txt without image)")
        if res.get("tmp"):
            lines.append(f"•  {res['tmp']} temporary file(s) from run.py (kept if newer than 60 s)")
        lines.append("\nThese pairs were NOT delivered to this PC. This cannot be undone.\n"
                     "Other files in the folder are not touched.")
        if not confirm(self, "Clear Jetson images", "\n".join(lines), ok_text="Delete on Jetson"):
            self._show_queue(res)
            return
        if self._receiving or self._rx_busy:   # Start was pressed while the dialog was open
            self._queue_msg("warn", "Not cleared — receiving was started")
            return
        self.queue_lbl.setText("deleting…")
        self._queue_job(jetson_images.clear, self._after_clear)

    def _after_clear(self, res):
        msg = f"Deleted {res.get('deleted', 0)} file(s) on the Jetson"
        if res.get("failed"):
            msg += f", {res['failed']} could not be deleted (permission?)"
        if res.get("kept_tmp"):
            msg += f", {res['kept_tmp']} new temp file(s) kept"
        self._queue_msg("warn" if res.get("failed") else "ok", msg)
        self._local_log(f"{msg} ({self.ctx.config.images_dir()})")

    # ------------------------------------------------------------------ receiver hooks
    def _on_link_status(self, state, text):
        self.link_badge.set(text, {"linked": "ok", "listening": "info", "error": "error",
                                   "stopped": "warn"}.get(state, "idle"))

    def _append_log(self, text):
        self.link_log.appendPlainText(text)

    def _local_log(self, text):
        self._append_log(f"{datetime.now().strftime('%H:%M:%S')}  {text}")

    # ------------------------------------------------------------------ sessions / list
    def _update_watched_directory(self, folder_path):
        current = self.watcher.directories()
        if current:
            self.watcher.removePaths(current)
        if folder_path and os.path.exists(folder_path):
            self.watcher.addPath(folder_path)

    def _populate_sessions_dropdown(self):
        self.session_selector.blockSignals(True)
        self.session_selector.clear()
        sessions = sorted(
            (d for d in os.listdir(self.base_dir)
             if d.startswith("session_") and os.path.isdir(os.path.join(self.base_dir, d))),
            reverse=True)
        for s in sessions:
            self.session_selector.addItem(s, os.path.join(self.base_dir, s))
        if self.session_selector.count() > 0:
            self.session_selector.setCurrentIndex(0)
            self.active_session_dir = self.session_selector.currentData()
            self._update_watched_directory(self.active_session_dir)
        self.session_selector.blockSignals(False)

    def _item_label(self, seq_id, info):
        lat, lon = info.get("latitude", "N/A"), info.get("longitude", "N/A")
        return f"#{seq_id}   {lat}, {lon}"

    def on_live_capture_received(self, session_name, seq_id, jpg_path, txt_path, parsed_info):
        session_dir = os.path.join(self.base_dir, session_name)
        if self.session_selector.findText(session_name) == -1:
            self.session_selector.blockSignals(True)
            self.session_selector.insertItem(0, session_name, session_dir)
            self.session_selector.setCurrentIndex(0)
            self.session_selector.blockSignals(False)
            self.active_session_dir = session_dir
            self._update_watched_directory(session_dir)
            self.captures.clear()
            self._coords.clear()
            self.capture_list.clear()

        if os.path.normpath(self.active_session_dir or "") != os.path.normpath(session_dir):
            return  # operator is browsing an older session

        if seq_id in self.captures:
            return
        self.captures[seq_id] = (jpg_path, txt_path)
        self._remember_coords(seq_id, parsed_info)
        item = QListWidgetItem(self._item_label(seq_id, parsed_info))
        item.setData(Qt.UserRole, seq_id)
        self.capture_list.addItem(item)
        self._update_count()
        if self.auto_select_cb.isChecked():
            self.capture_list.blockSignals(True)
            self.capture_list.setCurrentItem(item)
            self.capture_list.blockSignals(False)
            self._render_capture_details(seq_id, jpg_path, parsed_info)

    def on_session_changed(self, index):
        if index < 0:
            return
        self.active_session_dir = self.session_selector.currentData()
        self._update_watched_directory(self.active_session_dir)
        self.captures.clear()
        self._coords.clear()
        self.capture_list.clear()
        self._clear_details()
        self._sync_folder_state()

    def trigger_sync(self, *_):
        self._sync_timer.start(150)

    def _clear_details(self):
        self.viewer.set_image("")
        self.lbl_id.setText("Capture: —")
        self.lbl_time.setText("Time: —")
        self.lbl_conf.setText("AI confidence: —")
        self.lbl_alt.setText("Altitude: —")
        self.lbl_hdg.setText("Heading: —")
        self.lbl_gps.set("GPS —", "idle")
        self.lbl_raw_txt.setPlainText("")
        self.btn_coords_link.setText("NO DATA")
        self.btn_coords_link.setEnabled(False)
        self.btn_offline_map.setEnabled(False)
        self.current_coords = None
        self.current_seq_id = None

    def _update_count(self):
        n = self.capture_list.count()
        self.count_label.setText(f"{n} image{'s' if n != 1 else ''} in this session")

    def _sync_folder_state(self):
        """Reconciles manual file drops/deletions in the active folder."""
        if not self.active_session_dir or not os.path.exists(self.active_session_dir):
            return
        files = set(os.listdir(self.active_session_dir))
        bases = {f[:-4] for f in files if f.lower().endswith(".jpg")}

        for seq_id in [s for s in self.captures if s not in bases]:
            self.captures.pop(seq_id, None)
            for i in range(self.capture_list.count()):
                it = self.capture_list.item(i)
                if it and it.data(Qt.UserRole) == seq_id:
                    self.capture_list.takeItem(i)
                    break
        if self.capture_list.count() == 0:
            self._clear_details()

        ordered = sorted(bases, key=lambda x: (not x.isdigit(), int(x) if x.isdigit() else x))
        last_added = None
        for base in ordered:
            if base in self.captures:
                continue
            jpg_p = os.path.join(self.active_session_dir, f"{base}.jpg")
            txt_p = os.path.join(self.active_session_dir, f"{base}.txt")
            info = parse_txt_file(txt_p)
            self.captures[base] = (jpg_p, txt_p)
            self._remember_coords(base, info)
            item = QListWidgetItem(self._item_label(base, info))
            item.setData(Qt.UserRole, base)
            self.capture_list.addItem(item)
            last_added = item
        self._update_count()
        if last_added and self.auto_select_cb.isChecked():
            self.capture_list.setCurrentItem(last_added)
        elif self.capture_list.count() > 0 and self.capture_list.currentItem() is None:
            self.capture_list.setCurrentItem(self.capture_list.item(0))

    def on_item_selected(self, current, previous):
        if not current:
            return
        seq_id = current.data(Qt.UserRole)
        if seq_id not in self.captures:
            return
        jpg_path, txt_path = self.captures[seq_id]
        self._render_capture_details(seq_id, jpg_path, parse_txt_file(txt_path))

    def _render_capture_details(self, seq_id, jpg_path, info):
        self.viewer.set_image(jpg_path)
        lat, lon = info.get("latitude", "N/A"), info.get("longitude", "N/A")
        self.lbl_id.setText(f"Capture: <b>#{seq_id}</b>  ({os.path.basename(jpg_path)})")
        self.lbl_time.setText(f"Time: {info.get('timestamp', 'N/A')}")
        conf = info.get("confidence", "N/A")
        try:
            self.lbl_conf.setText(f"AI confidence: <b>{float(conf) * 100:.1f}%</b>")
        except ValueError:
            self.lbl_conf.setText(f"AI confidence: {conf}")
        self.lbl_alt.setText(f"Altitude: {info.get('altitude_rel_m', 'N/A')} m REL / "
                             f"{info.get('altitude_msl_m', 'N/A')} m MSL")
        self.lbl_hdg.setText(f"Heading: {info.get('heading_deg', 'N/A')}°")
        gps = info.get("gps_status", "N/A")
        good = gps in ("3D_LOCK", "DGPS", "RTK_FLOAT", "RTK_FIXED")
        self.lbl_gps.set(f"GPS {gps}", "ok" if good else ("warn" if gps in ("2D_LOCK", "STALE") else "error"))

        has_pos = lat != "N/A" and lon != "N/A"
        try:
            has_pos = has_pos and not (float(lat) == 0.0 and float(lon) == 0.0)
        except ValueError:
            pass
        if not has_pos:
            self.current_coords = None
            self.btn_coords_link.setText("NO VALID GPS POSITION")
            self.btn_coords_link.setEnabled(False)
            self.btn_offline_map.setEnabled(False)
        else:
            self.current_coords = (lat, lon)
            self.btn_coords_link.setText(f"LAT {lat}\nLON {lon}   (click to open map)")
            self.btn_coords_link.setEnabled(True)
            self.btn_offline_map.setEnabled(True)
        self.current_seq_id = seq_id
        if self._map_window is not None and self._map_window.isVisible() and self.current_coords:
            self.open_offline_map(activate=False)  # keep an open map window in sync, without stealing focus
        self.lbl_raw_txt.setPlainText(info.get("raw_text", ""))

    def _remember_coords(self, seq_id, info):
        try:
            la, lo = float(info.get("latitude")), float(info.get("longitude"))
        except (TypeError, ValueError):
            self._coords.pop(seq_id, None)
            return
        if not (la == 0.0 and lo == 0.0) and -90 <= la <= 90 and -180 <= lo <= 180:
            self._coords[seq_id] = (la, lo)
        else:
            self._coords.pop(seq_id, None)

    def _session_points(self):
        return [(sid, *self._coords[sid]) for sid in self.captures if sid in self._coords]

    def open_offline_map(self, activate=True):
        if not self.current_coords:
            return
        try:
            lat, lon = float(self.current_coords[0]), float(self.current_coords[1])
        except ValueError:
            return
        if self._map_window is None:
            self._map_window = StreetMapWindow(self.ctx.streetmap, self.window())
            self._map_window.capture_selected.connect(self._select_capture_from_map)
        elif not activate and not self._map_window.isVisible():
            return
        self._map_window.show_target(self.current_seq_id or "", lat, lon, self._session_points(),
                                     activate=activate)

    def _select_capture_from_map(self, seq_id):
        for i in range(self.capture_list.count()):
            it = self.capture_list.item(i)
            if it and it.data(Qt.UserRole) == seq_id:
                self.capture_list.setCurrentItem(it)
                break

    def shutdown(self):
        if self._map_window is not None:
            self._map_window.close()
        super().shutdown()

    def _open_folder(self):
        path = self.active_session_dir or self.base_dir
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))
