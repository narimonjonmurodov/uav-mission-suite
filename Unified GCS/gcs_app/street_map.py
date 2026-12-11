"""
Offline STREET map data (OpenStreetMap, served by OpenFreeMap) - storage and download.

Works like Mission Planner's map cache:
    * With internet, every map tile you look at is kept.
    * Before a mission press "Download this view": the area is stored for zoom 0-14 so it
      works later WITHOUT internet.
    * Nothing runs when the app starts; nothing needs a home point.
Storage and network functions are used only by the map process (map_worker.py); the
application itself uses only the geometry functions.

Why OpenFreeMap: its terms explicitly allow apps to download areas for offline use
(https://openfreemap.org/tos/): each download max 3,000 tiles and 50 MB, max 4 parallel
requests, and a User-Agent that names the app. Attribution is shown on the map.
Google Maps and tile.openstreetmap.org forbid offline downloading, so they are not used.

Everything is in ONE file:  Documents/Unified-GCS-Maps/streetmap.sqlite
"""
import gzip
import json
import math
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

APP_VERSION = "1.0"
USER_AGENT = f"MNM-GCS-Suite/{APP_VERSION} (ground station offline street map)"
TILEJSON_URL = "https://tiles.openfreemap.org/planet"
MAX_TILES_PER_DOWNLOAD = 3000                  # OpenFreeMap offline limit
MAX_BYTES_PER_DOWNLOAD = 50 * 1024 * 1024      # OpenFreeMap offline limit
PARALLEL_REQUESTS = 4                          # OpenFreeMap offline limit
VECTOR_MAXZOOM = 14                            # the map draws zoom 15-20 from zoom 14


def maps_dir():
    return os.path.join(os.path.expanduser("~"), "Documents", "Unified-GCS-Maps")


