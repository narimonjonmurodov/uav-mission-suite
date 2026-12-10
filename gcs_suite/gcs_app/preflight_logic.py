"""
Pure parsing / decision logic for the pre-flight check (no Qt, no SSH -> easy to test).

Source of truth is run.py's own log line, printed every 2 s:
  [Flight Status] FPS: 18.3 | Active Targets: 0 | Alt MSL:  920.5m | GPS: 3D_LOCK | Sats: 14 | HDOP: 0.80 | Pos: 39.9333635,32.8597419
(The Sats/HDOP/Pos part only exists in the updated run.py; older run.py is still understood.)
"""
import re

STATUS_RE = re.compile(
    r"\[Flight Status\]\s*FPS:\s*([\d.]+)\s*\|\s*Active Targets:\s*(\d+)\s*\|\s*"
    r"Alt MSL:\s*([-\d.]+)m\s*\|\s*GPS:\s*(\S+)"
    r"(?:\s*\|\s*Sats:\s*(-?\d+)\s*\|\s*HDOP:\s*([-\d.]+)\s*\|\s*Pos:\s*([-\d.]+),([-\d.]+))?"
)
FC_FOUND_RE = re.compile(r"\[MAVLink\] Flight controller found on (\S+) \(sys=(\d+) type=(\d+) autopilot=(\d+)\)")
JOURNAL_UNIX_RE = re.compile(r"^(\d+(?:\.\d+)?)\s+\S+\s+[^:]+:\s?(.*)$")

GOOD_FIX = ("3D_LOCK", "DGPS", "RTK_FLOAT", "RTK_FIXED")
NO_LINK = ("NO_HEARTBEAT", "LINK_LOST")
MIN_SATS = 6
MAX_STATUS_AGE_S = 15.0

AUTOPILOTS = {3: "ArduPilot", 12: "PX4", 0: "generic"}
VEHICLE_TYPES = {1: "fixed wing", 2: "quadrotor", 13: "hexarotor", 14: "octorotor", 19: "VTOL",
                 20: "VTOL", 21: "VTOL", 22: "VTOL"}


def parse_journal(text):
    """Return list of (unix_ts, message) from `journalctl -o short-unix` output."""
    out = []
    for line in text.splitlines():
        m = JOURNAL_UNIX_RE.match(line.strip())
        if m:
            out.append((float(m.group(1)), m.group(2)))
    return out


def latest_status(entries):
    """Newest [Flight Status] line as a dict, or None."""
    for ts, msg in reversed(entries):
        m = STATUS_RE.search(msg)
        if m:
            d = {
                "ts": ts, "fps": float(m.group(1)), "targets": int(m.group(2)),
                "alt_msl": float(m.group(3)), "gps": m.group(4),
                "sats": None, "hdop": None, "lat": None, "lon": None,
            }
            if m.group(5) is not None:
                d["sats"] = int(m.group(5))
                d["hdop"] = float(m.group(6))
                d["lat"] = float(m.group(7))
                d["lon"] = float(m.group(8))
            return d
    return None


def latest_fc_info(entries):
    for ts, msg in reversed(entries):
        m = FC_FOUND_RE.search(msg)
        if m:
            ap = int(m.group(4))
            vt = int(m.group(3))
            return (f"{AUTOPILOTS.get(ap, f'autopilot {ap}')}, "
                    f"{VEHICLE_TYPES.get(vt, f'vehicle type {vt}')}, system id {m.group(2)}")
    return None


def recent_errors(entries, since_ts, limit=3):
    keys = ("[Fatal", "[Error]", "Traceback", "[Disk Writer] ERROR", "[MAVLink Warning]")
    errs = [msg for ts, msg in entries if ts >= since_ts and any(k in msg for k in keys)]
    return errs[-limit:]


def evaluate(status, now_ts):
    """Turn the newest status line into check rows: list of (key, state, title, detail)."""
    rows = []
    if status is None:
        rows.append(("vision", "error", "Vision pipeline (run.py)",
                     "No “[Flight Status]” line in the journal. run.py is not running, still starting, "
                     "or its output is buffered (set PYTHONUNBUFFERED=1)."))
        for key, title in (("fc", "Flight controller link"), ("fix", "GPS fix"),
                           ("sats", "Satellites"), ("pos", "GPS position")):
            rows.append((key, "idle", title, "Not checked — run.py status unavailable."))
        return rows

    age = now_ts - status["ts"]
    if age > MAX_STATUS_AGE_S:
        rows.append(("vision", "error", "Vision pipeline (run.py)",
                     f"Last status line is {age:.0f} s old — run.py stopped or is stuck."))
    elif status["fps"] <= 0.5:
        rows.append(("vision", "error", "Vision pipeline (run.py)",
                     f"Running but processing only {status['fps']:.1f} FPS — camera stream problem."))
    else:
        rows.append(("vision", "ok", "Vision pipeline (run.py)",
                     f"Running at {status['fps']:.1f} FPS, {status['targets']} active target(s), "
                     f"status {age:.0f} s ago."))

    gps = status["gps"]
    if gps in NO_LINK:
        rows.append(("fc", "error", "Flight controller link",
                     f"run.py reports {gps}: it receives NO MAVLink from the flight controller. "
                     f"Check mav_splitter service, FC power, UART wiring and baud rate."))
    else:
        rows.append(("fc", "ok", "Flight controller link", f"run.py receives MAVLink (GPS state {gps})."))

    if gps in GOOD_FIX:
        rows.append(("fix", "ok", "GPS fix", f"{gps}"))
    elif gps in NO_LINK:
        rows.append(("fix", "idle", "GPS fix", "Unknown — no flight-controller link."))
    elif gps == "STALE":
        rows.append(("fix", "error", "GPS fix", "STALE: no fresh position from the FC (> 1.5 s)."))
    else:
        rows.append(("fix", "error", "GPS fix", f"{gps} — wait for 3D lock (open sky, wait 1–2 min)."))

    sats = status["sats"]
    if sats is None:
        rows.append(("sats", "warn", "Satellites", "Not reported by this run.py version (install the updated run.py)."))
    elif gps in NO_LINK:
        rows.append(("sats", "idle", "Satellites", "Unknown — no flight-controller link."))
    elif sats >= MIN_SATS:
        hd = f", HDOP {status['hdop']:.2f}" if status["hdop"] is not None and status["hdop"] >= 0 else ""
        rows.append(("sats", "ok", "Satellites", f"{sats} satellites{hd}"))
    else:
        rows.append(("sats", "error", "Satellites", f"Only {sats} satellites (need ≥ {MIN_SATS})."))

    lat, lon = status["lat"], status["lon"]
    if lat is None:
        rows.append(("pos", "warn", "GPS position", "Not reported by this run.py version."))
    elif gps in NO_LINK:
        rows.append(("pos", "idle", "GPS position", "Unknown — no flight-controller link."))
    elif abs(lat) < 1e-7 and abs(lon) < 1e-7:
        rows.append(("pos", "error", "GPS position", "0.0, 0.0 — no valid position yet."))
    else:
        rows.append(("pos", "ok", "GPS position",
                     f"{lat:.7f}, {lon:.7f}   ·   Alt MSL {status['alt_msl']:.1f} m"))
    return rows
