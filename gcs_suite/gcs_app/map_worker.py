"""
Map process: ALL heavy map work runs here, outside the ground station application.

    main.py --map-worker        (started by map_client.py when the map window is opened)

Drawing tiles, reading/writing the map files, internet and downloads all happen in this
process at LOW CPU priority, so video, receiving images and the buttons never wait for the
map. If this process ever fails, the application keeps running and starts a new one.

Like Mission Planner, every finished tile is kept on disk (drawn_tiles.sqlite) and is only
read the next time, not drawn again.

Protocol (pipes only, no network port):
    app -> map : one JSON object per line on stdin
    map -> app : 8-byte header (json length, data length), JSON, raw pixels on stdout
When the application ends (stdin closes) this process ends too.
"""
import json
import os
import sqlite3
import struct
import sys
import threading
import time
import urllib.error
from collections import OrderedDict

from PyQt5.QtCore import QBuffer, QIODevice
from PyQt5.QtGui import QGuiApplication, QImage

from . import street_map as sm
from . import street_render as sr

STYLE_VERSION = 1                       # increase when street_render draws differently
DRAWN_MAX_BYTES = 200 * 1024 * 1024     # disk limit for finished tiles (oldest removed first)
DECODED_KEEP = 8
OFFLINE_PAUSE_S = 30.0                  # after a failed request: no new try for this long


def lower_priority():
    try:
        if sys.platform == "win32":
            import ctypes
            k = ctypes.windll.kernel32
            k.GetCurrentProcess.restype = ctypes.c_void_p
            k.SetPriorityClass.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
            k.SetPriorityClass(k.GetCurrentProcess(), 0x00004000)   # BELOW_NORMAL_PRIORITY_CLASS
        else:
            os.nice(10)
    except Exception:  # noqa: BLE001  (normal priority also works)
        pass


class DrawnCache:
    """Finished tiles as PNG on disk. Only a cache: any error just means "draw it again"."""

    def __init__(self, path, variant):
        self.path, self.variant = path, variant
        self._db = None
        self._bytes = 0
        for _ in range(2):
            try:
                self._open()
                return
            except sqlite3.Error:
                self._db = None
                for ext in ("", "-wal", "-shm"):       # damaged cache: start a new one
                    try:
                        os.remove(path + ext)
                    except OSError:
                        pass

    def _open(self):
        db = sqlite3.connect(self.path, timeout=2)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=OFF")
        db.execute("CREATE TABLE IF NOT EXISTS drawn (id INTEGER PRIMARY KEY, variant TEXT, z INTEGER, "
                   "x INTEGER, y INTEGER, n INTEGER, png BLOB, UNIQUE (variant, z, x, y))")
        self._bytes = db.execute("SELECT coalesce(sum(n),0) FROM drawn").fetchone()[0]
        db.commit()
        self._db = db

    def get(self, z, x, y):
        if self._db is None:
            return None
        try:
            row = self._db.execute("SELECT png FROM drawn WHERE variant=? AND z=? AND x=? AND y=?",
                                   (self.variant, z, x, y)).fetchone()
        except sqlite3.Error:
            return None
        if not row:
            return None
        img = QImage.fromData(row[0], "PNG")
        return None if img.isNull() else img

    def put(self, z, x, y, img):
        if self._db is None:
            return
        buf = QBuffer()
        buf.open(QIODevice.WriteOnly)
        img.save(buf, "PNG", 80)               # 80 = fast, light compression
        png = bytes(buf.data())
        try:
            self._db.execute("INSERT OR REPLACE INTO drawn (variant, z, x, y, n, png) VALUES (?,?,?,?,?,?)",
                             (self.variant, z, x, y, len(png), png))
            self._bytes += len(png)
            if self._bytes > DRAWN_MAX_BYTES:
                self._db.execute("DELETE FROM drawn WHERE id IN (SELECT id FROM drawn ORDER BY id LIMIT "
                                 "(SELECT count(*) / 4 FROM drawn))")
                self._bytes = self._db.execute("SELECT coalesce(sum(n),0) FROM drawn").fetchone()[0]
            self._db.commit()
        except sqlite3.Error:
            pass

    def clear(self):
        if self._db is None:
            return
        try:
            self._db.execute("DELETE FROM drawn")
            self._db.commit()
            self._db.execute("VACUUM")
            self._bytes = 0
        except sqlite3.Error:
            pass


