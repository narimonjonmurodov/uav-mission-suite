"""
Application side of the map: starts the map process (map_worker.py) and receives finished
tiles. Nothing here draws, reads map files, uses the internet or waits, so the map can never
hold up the application.

    * The map process starts when the map window is opened, not with the application.
    * It ends IDLE_STOP_S after the window is closed (a running download is finished first).
    * If it fails it is started again (max MAX_RESTARTS times per opening of the window).
"""
import json
import os
import struct
import sys
import time

from PyQt5.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, pyqtSignal
from PyQt5.QtGui import QImage

IDLE_STOP_S = 60
MAX_RESTARTS = 3
SLICE_S = 0.006            # at most ~6 ms of tile handling at once, then the GUI gets its turn


class StreetMapManager(QObject):
    tile = pyqtSignal(object, QImage)        # (z, x, y), picture
    reset = pyqtSignal()                     # stored map deleted: forget shown tiles
    progress = pyqtSignal(int, int, str)     # done, total, text
    finished = pyqtSignal(bool, str)         # ok, message
    areas_changed = pyqtSignal()             # areas / stored size are new
    failed = pyqtSignal(str)                 # map process cannot run

    def __init__(self, parent=None):
        super().__init__(parent)
        self.areas, self.stored_tiles, self.stored_bytes = [], 0, 0
        self.ready = False                   # area list received at least once
        self._proc = None
        self._args = ("256", "")
        self._head = None                    # (json length, data length) of the frame being read
        self._want = None
        self._busy = False
        self._restarts = 0
        self._open = False
        self._idle = QTimer(self, singleShot=True, interval=IDLE_STOP_S * 1000, timeout=self._idle_stop)
        self._more = QTimer(self, singleShot=True, interval=0, timeout=self._read)

    # ------------------------------------------------------------ used by the map window
    def open(self, tile_px, font_family):
        self._open = True
        self._idle.stop()
        self._args = (str(int(tile_px)), font_family)
        self._restarts = 0
        self._start()

    def close(self):
        self._open = False
        self.want([], 0)
        self._idle.start()

    def want(self, keys, visible):
        """Tiles needed now, most important first; those after `visible` are only prepared."""
        self._want = {"c": "want", "keys": keys, "n": visible}
        self._send(self._want)

    def busy(self):
        return self._busy

    def download(self, bbox, name):
        if self._busy or not self._running():
            return False
        self._busy = True
        self._send({"c": "download", "bbox": list(bbox), "name": name})
        return True

    def cancel(self):
        self._send({"c": "cancel"})

    def delete_area(self, area_id):
        self._send({"c": "delete", "id": area_id})

    def clear_all(self):
        self._send({"c": "clear"})

    def covering_area(self, lat, lon):
        for a in self.areas:
            if a["min_lon"] <= lon <= a["max_lon"] and a["min_lat"] <= lat <= a["max_lat"]:
                return a
        return None

    def shutdown(self):
        self._open = False
        self._stop()

    # ------------------------------------------------------------ process
    def _running(self):
        return self._proc is not None and self._proc.state() != QProcess.NotRunning

    def _start(self):
        if self._running():
            return
        env = QProcessEnvironment.systemEnvironment()
        env.insert("PYTHONIOENCODING", "utf-8")
        if sys.platform.startswith("linux"):
            env.insert("QT_QPA_PLATFORM", "offscreen")      # it never shows a window
        p = QProcess(self)
        p.setProcessEnvironment(env)
        p.setStandardErrorFile(QProcess.nullDevice())
        p.readyReadStandardOutput.connect(self._read)
        p.finished.connect(lambda *_: self._ended(p))
        p.errorOccurred.connect(lambda e: self._ended(p) if e == QProcess.FailedToStart else None)
        self._proc, self._head = p, None
        args = ["--map-worker", *self._args]
        if not getattr(sys, "frozen", False):
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            args.insert(0, os.path.join(root, "main.py"))
        p.start(sys.executable, args)
        if self._want:
            self._send(self._want)

    def _send(self, msg):
        if self._running():
            self._proc.write(json.dumps(msg).encode() + b"\n")      # buffered by Qt, never waits

    def _ended(self, p):
        if p is not self._proc:
            return
        self._proc = None
        p.deleteLater()
        if self._busy:
            self._busy = False
            self.finished.emit(False, "Download interrupted — press Download again to complete.")
        if self._open:
            if self._restarts < MAX_RESTARTS:
                self._restarts += 1
                QTimer.singleShot(500, lambda: self._open and self._start())
            else:
                self.failed.emit("The map could not be started. Close this window and open it again.")

    def _idle_stop(self):
        if self._open:
            return
        if self._busy:
            self._idle.start()
        else:
            self._stop()

    def _stop(self):
        p, self._proc = self._proc, None
        self._busy = False
        if p is not None and p.state() != QProcess.NotRunning:
            p.kill()                         # safe: the map files are transactional (SQLite WAL)
            p.waitForFinished(1000)
        if p is not None:
            p.deleteLater()

    # ------------------------------------------------------------ incoming
    def _read(self):
        p = self._proc
        end = time.perf_counter() + SLICE_S
        while p is not None and p is self._proc:
            if self._head is None:
                if p.bytesAvailable() < 8:
                    return
                self._head = struct.unpack("<II", p.read(8))
            nj, nd = self._head
            if p.bytesAvailable() < nj + nd:
                return
            self._head = None
            head = json.loads(p.read(nj))
            self._handle(head, p.read(nd) if nd else b"")
            if time.perf_counter() > end:
                self._more.start()
                return

    def _handle(self, m, data):
        t = m["t"]
        if t == "tile":
            img = QImage(data, m["w"], m["h"], m["w"] * 4, QImage.Format_RGB32).copy()
            self.tile.emit(tuple(m["k"]), img)
        elif t == "areas":
            self.areas, self.stored_tiles, self.stored_bytes = m["areas"], m["tiles"], m["bytes"]
            self.ready = True
            self.areas_changed.emit()
        elif t == "progress":
            self.progress.emit(m["done"], m["total"], m["text"])
        elif t == "finished":
            self._busy = False
            self.finished.emit(m["ok"], m["text"])
        elif t == "reset":
            self.reset.emit()
        elif t == "error":
            self.failed.emit(f"Map: {m['text']}")
