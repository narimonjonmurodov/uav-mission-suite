"""
Offline map window - native Qt drawing (like Mission Planner), no web browser engine.

    * Opens instantly at the selected image; red pin = this image.
    * "Show all detections" adds blue dots (click one = open that image).
    * "Download this view" stores what you see for use without internet (before a mission).
    * With internet, places you look at are kept automatically.
The window only pastes finished tiles; a separate map process prepares them (map_client.py).
"""
import math
from collections import OrderedDict
from datetime import datetime

from PyQt5.QtCore import QPoint, QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QPainter, QPainterPath, QPen, QPixmap
from PyQt5.QtWidgets import (
    QApplication, QCheckBox, QDialog, QFrame, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QProgressBar, QPushButton, QVBoxLayout
)

from . import street_map as sm
from . import theme
from .offline_map import TILE, MapView, meters_per_pixel, to_dms, world_to_lonlat
from .widgets import confirm

MIN_ZOOM, MAX_ZOOM = 3, 20
LAND = "#f5f3ef"                         # same as street_render's land colour
ATTRIBUTION = "© OpenStreetMap contributors · OpenFreeMap · OpenMapTiles"
KEEP_BYTES = 64 * 1024 * 1024            # tiles kept in memory


class StreetMapView(MapView):
    """Pastes ready tiles. What is not ready yet is shown from a nearby zoom meanwhile."""
    attribution = ATTRIBUTION

    def __init__(self, manager, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.mgr = manager
        self._pm = OrderedDict()              # (z, x, y) -> QPixmap
        self._asked = None                    # tile range of the last request
        self._repaint = QTimer(self, singleShot=True, interval=30, timeout=self.update)
        self._need = QTimer(self, singleShot=True, interval=15, timeout=self._request)
        manager.tile.connect(self._on_tile)
        manager.reset.connect(self.reset_tiles)

    def reset_tiles(self):
        self._pm.clear()
        self._asked = None
        self.update()

    def _on_tile(self, key, img):
        self._pm[key] = QPixmap.fromImage(img)
        self._pm.move_to_end(key)
        cols, rows = self.width() // TILE + 2, self.height() // TILE + 2
        keep = max(KEEP_BYTES // max(1, img.width() * img.height() * 4), 3 * cols * rows)
        while len(self._pm) > keep:
            self._pm.popitem(last=False)
        if key[0] == self.z and not self._repaint.isActive():
            self._repaint.start()

    def _tile_range(self, margin=0):
        left, top, n = self.cx - self.width() / 2, self.cy - self.height() / 2, 1 << self.z
        tx0, ty0 = math.floor(left / TILE) - margin, math.floor(top / TILE) - margin
        tx1 = math.floor((left + self.width()) / TILE) + margin
        ty1 = math.floor((top + self.height()) / TILE) + margin
        return [(tx, ty) for ty in range(max(0, ty0), min(n - 1, ty1) + 1) for tx in range(tx0, tx1 + 1)]

    def _request(self):
        """Ask for the missing tiles: visible ones from the centre outwards, then one ring around
        them and the zoom above, so the next pan or zoom-out is already there."""
        shown = self._tile_range()
        if not self.isVisible() or not shown or self._asked == (self.z, shown):
            return
        self._asked = (self.z, shown)
        n, ccx, ccy = 1 << self.z, self.cx / TILE - 0.5, self.cy / TILE - 0.5

        def near(t):
            return (t[0] - ccx) ** 2 + (t[1] - ccy) ** 2

        shown = sorted(shown, key=near)
        ring = sorted(set(self._tile_range(1)) - set(shown), key=near)
        vis = [k for k in dict.fromkeys((self.z, tx % n, ty) for tx, ty in shown) if k not in self._pm]
        ahead = [(self.z, tx % n, ty) for tx, ty in ring]
        if self.z > MIN_ZOOM:
            ahead += [(self.z - 1, (tx % n) >> 1, ty >> 1) for tx, ty in shown]
        seen = set(vis)
        ahead = [k for k in dict.fromkeys(ahead) if k not in self._pm and k not in seen]
        self.mgr.want([list(k) for k in vis + ahead], len(vis))

    def showEvent(self, e):
        super().showEvent(e)
        self._asked = None
        self._need.start()

    def zoom_by(self, dz, anchor=None):
        nz = max(MIN_ZOOM, min(MAX_ZOOM, self.z + dz))
        if nz != self.z:
            super().zoom_by(nz - self.z, anchor)

    def visible_bbox(self):
        lon0, lat1 = world_to_lonlat(self.cx - self.width() / 2, self.cy - self.height() / 2, self.z)
        lon1, lat0 = world_to_lonlat(self.cx + self.width() / 2, self.cy + self.height() / 2, self.z)
        return lon0, lat0, lon1, lat1

    def _draw_tile(self, p, r, z, x, y):
        pm = self._pm.get((z, x, y))
        if pm is not None:
            self._pm.move_to_end((z, x, y))
            p.drawPixmap(r, pm, QRectF(pm.rect()))
            return
        for up in range(1, 7):                          # enlarged part of a lower zoom
            pm = self._pm.get((z - up, x >> up, y >> up))
            if pm is not None:
                w = pm.width() / (1 << up)
                p.drawPixmap(r, pm, QRectF((x % (1 << up)) * w, (y % (1 << up)) * w, w, w))
                break
        half = r.width() / 2                            # reduced higher zoom (after zooming out)
        for i in (0, 1):
            for j in (0, 1):
                pm = self._pm.get((z + 1, 2 * x + i, 2 * y + j))
                if pm is not None:
                    p.drawPixmap(QRectF(r.x() + i * half, r.y() + j * half, half, half), pm, QRectF(pm.rect()))

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        p.fillRect(self.rect(), QColor(LAND))
        # whole pixels: tiles are copied 1:1 (fast and sharp, no seams)
        left, top = round(self.cx - self.width() / 2), round(self.cy - self.height() / 2)
        n = 1 << self.z
        for tx, ty in self._tile_range():
            self._draw_tile(p, QRectF(tx * TILE - left, ty * TILE - top, TILE, TILE), self.z, tx % n, ty)
        if not self._need.isActive():
            self._need.start()

        area = QRectF(self.rect()).adjusted(-10, -10, 10, 10)
        # other detections (blue dots, like Google's)
        for seq_id, lat, lon in self.points:
            if self.target and seq_id == self.target[0]:
                continue
            pt = self._to_screen(lat, lon)
            if not area.contains(pt):
                continue
            p.setPen(QPen(QColor("white"), 2))
            p.setBrush(QColor("#1a73e8"))
            p.drawEllipse(pt, 7, 7)
        # this image: red Google-style pin with its number
        if self.target:
            pt = self._to_screen(self.target[1], self.target[2])
            path = QPainterPath()
            path.moveTo(pt)
            path.cubicTo(pt.x() - 4, pt.y() - 12, pt.x() - 15, pt.y() - 20, pt.x() - 15, pt.y() - 31)
            path.cubicTo(pt.x() - 15, pt.y() - 40, pt.x() - 8, pt.y() - 46, pt.x(), pt.y() - 46)
            path.cubicTo(pt.x() + 8, pt.y() - 46, pt.x() + 15, pt.y() - 40, pt.x() + 15, pt.y() - 31)
            path.cubicTo(pt.x() + 15, pt.y() - 20, pt.x() + 4, pt.y() - 12, pt.x(), pt.y())
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, 60))
            p.drawEllipse(pt, 6, 2.5)
            p.setPen(QPen(QColor("#b31412"), 1.5))
            p.setBrush(QColor("#ea4335"))
            p.drawPath(path)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#7a0c0c"))
            p.drawEllipse(QPointF(pt.x(), pt.y() - 31), 5.5, 5.5)
            label = f"#{self.target[0]}"
            p.setFont(QFont(self.font().family(), 10, QFont.Bold))
            r = p.fontMetrics().boundingRect(label).adjusted(-9, -4, 9, 4)
            r.moveCenter(QPoint(int(pt.x()), int(pt.y() - 62)))
            p.setBrush(QColor("white"))
            p.setPen(QPen(QColor(0, 0, 0, 40), 1))
            p.drawRoundedRect(QRectF(r), r.height() / 2, r.height() / 2)
            p.setPen(QColor("#202124"))
            p.drawText(r, Qt.AlignCenter, label)
        self._draw_scale_light(p)
        self._draw_attribution(p)
        p.end()

    def _draw_scale_light(self, p):
        _, lat = self.center_lonlat()
        mpp = meters_per_pixel(lat, self.z)
        meters = mpp * 100
        nice = 10 ** math.floor(math.log10(meters))
        for m in (5, 2, 1):
            if nice * m <= meters:
                nice *= m
                break
        px = nice / mpp
        x0, y0 = 14, self.height() - 16
        text = f"{nice / 1000:g} km" if nice >= 1000 else f"{nice:g} m"
        p.setFont(QFont(self.font().family(), 8))
        tw = p.fontMetrics().horizontalAdvance(text)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 210))
        p.drawRect(QRectF(x0 - 6, y0 - 18, px + tw + 22, 24))
        p.setPen(QPen(QColor("#5f6368"), 2))
        p.drawLine(QPointF(x0, y0), QPointF(x0 + px, y0))
        p.drawLine(QPointF(x0, y0 - 5), QPointF(x0, y0))
        p.drawLine(QPointF(x0 + px, y0 - 5), QPointF(x0 + px, y0))
        p.setPen(QColor("#202124"))
        p.drawText(QPointF(x0 + px + 6, y0 + 1), text)

    def _hit_marker(self, pos):
        if self.target:
            pt = self._to_screen(self.target[1], self.target[2])
            if (pt.x() - pos.x()) ** 2 + (pt.y() - 31 - pos.y()) ** 2 <= 16 ** 2:
                return self.target[0]
        for seq_id, lat, lon in reversed(self.points):
            pt = self._to_screen(lat, lon)
            if (pt.x() - pos.x()) ** 2 + (pt.y() - pos.y()) ** 2 <= 10 ** 2:
                return seq_id
        return None


