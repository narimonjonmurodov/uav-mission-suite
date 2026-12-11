"""
Detection datalink receiver (TCP 5055) - FIXED version of GroundControlStation.ReceiverThread.

Wire protocol is 100 % unchanged (air_transmitter.py does not need to know):
    [4B big-endian header len][header JSON][JPG][TXT]  ->  "ACK:<id>:OK\n" / "ACK:<id>:ERR_HASH\n"
Files are written to Documents/Unified-GCS-Data/session_YYYY-mm-dd_HH-MM-SS/<id>.jpg|.txt

Bugs fixed:
 1. STUCK RECEIVER (the "GCS receives nothing" bug). The old code served one connection
    at a time and blocked forever in recv() with no timeout. When the datalink died
    without a clean close (HM30 drop, Jetson reboot, transmitter restart) it never
    noticed, so every new connection from the Jetson waited in the listen backlog and
    never got an ACK. Now: every connection has its own thread, the NEWEST connection
    replaces the old one, TCP keepalive detects dead links, and a frame that stops
    half-way is dropped after FRAME_TIMEOUT_S.
 2. A retransmitted pair (ACK lost on the radio link) used to be treated as an ID
    conflict and opened a brand-new session folder. Now identical content is simply
    acknowledged again; only DIFFERENT content with the same id opens a new session.
 3. File names from the network were used as paths unchecked (path traversal).
    Header sizes are now validated too (garbage could allocate gigabytes).
 4. The QThread never stopped -> "QThread destroyed while running" crash on exit.
    stop() now closes sockets and joins the threads.
 5. On Windows SO_REUSEADDR lets two programs bind 5055 at once (one silently gets
    nothing). SO_EXCLUSIVEADDRUSE is used there; a busy port is reported clearly.

Start / Stop (Detections page buttons):
  * The app opens STOPPED. start() opens TCP 5055; every start() begins a NEW session folder
    (created when the first pair arrives) and resets the "images this run" counter.
  * stop() = pause. New connections are refused, so air_transmitter.py keeps the pairs on
    the Jetson and retries every 2 s (nothing is lost). A pair that is being received when
    Stop is pressed is finished, saved and ACKed first (max STOP_GRACE_S), so it is never
    saved here AND sent again later.
"""
import hashlib
import json
import os
import re
import socket
import struct
import sys
import threading
import time
from datetime import datetime

from PyQt5.QtCore import QObject, pyqtSignal

LISTEN_IP = "0.0.0.0"
LISTEN_PORT = 5055
FRAME_TIMEOUT_S = 30.0          # max time for one started frame to finish arriving
STOP_GRACE_S = 12.0             # Stop waits this long for a pair that is half received
MAX_HEADER = 64 * 1024
MAX_JPG = 64 * 1024 * 1024
MAX_TXT = 1024 * 1024
SAFE_NAME = re.compile(r"^[A-Za-z0-9_\-]{1,64}\.(jpg|txt)$")


def get_timestamp_session_name():
    return f"session_{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}"


def parse_txt_content(raw_text):
    info = {
        "image_id": "N/A", "timestamp": "N/A", "latitude": "N/A", "longitude": "N/A",
        "altitude_msl_m": "N/A", "altitude_rel_m": "N/A", "heading_deg": "N/A",
        "confidence": "N/A", "gps_status": "N/A", "raw_text": raw_text,
    }
    for line in raw_text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            val = v.strip()
            if val:
                info[k.strip().lower()] = val
    return info


def parse_txt_file(txt_path):
    if not os.path.exists(txt_path):
        info = parse_txt_content("")
        info["raw_text"] = "No GPS data (.txt) file found for this image."
        return info
    try:
        with open(txt_path, "r", encoding="utf-8", errors="replace") as f:
            return parse_txt_content(f.read())
    except Exception as e:
        info = parse_txt_content("")
        info["raw_text"] = f"Error reading file: {e}"
        return info