class Worker:
    def __init__(self, out, size, font_family):
        self.out, self.size, self.font = out, size, font_family
        self._out_lock = threading.Lock()
        self._cv = threading.Condition()
        self._jobs = []              # commands for the main loop (areas, delete, ...)
        self._queue = []             # tiles to send, most important first
        self._visible = set()        # tiles on the screen (the others are only prepared)
        self._missing = {}           # wanted tile -> data tile that is not on this PC
        self._fetching = set()
        self._offline_until = 0.0
        self._tpl = None
        self._sem = threading.Semaphore(2)
        self._decoded = OrderedDict()
        self._cancel = threading.Event()
        self._downloading = False
        self.store = sm.Store()
        self.drawn = DrawnCache(os.path.join(os.path.dirname(self.store.path), "drawn_tiles.sqlite"),
                                f"{STYLE_VERSION}/{size}/{font_family}")

    # ------------------------------------------------------------ to the application
    def send(self, head, data=b""):
        raw = json.dumps(head).encode()
        with self._out_lock:
            self.out.write(struct.pack("<II", len(raw), len(data)))
            self.out.write(raw)
            if data:
                self.out.write(data)
            self.out.flush()

    def send_areas(self):
        n, size = self.store.stats()
        self.send({"t": "areas", "areas": self.store.areas(), "tiles": n, "bytes": size})

    # ------------------------------------------------------------ from the application
    def read_commands(self, stdin):
        for line in stdin:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            with self._cv:
                c = m.get("c")
                if c == "want":          # replaces the old list: fast panning builds no backlog
                    self._queue = [tuple(k) for k in m["keys"]]
                    self._visible = set(self._queue[:m["n"]])
                    self._missing.clear()
                elif c == "cancel":
                    self._cancel.set()
                else:
                    self._jobs.append(m)
                self._cv.notify()
        os._exit(0)                      # application closed

    # ------------------------------------------------------------ main loop
    def run(self):
        self.send_areas()
        while True:
            job = key = None
            with self._cv:
                while not self._jobs and not self._queue:
                    if not self._missing:
                        self._cv.wait()
                        continue
                    pause = self._offline_until - time.monotonic()
                    if pause > 0:
                        self._cv.wait(pause + 0.1)
                    elif self._downloading or all(d in self._fetching for d in self._missing.values()):
                        self._cv.wait(5.0)
                    else:
                        self._queue = list(self._missing)     # internet may be back: try again
                        self._missing.clear()
                if self._jobs:
                    job = self._jobs.pop(0)
                else:
                    key = self._queue.pop(0)
            try:
                if job:
                    self._do_job(job)
                else:
                    self._do_tile(key)
            except BrokenPipeError:
                os._exit(0)              # application closed
            except Exception as e:  # noqa: BLE001  (one bad tile or job must not stop the map)
                print(f"map: {type(e).__name__}: {e}", file=sys.stderr)
                if job:
                    self.send({"t": "error", "text": f"{e}"})

    def _do_job(self, m):
        c = m.get("c")
        if c == "download":
            self._start_download(tuple(m["bbox"]), m["name"])
        elif c in ("delete", "clear"):
            if c == "delete":
                self.store.delete_area(m["id"])
            else:
                self.store.clear_all()
            self.drawn.clear()
            self._decoded.clear()
            self.send({"t": "reset"})
            self.send_areas()

    def _do_tile(self, key):
        z, x, y = key
        img = self.drawn.get(z, x, y)
        if img is None:
            dz = min(z, sr.DATA_MAXZ)
            d = (dz, x >> (z - dz), y >> (z - dz))
            layers = self._data(d)
            if layers is None:
                with self._cv:
                    if key not in self._visible:
                        return               # only prepared ahead: never worth a request
                    self._missing[key] = d
                self._fetch_async(d)
                return
            img = sr.render_tile(layers, z, x, y, self.size, dz, self.font)
            self.drawn.put(z, x, y, img)
        img = img.convertToFormat(QImage.Format_RGB32)
        ptr = img.constBits()
        ptr.setsize(img.byteCount())
        self.send({"t": "tile", "k": key, "w": img.width(), "h": img.height()}, bytes(ptr))

    def _data(self, d):
        if d in self._decoded:
            self._decoded.move_to_end(d)
            return self._decoded[d]
        raw = self.store.tile("v", *d)
        if raw is None:
            return None
        try:
            layers = sr.decode(raw) if raw else {}
        except Exception:  # noqa: BLE001  (damaged tile: plain background)
            layers = {}
        self._decoded[d] = layers
        while len(self._decoded) > DECODED_KEEP:
            self._decoded.popitem(last=False)
        return layers

    # ------------------------------------------------------------ internet (only if available)
    def _fetch_async(self, d):
        with self._cv:
            # during a download its 4 connections are the provider's limit: do not add more
            if self._downloading or d in self._fetching or time.monotonic() < self._offline_until:
                return
            self._fetching.add(d)
        threading.Thread(target=self._fetch, args=(d,), daemon=True).start()

    def _fetch(self, d):
        try:
            with self._sem:
                with self._cv:
                    if (self._downloading or d not in self._missing.values()
                            or time.monotonic() < self._offline_until):
                        return                       # no longer visible / offline
                self._tpl = self._tpl or sm.vector_template(self.store)
                self.store.put_tile("v", *d, sm.fetch_tile(self._tpl, *d))
            with self._cv:
                ready = [k for k, v in self._missing.items() if v == d]
                for k in ready:
                    del self._missing[k]
                self._queue[:0] = ready
        except Exception:  # noqa: BLE001  (no internet: stay quiet for a while)
            self._offline_until = time.monotonic() + OFFLINE_PAUSE_S
        finally:
            with self._cv:
                self._fetching.discard(d)
                self._cv.notify()

    def _start_download(self, bbox, name):
        if self._downloading:
            return
        self._downloading = True
        self._cancel.clear()

        def progress(done, total, text):
            self.send({"t": "progress", "done": done, "total": total, "text": text})

        def work():
            try:
                r = sm.download_area(self.store, bbox, name, progress, self._cancel)
                if r["size_limited"]:
                    ok, msg = False, ("Stopped at the 50 MB limit of one download — "
                                      "zoom in and download smaller parts.")
                elif r["failed"]:
                    ok, msg = False, f"{r['failed']} tile(s) failed — press Download again to complete."
                else:
                    ok, msg = True, f"Saved for offline use: {r['new']} new tiles, {r['bytes'] / 1048576:.1f} MB."
            except sm.DownloadCancelled:
                ok, msg = False, "Download cancelled."
            except (urllib.error.URLError, OSError) as e:
                ok, msg = False, f"No internet connection ({getattr(e, 'reason', e)})."
            except Exception as e:  # noqa: BLE001
                ok, msg = False, f"Download failed: {e}"
            with self._cv:
                self._downloading = False
                if ok:
                    self._offline_until = 0.0
                self._queue += list(self._missing)     # show what was just saved
                self._missing.clear()
                self._cv.notify()
            self.send_areas()
            self.send({"t": "finished", "ok": ok, "text": msg})

        threading.Thread(target=work, daemon=True).start()


def main(argv):
    lower_priority()
    out, sys.stdout = sys.stdout.buffer, sys.stderr     # stdout carries only the protocol
    size = int(argv[0]) if argv else sr.TILE
    font = argv[1] if len(argv) > 1 else ""
    app = QGuiApplication(["map-worker"])               # needed for fonts; shows no window
    w = Worker(out, size, font)
    threading.Thread(target=w.read_commands, args=(sys.stdin.buffer,), daemon=True).start()
    w.run()
    del app