class StreetMapWindow(QDialog):
    capture_selected = pyqtSignal(str)

    def __init__(self, manager, parent=None):
        super().__init__(parent)
        self.mgr = manager
        self.setWindowTitle("Offline map")
        self.setWindowFlags(self.windowFlags() | Qt.WindowMinMaxButtonsHint)
        self.setStyleSheet(theme.STYLESHEET + f"\nQDialog {{ background: {theme.BG}; color: {theme.TEXT}; }}")
        self.resize(1100, 760)
        self._target = None
        self._points = []
        self._areas = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        bar = QFrame()
        bar.setObjectName("Card")
        h = QHBoxLayout(bar)
        h.setContentsMargins(12, 8, 12, 8)
        h.setSpacing(8)
        self.info = QLabel("—")
        self.info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        h.addWidget(self.info, 1)
        self.btn_copy = QPushButton("Copy coordinates")
        self.btn_copy.clicked.connect(self._copy)
        self.btn_center = QPushButton("Centre on image")
        self.btn_center.clicked.connect(self._center)
        self.cb_all = QCheckBox("Show all detections")
        self.cb_all.setToolTip("Blue dots = the other captures of this session. Click a dot to open it.")
        self.cb_all.toggled.connect(self._toggle_all)
        self.btn_fit = QPushButton("Fit all")
        self.btn_fit.clicked.connect(lambda: self.view.fit_points())
        self.btn_fit.setEnabled(False)
        for w in (self.btn_copy, self.btn_center, self.cb_all, self.btn_fit):
            if isinstance(w, QPushButton):
                w.setCursor(Qt.PointingHandCursor)
            h.addWidget(w)
        root.addWidget(bar)

        self.view = StreetMapView(manager, self)
        self.view.marker_clicked.connect(self.capture_selected.emit)
        self.view.cursor_moved.connect(lambda la, lo: self.cursor_lbl.setText(f"{la:.6f}, {lo:.6f}"))
        root.addWidget(self.view, 1)

        foot = QFrame()
        foot.setObjectName("Card")
        f = QHBoxLayout(foot)
        f.setContentsMargins(12, 6, 12, 6)
        f.setSpacing(8)
        for text, dz in (("−", -1), ("+", 1)):
            b = QPushButton(text)
            b.setFixedWidth(36)
            b.setToolTip("Zoom (mouse wheel also works)")
            b.clicked.connect(lambda _=False, d=dz: self.view.zoom_by(d))
            f.addWidget(b)
        self.btn_dl = QPushButton("⬇  Download this view")
        self.btn_dl.setObjectName("Primary")
        self.btn_dl.setToolTip("Save the area you see now for use WITHOUT internet (do it before the mission).")
        self.btn_dl.clicked.connect(self._download_view)
        self.btn_areas = QPushButton("Offline areas…")
        self.btn_areas.clicked.connect(self._show_areas)
        self.bar = QProgressBar()
        self.bar.setMaximumWidth(180)
        self.bar.hide()
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.clicked.connect(self.mgr.cancel)
        self.btn_cancel.hide()
        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.cursor_lbl = QLabel("")
        self.cursor_lbl.setObjectName("Hint")
        for w in (self.btn_dl, self.btn_areas, self.bar, self.btn_cancel):
            w.setCursor(Qt.PointingHandCursor)
            f.addWidget(w)
        f.addWidget(self.status, 1)
        f.addWidget(self.cursor_lbl)
        root.addWidget(foot)

        self.mgr.progress.connect(self._on_progress)
        self.mgr.finished.connect(self._on_finished)
        self.mgr.areas_changed.connect(self._update_coverage)
        self.mgr.failed.connect(lambda text: self.status.setText(f"<span style='color:{theme.ERR}'>{text}</span>"))
        self._set_busy(self.mgr.busy())

    # ---------------------------------------------------------------- public
    def show_target(self, seq_id, lat, lon, points, activate=True):
        first = self._target is None
        self._target = (str(seq_id), float(lat), float(lon))
        self._points = list(points)
        self.setWindowTitle(f"Offline map — capture #{seq_id}")
        self.info.setText(f"<b>Capture #{seq_id}</b> &nbsp; {float(lat):.6f}, {float(lon):.6f} &nbsp; "
                          f"<span style='color:{theme.MUTED}'>{to_dms(float(lat), 'N', 'S')} "
                          f"{to_dms(float(lon), 'E', 'W')}</span>")
        self.view.points = self._points if self.cb_all.isChecked() else []
        self.view.set_target(self._target[0], self._target[1], self._target[2], zoom=16 if first else None)
        self.btn_fit.setEnabled(self.cb_all.isChecked() and len(self._points) > 1)
        self._update_coverage()
        if activate:
            self.mgr.open(TILE * max(1, round(self.devicePixelRatioF())), QApplication.font().family())
            self.show()
            self.raise_()
            self.activateWindow()

    # ---------------------------------------------------------------- actions
    def _center(self):
        if self._target:
            self.view.center_on(self._target[1], self._target[2])

    def _toggle_all(self, on):
        self.view.set_points(self._points if on else [])
        self.btn_fit.setEnabled(on and len(self._points) > 1)
        if on and len(self._points) > 1:
            self.view.fit_points()

    def _copy(self):
        if self._target:
            QApplication.clipboard().setText(f"{self._target[1]:.7f}, {self._target[2]:.7f}")
            self.status.setText(f"<span style='color:{theme.OK}'>Coordinates copied.</span>")

    def _update_coverage(self):
        if not self._target or not self.mgr.ready or self.mgr.busy():
            return
        area = self.mgr.covering_area(self._target[1], self._target[2])
        if area:
            self.status.setText(f"<span style='color:{theme.OK}'>●</span> Saved for offline use here "
                                f"(“{area['name']}”).")
        else:
            self.status.setText(f"<span style='color:{theme.WARN}'>●</span> Not saved for offline use here. "
                                f"With internet press <b>Download this view</b>.")

    def _download_view(self):
        bbox = self.view.visible_bbox()
        w_km, h_km = sm.bbox_size_km(bbox)
        if w_km < 3 or h_km < 3:      # zoomed far in: take at least 3 x 3 km around the centre
            lon, lat = self.view.center_lonlat()
            bbox = sm.area_bbox(lat, lon, 1.5)
            w_km, h_km = sm.bbox_size_km(bbox)
        if not sm.fits_one_download(bbox):
            self.status.setText(f"<span style='color:{theme.WARN}'>This view is {w_km:.0f} × {h_km:.0f} km — "
                                f"too big for one download. Zoom in and download it in parts.</span>")
            return
        n, mb = sm.estimate_bbox(bbox)
        name = f"{w_km:.1f} × {h_km:.1f} km · {datetime.now().strftime('%Y-%m-%d %H:%M')}"
        if self.mgr.download(bbox, name):
            self._set_busy(True)
            self.status.setText(f"Downloading this view (≈ {n} tiles, up to ~{max(mb, 1):.0f} MB)…")

    def _set_busy(self, busy):
        self.btn_dl.setEnabled(not busy)
        self.bar.setVisible(busy)
        self.btn_cancel.setVisible(busy)
        if busy:
            self.bar.setRange(0, 0)

    def _on_progress(self, done, total, text):
        if total > 0:
            self.bar.setRange(0, total)
            self.bar.setValue(done)
        self.status.setText(text)

    def _on_finished(self, ok, msg):
        self._set_busy(False)
        self.status.setText(f"<span style='color:{theme.OK if ok else theme.WARN}'>{msg}</span>")
        if ok:
            QTimer.singleShot(5000, self._update_coverage)

    def _show_areas(self):
        if self._areas is None:
            self._areas = OfflineAreasDialog(self.mgr, self)
        self._areas.refresh()
        self._areas.show()
        self._areas.raise_()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.close()
            return
        super().keyPressEvent(e)

    def closeEvent(self, e):
        self.mgr.close()              # no map work while the window is closed
        super().closeEvent(e)