def _sha256_of_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _enable_keepalive(sock):
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    if sys.platform.startswith("win") and hasattr(socket, "SIO_KEEPALIVE_VALS"):
        try:
            sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 5000, 2000))  # on, idle 5 s, interval 2 s
        except OSError:
            pass
    else:
        for opt, val in (("TCP_KEEPIDLE", 5), ("TCP_KEEPINTVL", 2), ("TCP_KEEPCNT", 3)):
            if hasattr(socket, opt):
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, opt), val)
                except OSError:
                    pass


class _Stopped(Exception):
    pass


class DatalinkReceiver(QObject):
    # (session_name, seq_id, jpg_path, txt_path, parsed_info)
    capture_ready = pyqtSignal(str, str, str, str, dict)
    # state: "listening" | "linked" | "error" | "stopped" ; text: human readable
    status_changed = pyqtSignal(str, str)
    log = pyqtSignal(str)

    def __init__(self, base_dir, port=LISTEN_PORT, parent=None):
        super().__init__(parent)
        self.base_dir = base_dir
        self.port = port
        self.current_session_name = None
        self.current_run_session = None
        self.received_count = 0
        self.last_rx_time = None
        self._stop = threading.Event()        # Stop pressed: accept nothing new
        self._hard_stop = threading.Event()   # grace time over: abort even a half frame
        self._control_lock = threading.Lock() # start()/stop() never run at the same time
        self._server = None
        self._accept_thread = None
        self._conn_lock = threading.Lock()
        self._active_conn = None
        self._handlers = []
        self._write_lock = threading.Lock()
        os.makedirs(self.base_dir, exist_ok=True)

    # ------------------------------------------------------------------ control
    def start(self):
        """Open TCP 5055 and begin a new session. Safe to call from the GUI thread."""
        with self._control_lock:
            if self._accept_thread and self._accept_thread.is_alive():
                return
            self._handlers = [h for h in self._handlers if h.is_alive()]
            with self._write_lock:
                self.current_session_name = None   # next pair opens a new session folder
                self.current_run_session = None
            self.received_count = 0
            self.last_rx_time = None
            self._stop.clear()
            self._hard_stop.clear()
            self._accept_thread = threading.Thread(target=self._accept_loop, name="GCS-Accept", daemon=True)
            self._accept_thread.start()
            self._emit_log("Receiving STARTED (new session)")

    def stop(self, grace_s=STOP_GRACE_S):
        """Pause receiving. Blocks up to grace_s + a few s: call it from a worker thread
        (the Detections page does) - on app exit it is called with a short grace."""
        with self._control_lock:
            was_running = self.is_running()
            self._stop.set()
            srv = self._server
            if srv is not None:
                try:
                    srv.close()
                except OSError:
                    pass
            if self._accept_thread:
                self._accept_thread.join(timeout=3.0)
            # Let a pair that is half way through finish and get its ACK.
            deadline = time.monotonic() + max(0.0, grace_s)
            for t in list(self._handlers):
                t.join(timeout=max(0.0, deadline - time.monotonic()))
            self._hard_stop.set()
            with self._conn_lock:
                conn = self._active_conn
            if conn is not None:
                self._kill(conn)
            for t in list(self._handlers):
                t.join(timeout=2.0)
            self._handlers = [h for h in self._handlers if h.is_alive()]
            if was_running:
                self._emit_log("Receiving STOPPED - new pairs wait on the Jetson")
            self._emit_status("stopped", "STOPPED")

    def is_running(self):
        return bool(self._accept_thread and self._accept_thread.is_alive())

    # ------------------------------------------------------------------ internals
    def _emit_status(self, state, text):
        try:
            self.status_changed.emit(state, text)
        except RuntimeError:
            pass

    def _emit_log(self, text):
        try:
            self.log.emit(f"{datetime.now().strftime('%H:%M:%S')}  {text}")
        except RuntimeError:
            pass

    @staticmethod
    def _kill(conn):
        try:
            conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            conn.close()
        except OSError:
            pass

    def _open_server(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if sys.platform.startswith("win") and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((LISTEN_IP, self.port))
        srv.listen(5)
        srv.settimeout(0.5)
        return srv

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                self._server = self._open_server()
            except OSError as e:
                busy = getattr(e, "errno", None) in (98, 10048, 48)
                msg = (f"PORT {self.port} IN USE - close the other GCS program" if busy
                       else f"NETWORK ERROR ({e}) - retrying")
                self._emit_status("error", msg)
                self._stop.wait(2.0)
                continue

            self._emit_status("listening", f"LISTENING ON PORT {self.port}")
            self._emit_log(f"Listening on TCP {self.port}")
            try:
                while not self._stop.is_set():
                    try:
                        conn, addr = self._server.accept()
                    except socket.timeout:
                        continue
                    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 262144)
                    _enable_keepalive(conn)
                    conn.settimeout(1.0)

                    # Newest connection wins: the Jetson only reconnects when its old link is dead.
                    with self._conn_lock:
                        old = self._active_conn
                        self._active_conn = conn
                    if old is not None:
                        self._emit_log("New air-unit connection - closing the previous (dead) one")
                        self._kill(old)

                    t = threading.Thread(target=self._handle_conn, args=(conn, addr),
                                         name=f"GCS-Conn-{addr[0]}", daemon=True)
                    self._handlers = [h for h in self._handlers if h.is_alive()] + [t]
                    t.start()
            except OSError as e:
                if not self._stop.is_set():
                    self._emit_status("error", f"NETWORK ADAPTER ERROR ({e}) - retrying")
                    self._stop.wait(1.0)
            finally:
                try:
                    self._server.close()
                except OSError:
                    pass
                self._server = None

    def _recv_exact(self, conn, n, idle_ok):
        """Read exactly n bytes. While idle_ok and nothing read yet, waiting is unlimited
        (the link may be quiet for minutes between detections); once a frame started,
        it must complete within FRAME_TIMEOUT_S."""
        buf = bytearray()
        started = None if idle_ok else time.monotonic()
        while len(buf) < n:
            # Idle (between pairs): Stop ends the connection at once. Inside a pair: finish
            # it first (so it gets its ACK) unless the grace time is over.
            if self._hard_stop.is_set() or (started is None and self._stop.is_set()):
                raise _Stopped()
            try:
                chunk = conn.recv(min(65536, n - len(buf)))
            except socket.timeout:
                if started is not None and time.monotonic() - started > FRAME_TIMEOUT_S:
                    raise TimeoutError("frame transfer stalled")
                continue
            if not chunk:
                return None
            if started is None:
                started = time.monotonic()
            buf.extend(chunk)
        return bytes(buf)

    def _handle_conn(self, conn, addr):
        peer = addr[0]
        self._emit_status("linked", f"AIR UNIT LINKED ({peer})")
        self._emit_log(f"Air unit connected from {peer}")
        reason = "closed by air unit"
        try:
            while not self._stop.is_set():
                raw_len = self._recv_exact(conn, 4, idle_ok=True)
                if not raw_len:
                    break
                header_len = struct.unpack("!I", raw_len)[0]
                if not 0 < header_len <= MAX_HEADER:
                    raise ValueError(f"bad header length {header_len}")
                header_bytes = self._recv_exact(conn, header_len, idle_ok=False)
                if not header_bytes:
                    break
                header = json.loads(header_bytes.decode("utf-8"))

                seq_id = str(header["id"])
                jpg_size, txt_size = int(header["jpg_size"]), int(header["txt_size"])
                if not (0 <= jpg_size <= MAX_JPG and 0 <= txt_size <= MAX_TXT):
                    raise ValueError(f"bad payload sizes jpg={jpg_size} txt={txt_size}")

                jpg_bytes = self._recv_exact(conn, jpg_size, idle_ok=False)
                if jpg_bytes is None:
                    break
                txt_bytes = self._recv_exact(conn, txt_size, idle_ok=False)
                if txt_bytes is None:
                    break

                jpg_sha = hashlib.sha256(jpg_bytes).hexdigest()
                txt_sha = hashlib.sha256(txt_bytes).hexdigest()
                if jpg_sha != header["jpg_sha256"] or txt_sha != header["txt_sha256"]:
                    conn.sendall(f"ACK:{seq_id}:ERR_HASH\n".encode("utf-8"))
                    self._emit_log(f"#{seq_id} checksum mismatch - asked air unit to resend")
                    continue

                jpg_name = str(header["jpg_name"])
                txt_name = str(header["txt_name"])
                if not (SAFE_NAME.match(jpg_name) and SAFE_NAME.match(txt_name)):
                    raise ValueError(f"unsafe file names {header['jpg_name']!r} / {header['txt_name']!r}")

                result = self._store(seq_id, jpg_name, txt_name, jpg_bytes, txt_bytes, jpg_sha, txt_sha)
                # ACK only after the files are safely on disk (same rule as before).
                conn.sendall(f"ACK:{seq_id}:OK\n".encode("utf-8"))

                if result is None:
                    self._emit_log(f"#{seq_id} duplicate (re-sent after lost ACK) - acknowledged again")
                    continue
                session_name, final_jpg, final_txt = result
                self.received_count += 1
                self.last_rx_time = datetime.now()
                parsed = parse_txt_content(txt_bytes.decode("utf-8", errors="replace"))
                self._emit_log(f"#{seq_id} received ({len(jpg_bytes) // 1024} KB, "
                               f"GPS {parsed.get('gps_status', 'N/A')})")
                try:
                    self.capture_ready.emit(session_name, seq_id, final_jpg, final_txt, parsed)
                except RuntimeError:
                    pass
        except _Stopped:
            reason = "receiver stopped"
        except Exception as e:  # noqa: BLE001
            reason = f"{type(e).__name__}: {e}"
        finally:
            self._kill(conn)
            with self._conn_lock:
                still_active = self._active_conn is conn
                if still_active:
                    self._active_conn = None
            if not still_active:
                reason = "replaced by a newer connection"
            if not self._stop.is_set():
                self._emit_log(f"Air unit link ended ({reason})")
                if still_active:
                    self._emit_status("listening", f"LISTENING ON PORT {self.port} (link lost)")

    def _store(self, seq_id, jpg_name, txt_name, jpg_bytes, txt_bytes, jpg_sha, txt_sha):
        """Write the pair atomically. Returns (session, jpg, txt) or None for a duplicate."""
        with self._write_lock:
            if self.current_run_session is not None:
                cj = os.path.join(self.current_run_session, jpg_name)
                ct = os.path.join(self.current_run_session, txt_name)
                if os.path.exists(cj) or os.path.exists(ct):
                    try:
                        same = (os.path.exists(cj) and os.path.exists(ct)
                                and _sha256_of_file(cj) == jpg_sha and _sha256_of_file(ct) == txt_sha)
                    except OSError:
                        same = False
                    if same:
                        return None
                    self.current_run_session = None  # real id conflict -> new session

            if self.current_run_session is None:
                name = get_timestamp_session_name()
                candidate, n = name, 2
                while os.path.exists(os.path.join(self.base_dir, candidate)):  # never reuse a folder
                    candidate, n = f"{name}_{n}", n + 1
                self.current_session_name = candidate
                self.current_run_session = os.path.join(self.base_dir, candidate)
                os.makedirs(self.current_run_session, exist_ok=True)

            final_jpg = os.path.join(self.current_run_session, jpg_name)
            final_txt = os.path.join(self.current_run_session, txt_name)
            for final, data in ((final_jpg, jpg_bytes), (final_txt, txt_bytes)):
                tmp = final + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(data)
                    f.flush()
                os.replace(tmp, final)
            return self.current_session_name, final_jpg, final_txt