# ============================================================ geometry
def lonlat_to_tile(lon, lat, z):
    lat = max(min(lat, 85.0511), -85.0511)
    n = 2 ** z
    x = int((lon + 180.0) / 360.0 * n)
    y = int((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n)
    return min(max(x, 0), n - 1), min(max(y, 0), n - 1)


def area_bbox(lat, lon, radius_km):
    """(min_lon, min_lat, max_lon, max_lat) of a square around a point."""
    dlat = radius_km / 111.32
    dlon = radius_km / (111.32 * max(math.cos(math.radians(lat)), 0.01))
    return lon - dlon, max(lat - dlat, -85.0), lon + dlon, min(lat + dlat, 85.0)


def tiles_in_bbox(bbox, zmin, zmax):
    min_lon, min_lat, max_lon, max_lat = bbox
    out = []
    for z in range(zmin, zmax + 1):
        x0, y0 = lonlat_to_tile(min_lon, max_lat, z)
        x1, y1 = lonlat_to_tile(max_lon, min_lat, z)
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                out.append((z, x, y))
    return out


# Average tile size (KB) measured in central Tashkent; zoom 2-3 tiles are big but few.
_KB_PER_TILE = {0: 100, 1: 250, 2: 1600, 3: 1300, 4: 450, 5: 300, 12: 100, 13: 120, 14: 220}


def estimate_bbox(bbox):
    """-> (tiles, approx_MB) for downloading this box (city-size, on the safe side)."""
    n, kb = 0, 0.0
    for z in range(0, VECTOR_MAXZOOM + 1):
        c = len(tiles_in_bbox(bbox, z, z))
        n += c
        kb += c * _KB_PER_TILE.get(z, 150)
    return n, kb / 1024.0


def bbox_size_km(bbox):
    min_lon, min_lat, max_lon, max_lat = bbox
    lat = (min_lat + max_lat) / 2
    return ((max_lon - min_lon) * 111.32 * math.cos(math.radians(lat)), (max_lat - min_lat) * 111.32)


def fits_one_download(bbox):
    n, mb = estimate_bbox(bbox)
    return n <= MAX_TILES_PER_DOWNLOAD and mb <= MAX_BYTES_PER_DOWNLOAD / 1048576


# ============================================================ storage
class Store:
    def __init__(self, path=None):
        self.path = path or os.path.join(maps_dir(), "streetmap.sqlite")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS tiles (kind TEXT, z INTEGER, x INTEGER, y INTEGER,
                    data BLOB, fetched REAL, PRIMARY KEY (kind, z, x, y));
                CREATE TABLE IF NOT EXISTS res (key TEXT PRIMARY KEY, data BLOB, fetched REAL);
                CREATE TABLE IF NOT EXISTS dl_areas (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT,
                    min_lon REAL, min_lat REAL, max_lon REAL, max_lat REAL, created REAL,
                    tiles INTEGER, bytes INTEGER, complete INTEGER);
            """)
            self._db.commit()

    def tile(self, kind, z, x, y):
        with self._lock:
            row = self._db.execute("SELECT data FROM tiles WHERE kind=? AND z=? AND x=? AND y=?",
                                   (kind, z, x, y)).fetchone()
        return row[0] if row else None

    def has_tile(self, kind, z, x, y):
        with self._lock:
            return self._db.execute("SELECT 1 FROM tiles WHERE kind=? AND z=? AND x=? AND y=?",
                                    (kind, z, x, y)).fetchone() is not None

    def put_tile(self, kind, z, x, y, data):
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO tiles VALUES (?,?,?,?,?,?)",
                             (kind, z, x, y, sqlite3.Binary(data), time.time()))
            self._db.commit()

    def res(self, key):
        with self._lock:
            row = self._db.execute("SELECT data FROM res WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def put_res(self, key, data):
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO res VALUES (?,?,?)",
                             (key, sqlite3.Binary(data), time.time()))
            self._db.commit()

    def areas(self):
        with self._lock:
            rows = self._db.execute("SELECT id, name, min_lon, min_lat, max_lon, max_lat, created, tiles, "
                                    "bytes, complete FROM dl_areas ORDER BY created DESC").fetchall()
        keys = ("id", "name", "min_lon", "min_lat", "max_lon", "max_lat", "created", "tiles", "bytes", "complete")
        return [dict(zip(keys, r)) for r in rows]

    def add_area(self, name, bbox, tiles, nbytes, complete):
        with self._lock:
            self._db.execute("INSERT INTO dl_areas (name, min_lon, min_lat, max_lon, max_lat, created, tiles, "
                             "bytes, complete) VALUES (?,?,?,?,?,?,?,?,?)",
                             (name, *bbox, time.time(), tiles, nbytes, int(bool(complete))))
            self._db.commit()

    def delete_area(self, area_id):
        """Delete an area and its tiles that no other area needs."""
        areas = self.areas()
        target = next((a for a in areas if a["id"] == area_id), None)
        if not target:
            return 0
        keep = set()
        for a in areas:
            if a["id"] != area_id:
                keep.update(tiles_in_bbox((a["min_lon"], a["min_lat"], a["max_lon"], a["max_lat"]),
                                          0, VECTOR_MAXZOOM))
        bb = (target["min_lon"], target["min_lat"], target["max_lon"], target["max_lat"])
        # zoom < 6 tiles cover whole countries and are shared by everything: keep them
        drop = [("v",) + t for t in tiles_in_bbox(bb, 6, VECTOR_MAXZOOM) if t not in keep]
        with self._lock:
            self._db.executemany("DELETE FROM tiles WHERE kind=? AND z=? AND x=? AND y=?", drop)
            self._db.execute("DELETE FROM dl_areas WHERE id=?", (area_id,))
            self._db.commit()
        return len(drop)

    def clear_all(self):
        with self._lock:
            self._db.execute("DELETE FROM tiles")
            self._db.execute("DELETE FROM dl_areas")
            self._db.commit()
            self._db.execute("VACUUM")

    def stats(self):
        with self._lock:
            return self._db.execute("SELECT count(*), coalesce(sum(length(data)),0) FROM tiles").fetchone()

    def covering_area(self, lat, lon):
        for a in self.areas():
            if a["min_lon"] <= lon <= a["max_lon"] and a["min_lat"] <= lat <= a["max_lat"]:
                return a
        return None

    def close(self):
        with self._lock:
            self._db.close()


# ============================================================ network
def _fetch(url, timeout=15.0):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
    if data[:2] == b"\x1f\x8b":        # gzip-compressed protobuf -> store plain
        data = gzip.decompress(data)
    return data


def vector_template(store, refresh=False):
    """Tile URL template from OpenFreeMap's TileJSON (stored; refreshed on each download)."""
    raw = None if refresh else store.res("tilejson.json")
    if raw is None:
        raw = _fetch(TILEJSON_URL, timeout=8.0)
        json.loads(raw.decode("utf-8"))["tiles"][0]   # validate before storing
        store.put_res("tilejson.json", raw)
    return json.loads(raw.decode("utf-8"))["tiles"][0]


def fetch_tile(tpl, z, x, y, timeout=8.0):
    """Tile bytes; b"" when the server has no tile there (sea / empty land)."""
    url = tpl.replace("{z}", str(z)).replace("{x}", str(x)).replace("{y}", str(y))
    try:
        return _fetch(url, timeout)
    except urllib.error.HTTPError as e:
        if e.code in (204, 404):
            return b""
        raise


class DownloadCancelled(Exception):
    pass


def download_area(store, bbox, name, progress, cancel):
    """Store zoom 0-14 for bbox. Runs in a worker thread. Returns a result dict."""
    progress(0, 0, "Connecting to OpenFreeMap…")
    tpl = vector_template(store, refresh=True)
    jobs = tiles_in_bbox(bbox, 0, VECTOR_MAXZOOM)
    if len(jobs) > MAX_TILES_PER_DOWNLOAD:
        raise ValueError(f"Area too big for one download ({len(jobs)} tiles, limit {MAX_TILES_PER_DOWNLOAD}).")
    todo = [t for t in jobs if not store.has_tile("v", *t)]
    total, done, nbytes, failed = len(todo), 0, 0, 0
    progress(0, total, f"Downloading {total} tiles ({len(jobs) - total} already stored)…")

    def get(t):
        if cancel.is_set():
            return t, None
        for attempt in range(3):
            try:
                return t, fetch_tile(tpl, *t, timeout=15.0)
            except (urllib.error.URLError, OSError, ValueError):
                if cancel.is_set():
                    break
                time.sleep(1.0 + attempt)
        return t, None

    size_limited = False
    with ThreadPoolExecutor(max_workers=PARALLEL_REQUESTS) as pool:
        for fut in as_completed([pool.submit(get, t) for t in todo]):
            t, data = fut.result()
            if data is None:
                failed += 1
            else:
                store.put_tile("v", *t, data)
                nbytes += len(data)
            done += 1
            if nbytes > MAX_BYTES_PER_DOWNLOAD and not size_limited:
                size_limited = True
                cancel.set()                    # 50 MB limit per download
            if done % 8 == 0 or done == total:
                progress(done, total, f"{done} / {total} tiles · {nbytes / 1048576:.1f} MB")
    if cancel.is_set() and not size_limited:
        raise DownloadCancelled()
    complete = failed == 0 and not size_limited
    store.add_area(name, bbox, len(jobs), nbytes, complete)
    return {"tiles": len(jobs), "new": done - failed, "failed": failed, "bytes": nbytes,
            "size_limited": size_limited, "complete": complete}