class OfflineAreasDialog(QDialog):
    def __init__(self, manager, parent=None):
        super().__init__(parent)
        self.mgr = manager
        self.setWindowTitle("Offline areas")
        self.setStyleSheet(theme.STYLESHEET + f"\nQDialog {{ background: {theme.BG}; color: {theme.TEXT}; }}")
        self.resize(640, 420)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Areas saved with <b>Download this view</b>. They work without internet."))
        self.list = QListWidget()
        lay.addWidget(self.list, 1)
        row = QHBoxLayout()
        self.size_lbl = QLabel()
        self.size_lbl.setObjectName("Hint")
        self.b_del = b_del = QPushButton("Delete selected")
        b_del.clicked.connect(self._delete)
        self.b_all = b_all = QPushButton("Delete all")
        b_all.setObjectName("Danger")
        b_all.clicked.connect(self._delete_all)
        row.addWidget(self.size_lbl, 1)
        row.addWidget(b_del)
        row.addWidget(b_all)
        lay.addLayout(row)
        att = QLabel("Map data © OpenStreetMap contributors · OpenFreeMap / OpenMapTiles. "
                     "Street map only (no satellite).")
        att.setObjectName("Hint")
        att.setWordWrap(True)
        lay.addWidget(att)
        manager.areas_changed.connect(self.refresh)
        manager.progress.connect(self._buttons)
        manager.finished.connect(self._buttons)

    def _buttons(self, *_):
        for b in (self.b_del, self.b_all):           # not while a download is writing
            b.setEnabled(not self.mgr.busy())

    def refresh(self):
        self._buttons()
        self.list.clear()
        for a in self.mgr.areas:
            lat = (a["min_lat"] + a["max_lat"]) / 2
            lon = (a["min_lon"] + a["max_lon"]) / 2
            mark = "✓" if a["complete"] else "partial"
            it = QListWidgetItem(f"{a['name']}  ·  centre {lat:.5f}, {lon:.5f}  ·  {mark}")
            it.setData(Qt.UserRole, a["id"])
            self.list.addItem(it)
        n, size = self.mgr.stored_tiles, self.mgr.stored_bytes
        self.size_lbl.setText(f"Stored: {n:,} tiles, {size / 1048576:.1f} MB · {sm.maps_dir()}")

    def _delete(self):
        it = self.list.currentItem()
        if it and confirm(self, "Delete offline area", f"Delete this offline area?\n\n{it.text()}", ok_text="Delete"):
            self.mgr.delete_area(it.data(Qt.UserRole))

    def _delete_all(self):
        if confirm(self, "Delete all offline maps", "Delete ALL stored map data from this PC?\n"
                   "Without internet the map stays empty until you download again.", ok_text="Delete all"):
            self.mgr.clear_all()
