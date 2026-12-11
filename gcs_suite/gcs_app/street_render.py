"""
Native street-map renderer: decodes OpenStreetMap vector tiles (OpenMapTiles schema) and
draws them as picture tiles. Runs only in the map process (map_worker.py), never in the
application itself. Zoom 0-14 come from the data, zoom 15-20 are drawn sharply from zoom 14.
"""
import math
import struct

from PyQt5.QtCore import QPointF, QRectF, Qt
from PyQt5.QtGui import (
    QBrush, QColor, QFont, QFontMetricsF, QImage, QPainter, QPainterPath, QPainterPathStroker,
    QPen
)

from . import street_map as sm

TILE = 256
DATA_MAXZ = sm.VECTOR_MAXZOOM     # 14

# ============================================================ vector tile decoder (MVT)
_WANTED = {"water", "landcover", "landuse", "park", "waterway", "building", "transportation",
           "transportation_name", "place", "water_name", "housenumber", "aeroway"}
_NAME_KEYS = ("name:en", "name_en", "name:latin", "name")
_PROPS = {"class", "subclass", "brunnel", "rank", "housenumber", *_NAME_KEYS}   # all others are skipped


def _varint(b, i):
    r = s = 0
    while True:
        c = b[i]
        i += 1
        r |= (c & 0x7F) << s
        if c < 0x80:
            return r, i
        s += 7


def _fields(b, i, end):
    while i < end:
        key, i = _varint(b, i)
        f, t = key >> 3, key & 7
        if t == 0:
            v, i = _varint(b, i)
            yield f, v
        elif t == 2:
            n, i = _varint(b, i)
            yield f, (i, i + n)
            i += n
        elif t == 5:
            yield f, bytes(b[i:i + 4])
            i += 4
        elif t == 1:
            yield f, bytes(b[i:i + 8])
            i += 8
        else:
            raise ValueError("bad protobuf wire type")


def _packed(b, s, e):
    out = []
    add = out.append
    r = sh = 0
    for c in bytes(b[s:e]):
        if c < 0x80:
            add(r | (c << sh))
            r = sh = 0
        else:
            r |= (c & 0x7F) << sh
            sh += 7
    return out


def _value(b, s, e):
    for f, v in _fields(b, s, e):
        if f == 1:
            return bytes(b[v[0]:v[1]]).decode("utf-8", "replace")
        if f == 2:
            return struct.unpack("<f", v)[0]
        if f == 3:
            return struct.unpack("<d", v)[0]
        if f in (4, 5):
            return v
        if f == 6:
            return (v >> 1) ^ -(v & 1)
        if f == 7:
            return bool(v)
    return None


def _geom(g):
    parts, cur, x, y, i, n = [], None, 0, 0, 0, len(g)
    while i < n:
        c = g[i]
        i += 1
        cmd, cnt = c & 7, c >> 3
        if cmd in (1, 2):
            for _ in range(cnt):
                dx, dy = g[i], g[i + 1]
                i += 2
                x += (dx >> 1) ^ -(dx & 1)
                y += (dy >> 1) ^ -(dy & 1)
                if cmd == 1:
                    cur = [(x, y)]
                    parts.append(cur)
                else:
                    cur.append((x, y))
    return parts


def _bbox(parts):
    xs = [pt[0] for part in parts for pt in part]
    ys = [pt[1] for part in parts for pt in part]
    return (min(xs), min(ys), max(xs), max(ys)) if xs else None


