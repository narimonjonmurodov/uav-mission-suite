"""
Map basics used by the offline map window (street_window.py): Web-Mercator projection and
the pan / zoom / cursor handling of the map widget.
"""
import math

from PyQt5.QtCore import QPoint, QPointF, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QFont
from PyQt5.QtWidgets import QSizePolicy, QWidget

TILE = 256
MIN_Z, MAX_Z = 2, 22
MAX_LAT = 85.05112878


# ============================================================================ projection
def lonlat_to_world(lon, lat, z):
    """Web-Mercator world pixel coordinates at integer zoom z."""
    lat = max(-MAX_LAT, min(MAX_LAT, lat))
    n = TILE * (1 << z)
    x = (lon + 180.0) / 360.0 * n
    s = math.sin(math.radians(lat))
    y = (0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)) * n
    return x, y


def world_to_lonlat(x, y, z):
    n = TILE * (1 << z)
    lon = x / n * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
    return lon, lat


def meters_per_pixel(lat, z):
    return 156543.03392804097 * math.cos(math.radians(lat)) / (1 << z)


def to_dms(value, pos, neg):
    hemi = pos if value >= 0 else neg
    v = abs(value)
    d = int(v)
    m = int((v - d) * 60)
    s = (v - d - m / 60) * 3600
    return f"{d}°{m:02d}'{s:05.2f}\"{hemi}"


# ============================================================================ map widget
class MapView(QWidget):
    """Subclass draws the map (paintEvent), finds markers (_hit_marker) and sets attribution."""
    attribution = ""
    marker_clicked = pyqtSignal(str)
    cursor_moved = pyqtSignal(float, float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setMinimumSize(500, 360)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.z = 16
        self.cx, self.cy = lonlat_to_world(0, 0, self.z)  # world px of view centre
        self.target = None          # (seq_id, lat, lon)
        self.points = []            # [(seq_id, lat, lon)]
        self._drag = None

    # ---------------------------------------------------------- state
    def set_points(self, points):
        self.points = points
        self.update()

    def set_target(self, seq_id, lat, lon, zoom=None):
        self.target = (seq_id, lat, lon)
        if zoom is not None:
            self.z = max(MIN_Z, min(MAX_Z, zoom))
        self.center_on(lat, lon)

    def center_on(self, lat, lon):
        self.cx, self.cy = lonlat_to_world(lon, lat, self.z)
        self.update()

    def center_lonlat(self):
        return world_to_lonlat(self.cx, self.cy, self.z)

    def zoom_by(self, dz, anchor=None):
        nz = max(MIN_Z, min(MAX_Z, self.z + dz))
        if nz == self.z:
            return
        if anchor is None:
            anchor = QPointF(self.width() / 2, self.height() / 2)
        ax = self.cx + anchor.x() - self.width() / 2
        ay = self.cy + anchor.y() - self.height() / 2
        lon, lat = world_to_lonlat(ax, ay, self.z)
        self.z = nz
        nax, nay = lonlat_to_world(lon, lat, self.z)
        self.cx = nax - (anchor.x() - self.width() / 2)
        self.cy = nay - (anchor.y() - self.height() / 2)
        self.update()

    def fit_points(self):
        pts = [(la, lo) for _, la, lo in self.points] + ([self.target[1:]] if self.target else [])
        if not pts:
            return
        lats = [p[0] for p in pts]
        lons = [p[1] for p in pts]
        for z in range(min(MAX_Z, 19), MIN_Z - 1, -1):
            x0, y0 = lonlat_to_world(min(lons), max(lats), z)
            x1, y1 = lonlat_to_world(max(lons), min(lats), z)
            if x1 - x0 < self.width() - 120 and y1 - y0 < self.height() - 120:
                self.z = z
                break
        x0, y0 = lonlat_to_world(min(lons), max(lats), self.z)
        x1, y1 = lonlat_to_world(max(lons), min(lats), self.z)
        self.cx, self.cy = (x0 + x1) / 2, (y0 + y1) / 2
        self.update()

    # ---------------------------------------------------------- painting
    def _to_screen(self, lat, lon):
        x, y = lonlat_to_world(lon, lat, self.z)
        return QPointF(x - self.cx + self.width() / 2, y - self.cy + self.height() / 2)

    def _draw_attribution(self, p):
        text = self.attribution
        p.setFont(QFont(self.font().family(), 8))
        r = p.fontMetrics().boundingRect(text).adjusted(-6, -2, 6, 2)
        r.moveBottomRight(QPoint(self.width() - 4, self.height() - 4))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 200))
        p.drawRect(r)
        p.setPen(QColor("#111"))
        p.drawText(r, Qt.AlignCenter, text)

    # ---------------------------------------------------------- interaction
    def wheelEvent(self, e):
        self.zoom_by(1 if e.angleDelta().y() > 0 else -1, e.posF())
        self._emit_cursor(e.pos())

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            hit = self._hit_marker(e.pos())
            if hit is not None:
                self.marker_clicked.emit(hit)
                return
            self._drag = (e.pos(), self.cx, self.cy)
            self.setCursor(Qt.ClosedHandCursor)

    def mouseMoveEvent(self, e):
        if self._drag:
            start, cx, cy = self._drag
            d = e.pos() - start
            self.cx, self.cy = cx - d.x(), cy - d.y()
            self.update()
        else:
            self.setCursor(Qt.PointingHandCursor if self._hit_marker(e.pos()) else Qt.OpenHandCursor)
        self._emit_cursor(e.pos())

    def mouseReleaseEvent(self, e):
        self._drag = None
        self.setCursor(Qt.OpenHandCursor)

    def mouseDoubleClickEvent(self, e):
        self.zoom_by(1, e.localPos())

    def _emit_cursor(self, pos):
        lon, lat = world_to_lonlat(self.cx + pos.x() - self.width() / 2,
                                   self.cy + pos.y() - self.height() / 2, self.z)
        self.cursor_moved.emit(lat, lon)