def decode(data):
    """-> {layer: (extent, [(geom_type, props, parts, bbox)])} for the layers we draw."""
    b = memoryview(data)
    out = {}
    for f, v in _fields(b, 0, len(b)):
        if f != 3:
            continue
        s, e = v
        name = None
        for f2, v2 in _fields(b, s, e):
            if f2 == 1:
                name = bytes(b[v2[0]:v2[1]]).decode("utf-8", "replace")
                break
        if name not in _WANTED:
            continue
        feats, keys, vals, extent = [], [], [], 4096
        for f2, v2 in _fields(b, s, e):
            if f2 == 2:
                feats.append(v2)
            elif f2 == 3:
                keys.append(bytes(b[v2[0]:v2[1]]).decode("utf-8", "replace"))
            elif f2 == 4:
                vals.append(v2)              # read only if used (names come in ~60 languages)
            elif f2 == 5:
                extent = v2
        fl = []
        ready = {}
        for fs, fe in feats:
            tags, gtype, geom = (), 0, ()
            for f3, v3 in _fields(b, fs, fe):
                if f3 == 2:
                    tags = _packed(b, *v3)
                elif f3 == 3:
                    gtype = v3
                elif f3 == 4:
                    geom = _packed(b, *v3)
            props = {}
            for k in range(0, len(tags) - 1, 2):
                try:
                    name_k, vi = keys[tags[k]], tags[k + 1]
                    if name_k in _PROPS:
                        if vi not in ready:
                            ready[vi] = _value(b, *vals[vi])
                        props[name_k] = ready[vi]
                except IndexError:
                    pass
            parts = _geom(geom)
            box = _bbox(parts)
            if box:
                fl.append((gtype, props, parts, box))
        out[name] = (extent, fl)
    return out


# ============================================================ style (Google-Maps-like)
C = {
    "land": "#f5f3ef", "water": "#a8d3f7", "water_line": "#a8d3f7", "water_text": "#3d75b5",
    "park": "#cce9c7", "wood": "#c5e3bf", "grass": "#d7edcf", "farm": "#eef0e1", "sand": "#f4ecd2",
    "residential": "#f0ede7", "industrial": "#eeeae5", "commercial": "#f5ede8", "hospital": "#f9e4e4",
    "school": "#f2eee0", "cemetery": "#d9e8d2", "pitch": "#cfe8cb", "airport": "#e9e7f0",
    "building": "#e6e2dc", "building_edge": "#d6d0c7",
    "motorway": "#fcd36b", "motorway_case": "#e2a63f", "trunk": "#fde08a", "trunk_case": "#e2b357",
    "primary": "#fff3b8", "primary_case": "#e3c87a", "road": "#ffffff", "road_case": "#d8d2c8",
    "path": "#cfc7ba", "rail": "#9e9e9e", "runway": "#d5d3dc",
    "text": "#5f6368", "text_dark": "#202124", "halo": "#ffffff", "place_minor": "#6f747a",
}
LANDCOVER = {"wood": "wood", "forest": "wood", "grass": "grass", "meadow": "grass", "park": "park",
             "farmland": "farm", "sand": "sand", "beach": "sand", "wetland": "grass", "scrub": "wood"}
LANDUSE = {"residential": "residential", "industrial": "industrial", "commercial": "commercial",
           "retail": "commercial", "hospital": "hospital", "school": "school", "university": "school",
           "college": "school", "kindergarten": "school", "cemetery": "cemetery", "pitch": "pitch",
           "stadium": "pitch", "playground": "park", "garden": "park", "zoo": "park", "military": "industrial",
           "railway": "industrial", "quarry": "sand", "theme_park": "park"}
# road class -> (fill, casing, width at z16 in px, min zoom)
ROADS = {
    "motorway": ("motorway", "motorway_case", 9.0, 5), "trunk": ("trunk", "trunk_case", 8.0, 6),
    "primary": ("primary", "primary_case", 7.5, 8), "secondary": ("road", "road_case", 7.0, 10),
    "tertiary": ("road", "road_case", 6.5, 11), "minor": ("road", "road_case", 5.0, 13),
    "service": ("road", "road_case", 3.2, 14), "raceway": ("road", "road_case", 3.0, 14),
    "busway": ("road", "road_case", 4.0, 13),
}
ROAD_ORDER = ["service", "raceway", "minor", "busway", "tertiary", "secondary", "primary", "trunk", "motorway"]
PLACE_SIZE = {"country": (14, True, 2), "state": (12, False, 5), "city": (15, True, 4), "town": (13, True, 9),
              "village": (11, True, 11), "suburb": (10, False, 12), "quarter": (9.5, False, 13),
              "neighbourhood": (9, False, 14), "hamlet": (10, False, 13), "island": (11, False, 10)}


def _name(props):
    for k in _NAME_KEYS:
        v = props.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _road_width(base, z):
    """Pixel width for a zoom (roads get wider when you zoom in, like Google Maps)."""
    return max(0.6, base * (2 ** ((z - 16) * 0.75)))


def render_tile(layers, z, x, y, size=TILE, dz=None, font_family=""):
    """Draw tile (z, x, y) from decoded data of tile (dz, x >> (z-dz), y >> (z-dz))."""
    img = QImage(size, size, QImage.Format_ARGB32_Premultiplied)
    img.fill(QColor(C["land"]))
    if layers is None:
        return img
    dz = z if dz is None else dz
    k = 1 << (z - dz)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.TextAntialiasing, True)
    px = size / TILE                       # 1 on normal screens, 2 on HiDPI

    # keep only what touches this tile (a zoom-17 tile is 1/64 of its zoom-14 data)
    near = {}
    for name, (extent, feats) in layers.items():
        unit, m = extent / k, 64.0 / TILE * extent / k       # margin 64 px: widest road and its edge
        x0, y0 = (x % k) * unit - m, (y % k) * unit - m
        x1, y1 = x0 + unit + 2 * m, y0 + unit + 2 * m
        near[name] = (extent, [f[:3] for f in feats
                               if f[3][0] <= x1 and f[3][2] >= x0 and f[3][1] <= y1 and f[3][3] >= y0])
    layers = near

    def xf(extent):
        s = size * k / extent
        ox, oy = (x % k) * size, (y % k) * size
        return s, ox, oy

    def poly_path(parts, extent):
        s, ox, oy = xf(extent)
        path = QPainterPath()
        path.setFillRule(Qt.OddEvenFill)
        for ring in parts:
            if len(ring) < 3:
                continue
            path.moveTo(ring[0][0] * s - ox, ring[0][1] * s - oy)
            for (a, b) in ring[1:]:
                path.lineTo(a * s - ox, b * s - oy)
            path.closeSubpath()
        return path

    def line_path(parts, extent):
        s, ox, oy = xf(extent)
        path = QPainterPath()
        for line in parts:
            if len(line) < 2:
                continue
            path.moveTo(line[0][0] * s - ox, line[0][1] * s - oy)
            for (a, b) in line[1:]:
                path.lineTo(a * s - ox, b * s - oy)
        return path

    tile_rect = QRectF(-2, -2, size + 4, size + 4)

    def fill_layer(name, color_of, min_z=0):
        if name not in layers or z < min_z:
            return
        extent, feats = layers[name]
        for gtype, props, parts in feats:
            if gtype != 3:
                continue
            col = color_of(props)
            if not col:
                continue
            path = poly_path(parts, extent)
            if path.boundingRect().intersects(tile_rect):
                p.fillPath(path, QColor(C[col]))

    p.setPen(Qt.NoPen)
    fill_layer("landcover", lambda pr: LANDCOVER.get(pr.get("class") or pr.get("subclass")))
    fill_layer("landuse", lambda pr: LANDUSE.get(pr.get("class")), min_z=10)
    fill_layer("park", lambda pr: "park")
    fill_layer("aeroway", lambda pr: "airport" if pr.get("class") in ("aerodrome", "apron") else None, 11)
    fill_layer("water", lambda pr: "water")

    # rivers / streams
    if "waterway" in layers:
        extent, feats = layers["waterway"]
        for gtype, props, parts in feats:
            if gtype != 2:
                continue
            w = {"river": 3.0, "canal": 2.5}.get(props.get("class"), 1.2) * (1.5 if z >= 15 else 1.0) * px
            p.strokePath(line_path(parts, extent), QPen(QColor(C["water_line"]), w, Qt.SolidLine, Qt.RoundCap))

    # buildings (zoom 15+)
    if z >= 15 and "building" in layers:
        extent, feats = layers["building"]
        pen = QPen(QColor(C["building_edge"]), 0.8 * px)
        brush = QBrush(QColor(C["building"]))
        for gtype, props, parts in feats:
            if gtype == 3:
                path = poly_path(parts, extent)
                p.fillPath(path, brush)
                p.strokePath(path, pen)

    # roads: casings first, then fills, minor first so main roads are on top
    road_paths = {}
    rails, paths_, runways = [], [], []
    if "transportation" in layers:
        extent, feats = layers["transportation"]
        for gtype, props, parts in feats:
            if gtype != 2:
                continue
            cls = props.get("class")
            if cls in ROADS:
                if z >= ROADS[cls][3]:
                    road_paths.setdefault(cls, []).append((line_path(parts, extent), props.get("brunnel")))
            elif cls in ("rail", "transit") and z >= 12 and props.get("brunnel") != "tunnel":
                rails.append(line_path(parts, extent))
            elif cls in ("path", "track", "bridleway") and z >= 16:
                paths_.append(line_path(parts, extent))
            elif cls == "aeroway" or props.get("class") == "runway":
                runways.append(line_path(parts, extent))
    for path in paths_:
        p.strokePath(path, QPen(QColor(C["path"]), 1.0 * px, Qt.DashLine, Qt.FlatCap))
    for stage in ("case", "fill"):
        for cls in ROAD_ORDER:
            fill, case, base, _ = ROADS[cls]
            w = _road_width(base, z) * px
            for path, brunnel in road_paths.get(cls, ()):
                if stage == "case":
                    cw = w + max(1.2, w * 0.25)
                    pen = QPen(QColor(C[case]), cw, Qt.DashLine if brunnel == "tunnel" else Qt.SolidLine,
                               Qt.RoundCap, Qt.RoundJoin)
                else:
                    col = QColor(C[fill])
                    if brunnel == "tunnel":
                        col.setAlpha(150)
                    pen = QPen(col, w, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
                p.strokePath(path, pen)
    for path in rails:
        p.strokePath(path, QPen(QColor(C["rail"]), 1.6 * px))
        if z >= 15:
            p.strokePath(path, QPen(QColor("#ffffff"), 0.8 * px, Qt.DashLine))

    # ------------------------------------------------------------ labels
    placed = []

    def free(r):
        if not QRectF(2, 2, size - 4, size - 4).contains(r):
            return False             # never cut a label at the tile edge
        for q in placed:
            if q.intersects(r):
                return False
        placed.append(r.adjusted(-3, -3, 3, 3))
        return True

    def halo_text(pt, text, font, color, angle=0.0):
        path = QPainterPath()
        path.addText(0, 0, font, text)
        br = path.boundingRect()
        p.save()
        p.translate(pt)
        p.rotate(angle)
        p.translate(-br.center())
        stroker = QPainterPathStroker()
        stroker.setWidth(3.0 * px)
        stroker.setJoinStyle(Qt.RoundJoin)
        p.fillPath(stroker.createStroke(path), QColor(255, 255, 255, 230))
        p.fillPath(path, QColor(color))
        p.restore()

    def font(pt_px, bold=False, italic=False):
        f = QFont(font_family) if font_family else QFont()
        f.setPixelSize(max(6, int(round(pt_px * px))))
        f.setBold(bold)
        f.setItalic(italic)
        return f

    def scaled(extent):
        s, ox, oy = xf(extent)
        return lambda a, b: QPointF(a * s - ox, b * s - oy)

    # places (cities, districts)
    if "place" in layers:
        extent, feats = layers["place"]
        to = scaled(extent)
        feats = sorted(feats, key=lambda f: f[1].get("rank") or 99)
        for gtype, props, parts in feats:
            cls = props.get("class")
            if cls not in PLACE_SIZE or not parts or not parts[0]:
                continue
            fs, bold, minz = PLACE_SIZE[cls]
            if z < minz or (cls in ("country", "state") and z > 9) or (cls in ("city", "town") and z > 15):
                continue
            text = _name(props)
            if not text:
                continue
            minor = cls in ("suburb", "quarter", "neighbourhood")
            if minor:
                text = text.upper()
            f = font(fs + (1 if z >= 15 and not minor else 0), bold)
            fm = QFontMetricsF(f)
            pt = to(*parts[0][0])
            r = QRectF(0, 0, fm.horizontalAdvance(text), fm.height())
            r.moveCenter(pt)
            if free(r):
                halo_text(pt, text, f, C["place_minor"] if minor else C["text_dark"])

    # street names along the road
    if "transportation_name" in layers and z >= 13:
        extent, feats = layers["transportation_name"]
        to = scaled(extent)
        order = {c: i for i, c in enumerate(reversed(ROAD_ORDER))}
        feats = sorted(feats, key=lambda f: order.get(f[1].get("class"), 50))
        for gtype, props, parts in feats:
            cls = props.get("class")
            if gtype != 2 or (cls in ("minor", "service") and z < 15) or cls in ("path", "track"):
                continue
            text = _name(props)
            if not text:
                continue
            f = font(10.5 if z >= 16 else 10)
            fm = QFontMetricsF(f)
            tw = fm.horizontalAdvance(text)
            best = None
            for line in parts:
                for i in range(len(line) - 1):
                    a, b = to(*line[i]), to(*line[i + 1])
                    ln = math.hypot(b.x() - a.x(), b.y() - a.y())
                    if ln > tw * 1.1 and (best is None or ln > best[0]):
                        best = (ln, a, b)
            if not best:
                continue
            _, a, b = best
            ang = math.degrees(math.atan2(b.y() - a.y(), b.x() - a.x()))
            if ang > 90:
                ang -= 180
            elif ang < -90:
                ang += 180
            mid = QPointF((a.x() + b.x()) / 2, (a.y() + b.y()) / 2)
            hw = (abs(math.cos(math.radians(ang))) * tw + abs(math.sin(math.radians(ang))) * fm.height()) / 2
            hh = (abs(math.sin(math.radians(ang))) * tw + abs(math.cos(math.radians(ang))) * fm.height()) / 2
            if free(QRectF(mid.x() - hw, mid.y() - hh, 2 * hw, 2 * hh)):
                halo_text(mid, text, f, C["text"], ang)

    # water names
    if "water_name" in layers and z >= 12:
        extent, feats = layers["water_name"]
        to = scaled(extent)
        for gtype, props, parts in feats:
            text = _name(props)
            if not text or not parts or not parts[0]:
                continue
            pts = parts[0]
            pt = to(*pts[len(pts) // 2])
            f = font(10.5, italic=True)
            fm = QFontMetricsF(f)
            r = QRectF(0, 0, fm.horizontalAdvance(text), fm.height())
            r.moveCenter(pt)
            if free(r):
                halo_text(pt, text, f, C["water_text"])

    # house numbers
    if "housenumber" in layers and z >= 18:
        extent, feats = layers["housenumber"]
        to = scaled(extent)
        f = font(9)
        fm = QFontMetricsF(f)
        for gtype, props, parts in feats:
            text = str(props.get("housenumber") or "")
            if not text or not parts or not parts[0]:
                continue
            pt = to(*parts[0][0])
            r = QRectF(0, 0, fm.horizontalAdvance(text), fm.height())
            r.moveCenter(pt)
            if free(r):
                halo_text(pt, text, f, "#8a8a8a")
    p.end()
    return img
