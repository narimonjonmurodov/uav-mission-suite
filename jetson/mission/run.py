import os
import sys
import cv2
import time
import math
import queue
import signal
import threading
import traceback
import ctypes
import datetime
import numpy as np

# Line-buffered output: every print() reaches `journalctl -u <service> -f` immediately.
# (Under systemd stdout is a pipe and Python would otherwise hold logs in an 8 KB buffer.)
try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except AttributeError:
    pass
import tensorrt as trt
from pymavlink import mavutil

# ==============================================================================
# NATIVE CUDA RUNTIME VIA CTYPES
# ==============================================================================
try:
    cudart = ctypes.CDLL("libcudart.so")
except OSError:
    cudart = ctypes.CDLL("/usr/local/cuda/lib64/libcudart.so")

cudart.cudaMalloc.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_size_t]
cudart.cudaMalloc.restype = ctypes.c_int
cudart.cudaFree.argtypes = [ctypes.c_void_p]
cudart.cudaFree.restype = ctypes.c_int
cudart.cudaMemcpyAsync.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_void_p]
cudart.cudaMemcpyAsync.restype = ctypes.c_int
cudart.cudaStreamCreate.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
cudart.cudaStreamCreate.restype = ctypes.c_int
cudart.cudaStreamSynchronize.argtypes = [ctypes.c_void_p]
cudart.cudaStreamSynchronize.restype = ctypes.c_int
cudart.cudaStreamDestroy.argtypes = [ctypes.c_void_p]
cudart.cudaStreamDestroy.restype = ctypes.c_int

CUDA_MEMCPY_HOST_TO_DEVICE = 1
CUDA_MEMCPY_DEVICE_TO_HOST = 2

# ==============================================================================
# CONFIGURATION  (edit the values here, then restart the service)
# ==============================================================================
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# --- Model -------------------------------------------------------------------
# Main model. To switch to the other one, use:  os.path.join(SCRIPT_DIR, "best.engine")
ENGINE_PATH = os.path.join(SCRIPT_DIR, "sulton", "best.engine")

# --- Camera / flight controller ---------------------------------------------
RTSP_URL = "rtsp://192.168.144.25:8554/main.264"
SERIAL_PORT = "udpin:127.0.0.1:14551"   # comes from mav_splitter.py
BAUD_RATE = 115200

FRAME_WIDTH = 1920
FRAME_HEIGHT = 1080
MODEL_HEIGHT = 1088
MODEL_WIDTH = 1920

# --- Detection ---------------------------------------------------------------
CONF_THRESHOLD = 0.70    # minimum confidence for a person (0.0 - 1.0). Higher = fewer false alarms.
IOU_THRESHOLD = 0.50     # NMS overlap: two boxes overlapping more than this are the same person.

# --- Tracking (one ID per person) -------------------------------------------
TRACK_LOST_TIMEOUT_S = 5.0     # person hidden up to this many seconds keeps the same ID; longer = new ID
MATCH_MIN_RADIUS_PX = 60       # a detection this close (pixels) to a person's last position is the same person
MATCH_SIZE_FACTOR = 1.5        # ...or closer than 1.5 x the box diagonal (big/near people move more pixels)
MATCH_GROW_PX_PER_S = 80       # search radius grows this much per second while a person is hidden

# --- Saved image -------------------------------------------------------------
CROP_SIZE = 640                # saved image is CROP_SIZE x CROP_SIZE (keeps the datalink light)
BOX_COLOR = (0, 0, 255)        # BGR red
BOX_THICKNESS = 2
DRAW_ID_LABELS = True          # write "ID 3" above every box in the saved image

OUTPUT_DIR = os.path.join(SCRIPT_DIR, "images")  # same folder air_transmitter.py watches

RUNNING = True

def signal_handler(signum, frame):
    global RUNNING
    print(f"\n[Shutdown] Signal {signum} received. Halting pipeline...")
    RUNNING = False

signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)

# ==============================================================================
# 1. HARDWARE-ACCELERATED GSTREAMER PIPELINE (ZERO-TEAR RTSP)
# ==============================================================================
def get_gstreamer_rtsp_pipeline(rtsp_url):
    # Rule 2: drop-on-latency removed, latency=200 for crisp H.265 P-frames
    return (
        f"rtspsrc location={rtsp_url} protocols=udp latency=200 ! "
        f"rtph265depay ! "
        f"h265parse ! "
        f"nvv4l2decoder enable-max-performance=1 drop-frame-interval=0 ! "
        f"nvvidconv ! "
        f"video/x-raw, format=BGRx ! "
        f"queue max-size-buffers=2 leaky=downstream ! "
        f"appsink drop=true sync=false max-buffers=1"
    )

# ==============================================================================
# 2. THREADED RTSP STREAM READER & INDEPENDENT WATCHDOG
# ==============================================================================
class RTSPStreamReader(threading.Thread):
    def __init__(self, pipeline_str):
        super().__init__(daemon=True)
        self.pipeline_str = pipeline_str
        self.cap = None
        self.frame_queue = queue.Queue(maxsize=1)
        self.running = True
        self.stream_ready = False
        self.last_frame_mono = time.monotonic()
        self.lock = threading.Lock()

    def run(self):
        try:
            self.cap = cv2.VideoCapture(self.pipeline_str, cv2.CAP_GSTREAMER)
            if not self.cap.isOpened():
                print("[Fatal] Could not open RTSP GStreamer pipeline.")
                os.kill(os.getpid(), signal.SIGTERM)
                return

            with self.lock:
                self.last_frame_mono = time.monotonic()

            while self.running and RUNNING:
                ret, frame = self.cap.read()
                if not ret or frame is None:
                    time.sleep(0.002)
                    continue

                with self.lock:
                    self.last_frame_mono = time.monotonic()
                    self.stream_ready = True

                if self.frame_queue.full():
                    try:
                        self.frame_queue.get_nowait()
                    except queue.Empty:
                        pass
                try:
                    self.frame_queue.put_nowait(frame)
                except queue.Full:
                    pass
        finally:
            if self.cap is not None and self.cap.isOpened():
                try:
                    self.cap.release()
                except Exception:
                    pass

    def get_latest_frame(self, timeout=0.05):
        try:
            return self.frame_queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def stop(self):
        self.running = False
        self.join(timeout=1.5)

class StreamWatchdog(threading.Thread):
    # Rule 3: Non-Blocking Watchdog handling Ethernet drops natively
    def __init__(self, reader, timeout_sec=2.0):
        super().__init__(daemon=True)
        self.reader = reader
        self.timeout_sec = timeout_sec
        self.running = True

    def run(self):
        while self.running and RUNNING:
            time.sleep(0.1)
            with self.reader.lock:
                if not self.reader.stream_ready:
                    continue
                elapsed = time.monotonic() - self.reader.last_frame_mono

            if elapsed > self.timeout_sec:
                print(f"\n[Fatal Watchdog] Camera feed lost for {elapsed:.1f}s. Exiting process.")
                os.kill(os.getpid(), signal.SIGTERM)
                break

    def stop(self):
        self.running = False

# ==============================================================================
# 3. MAVLINK TELEMETRY THREAD (ARDUPLANE - FAULT-TOLERANT & DEADLOCK-SAFE)
# ==============================================================================
class MavlinkTelemetry(threading.Thread):
    def __init__(self, port, baud):
        super().__init__(daemon=True)
        self.port = port
        self.baud = baud
        self.running = True
        self.lock = threading.Lock()
        self.last_pos_mono = 0.0
        self.link_state = "STARTING"   # for log messages only
        # Diagnostics for the [Flight Status] log line only (never written to N.txt)
        self.satellites = -1
        self.hdop = -1.0
        self.fc_info = ""

        self.telemetry = {
            "latitude": 0.0,
            "longitude": 0.0,
            "altitude_msl_m": 0.0,
            "altitude_rel_m": 0.0,
            "heading_deg": -1.0,
            "gps_status": "NO_FIX"
        }

        self.fix_type_map = {
            0: "NO_GPS",
            1: "NO_FIX",
            2: "2D_LOCK",
            3: "3D_LOCK",
            4: "DGPS",
            5: "RTK_FLOAT",
            6: "RTK_FIXED",
            7: "STATIC",
            8: "PPP"
        }

    def _set_status(self, status_text):
        with self.lock:
            self.telemetry["gps_status"] = status_text

    def _log_state(self, state, detail):
        # Log only when the link state changes, so the journal stays readable.
        if state != self.link_state:
            self.link_state = state
            print(f"[MAVLink] {detail}")

    def _wait_for_autopilot(self, mav, timeout=3.0):
        deadline = time.monotonic() + timeout
        while self.running and RUNNING and time.monotonic() < deadline:
            msg = mav.recv_match(type='HEARTBEAT', blocking=True, timeout=0.25)
            if not msg:
                continue
            if (
                msg.get_srcComponent() == mavutil.mavlink.MAV_COMP_ID_AUTOPILOT1
                and msg.autopilot != mavutil.mavlink.MAV_AUTOPILOT_INVALID
            ):
                mav.target_system = msg.get_srcSystem()
                mav.target_component = msg.get_srcComponent()
                self.fc_info = f"sys={msg.get_srcSystem()} type={msg.type} autopilot={msg.autopilot}"
                return True
        return False

    def _request_message_interval(self, mav, msg_id, hz):
        mav.mav.command_long_send(
            mav.target_system,
            mav.target_component,
            mavutil.mavlink.MAV_CMD_SET_MESSAGE_INTERVAL,
            0,
            msg_id,
            int(1e6 / hz),  # Microseconds between messages
            0, 0, 0, 0, 0
        )

    def _sleep_interruptible(self, seconds):
        deadline = time.monotonic() + seconds
        while self.running and RUNNING and time.monotonic() < deadline:
            time.sleep(0.05)

    def run(self):
        while self.running and RUNNING:
            mav = None
            try:
                mav = mavutil.mavlink_connection(
                    self.port,
                    baud=self.baud,
                    autoreconnect=False
                )

                if not self._wait_for_autopilot(mav, timeout=3.0):
                    self._set_status("NO_HEARTBEAT")
                    self._log_state(
                        "NO_HEARTBEAT",
                        f"No flight-controller heartbeat on {self.port} "
                        f"(is mav_splitter running and the FC UART wired/powered?)"
                    )
                    self._sleep_interruptible(1.0)
                    continue

                self._log_state("CONNECTED", f"Flight controller found on {self.port} ({self.fc_info})")

                # Request only required telemetry at exact rates (prevents 115200 baud congestion)
                self._request_message_interval(
                    mav, mavutil.mavlink.MAVLINK_MSG_ID_GLOBAL_POSITION_INT, 10
                )
                self._request_message_interval(
                    mav, mavutil.mavlink.MAVLINK_MSG_ID_GPS_RAW_INT, 2
                )

                last_rx_mono = time.monotonic()

                while self.running and RUNNING:
                    msg = mav.recv_match(
                        type=['HEARTBEAT', 'GLOBAL_POSITION_INT', 'GPS_RAW_INT'],
                        blocking=True,
                        timeout=0.25
                    )

                    now_mono = time.monotonic()

                    if not msg:
                        # Detect silent UART disconnect or Pixhawk reboot (no packets for > 3.0s)
                        if (now_mono - last_rx_mono) > 3.0:
                            print(f"[MAVLink Warning] Telemetry silence on {self.port}. Reconnecting...")
                            self.link_state = "LINK_LOST"
                            self._set_status("LINK_LOST")
                            break
                        continue

                    # Ignore non-autopilot peripherals sharing the MAVLink bus
                    if msg.get_srcComponent() != mavutil.mavlink.MAV_COMP_ID_AUTOPILOT1:
                        continue

                    last_rx_mono = now_mono
                    msg_type = msg.get_type()

                    if msg_type == 'GLOBAL_POSITION_INT':
                        lat = msg.lat / 1e7
                        lon = msg.lon / 1e7
                        alt_msl = msg.alt / 1000.0
                        alt_rel = msg.relative_alt / 1000.0
                        hdg = (msg.hdg / 100.0) if msg.hdg != 65535 else -1.0

                        with self.lock:
                            self.telemetry["latitude"] = lat
                            self.telemetry["longitude"] = lon
                            self.telemetry["altitude_msl_m"] = alt_msl
                            self.telemetry["altitude_rel_m"] = alt_rel
                            self.telemetry["heading_deg"] = hdg
                            self.last_pos_mono = now_mono

                    elif msg_type == 'GPS_RAW_INT':
                        fix_str = self.fix_type_map.get(msg.fix_type, f"FIX_{msg.fix_type}")
                        with self.lock:
                            self.telemetry["gps_status"] = fix_str
                            self.satellites = msg.satellites_visible if msg.satellites_visible != 255 else -1
                            self.hdop = (msg.eph / 100.0) if msg.eph != 65535 else -1.0

            except Exception as e:
                if self.running and RUNNING:
                    print(f"[MAVLink Warning] Serial error on {self.port}: {e}. Reconnecting...")
                    self.link_state = "LINK_LOST"
                    self._set_status("LINK_LOST")
                    self._sleep_interruptible(1.0)
            finally:
                if mav is not None:
                    try:
                        mav.close()
                    except Exception:
                        pass

    def get_snapshot(self):
        with self.lock:
            snap = dict(self.telemetry)
            # STALE = the lat/lon in this snapshot is not current. Before the fix, a GPS fix
            # with NO position message ever received (last_pos_mono == 0) was reported as
            # e.g. "3D_LOCK" together with latitude/longitude 0.0 - now it is "STALE" too.
            if snap["gps_status"] not in ("LINK_LOST", "NO_HEARTBEAT"):
                if self.last_pos_mono > 0.0:
                    if (time.monotonic() - self.last_pos_mono) > 1.5:
                        snap["gps_status"] = "STALE"          # original behaviour
                elif snap["gps_status"] not in ("NO_GPS", "NO_FIX"):
                    snap["gps_status"] = "STALE"              # fix reported but no position yet
            return snap

    def get_diagnostics(self):
        with self.lock:
            return self.satellites, self.hdop

    def stop(self):
        self.running = False

# ==============================================================================
# 4. TENSORRT 10.x RUNTIME (TRUE ZERO-ALLOCATION INGESTION)
# ==============================================================================
class TensorRTYOLO:
    def __init__(self, engine_path):
        self.logger = trt.Logger(trt.Logger.WARNING)

        with open(engine_path, "rb") as f:
            self.runtime = trt.Runtime(self.logger)
            self.engine = self.runtime.deserialize_cuda_engine(f.read())

        if self.engine is None:
            raise RuntimeError(f"Engine deserialization failed: {engine_path}")

        self.context = self.engine.create_execution_context()
        self.stream = ctypes.c_void_p()
        cudart.cudaStreamCreate(ctypes.byref(self.stream))

        self.input_name = self.engine.get_tensor_name(0)
        self.output_name = self.engine.get_tensor_name(1)

        self.input_shape = self.engine.get_tensor_shape(self.input_name)    # (1, 3, 1088, 1920)
        self.output_shape = self.engine.get_tensor_shape(self.output_name)  # (1, C, 173400)

        self.input_size = int(trt.volume(self.input_shape) * 4)
        self.output_size = int(trt.volume(self.output_shape) * 4)

        self.d_input = ctypes.c_void_p()
        self.d_output = ctypes.c_void_p()
        cudart.cudaMalloc(ctypes.byref(self.d_input), self.input_size)
        cudart.cudaMalloc(ctypes.byref(self.d_output), self.output_size)

        # Rule 1: True Zero-Copy. Pre-allocate all buffers once. 
        self.input_host = np.full(self.input_shape, 114.0 / 255.0, dtype=np.float32)
        self.rgb_host = np.empty((FRAME_HEIGHT, FRAME_WIDTH, 3), dtype=np.uint8)
        self.h_output = np.empty(self.output_shape, dtype=np.float32)

        self.context.set_tensor_address(self.input_name, self.d_input.value)
        self.context.set_tensor_address(self.output_name, self.d_output.value)

    def infer(self, img_bgrx):
        # Convert directly into pre-allocated RGB array (0 bytes allocated)
        cv2.cvtColor(img_bgrx, cv2.COLOR_BGRA2RGB, dst=self.rgb_host)
        
        # Scale and transpose directly into the active 1920x1080 slice (0 bytes allocated)
        np.multiply(
            self.rgb_host.transpose((2, 0, 1)),
            1.0 / 255.0,
            out=self.input_host[0, :, :FRAME_HEIGHT, :],
            casting='unsafe'
        )

        cudart.cudaMemcpyAsync(
            self.d_input, self.input_host.ctypes.data_as(ctypes.c_void_p),
            self.input_size, CUDA_MEMCPY_HOST_TO_DEVICE, self.stream
        )
        self.context.execute_async_v3(self.stream.value)
        cudart.cudaMemcpyAsync(
            self.h_output.ctypes.data_as(ctypes.c_void_p),
            self.d_output, self.output_size, CUDA_MEMCPY_DEVICE_TO_HOST, self.stream
        )
        cudart.cudaStreamSynchronize(self.stream)
        return self.h_output

    def cleanup(self):
        if getattr(self, "d_input", None) and self.d_input.value: cudart.cudaFree(self.d_input)
        if getattr(self, "d_output", None) and self.d_output.value: cudart.cudaFree(self.d_output)
        if getattr(self, "stream", None) and self.stream.value: cudart.cudaStreamDestroy(self.stream)

# ==============================================================================
# 5. MULTI-PERSON TRACKER (one ID per person, kept while hidden up to 5 s)
# ==============================================================================
def box_iou(a, b):
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0.0:
        return 0.0
    area_a = (a[2] - a[0]) * (a[3] - a[1])
    area_b = (b[2] - b[0]) * (b[3] - b[1])
    return inter / (area_a + area_b - inter + 1e-9)


class Track:
    def __init__(self, track_id, box, conf, now):
        self.id = track_id
        self.box = list(box)
        self.conf = conf
        self.vx = 0.0           # centre speed, pixels per second
        self.vy = 0.0
        self.last_seen = now
        self.captured = False   # True once this person's image has been queued

    def center(self):
        return (self.box[0] + self.box[2]) * 0.5, (self.box[1] + self.box[3]) * 0.5

    def predicted_box(self, now):
        """Where the person should be now if they kept moving the same way (max 1 s ahead)."""
        dt = min(now - self.last_seen, 1.0)
        dx, dy = self.vx * dt, self.vy * dt
        x1, y1, x2, y2 = self.box
        return [x1 + dx, y1 + dy, x2 + dx, y2 + dy]


class MultiPersonTracker:
    """
    Each frame:
      1. every known person is moved to where it is expected to be,
      2. every detection is paired with the best known person
         (box overlap first, otherwise the closest one inside a search radius),
      3. unpaired detections become NEW persons with a new ID,
      4. a person not seen for more than TRACK_LOST_TIMEOUT_S is forgotten.
    """

    def __init__(self, lost_timeout_s=TRACK_LOST_TIMEOUT_S):
        self.lost_timeout_s = lost_timeout_s
        self.next_id = 1
        self.tracks = {}  # id -> Track

    def _match_score(self, track, det_box, now):
        pred = track.predicted_box(now)
        iou = box_iou(pred, det_box)
        if iou > 0.0:
            return 1.0 + iou                        # overlapping boxes: strongest match
        tcx, tcy = (pred[0] + pred[2]) * 0.5, (pred[1] + pred[3]) * 0.5
        dcx, dcy = (det_box[0] + det_box[2]) * 0.5, (det_box[1] + det_box[3]) * 0.5
        dist = math.hypot(dcx - tcx, dcy - tcy)
        diag = math.hypot(det_box[2] - det_box[0], det_box[3] - det_box[1])
        hidden_s = now - track.last_seen
        radius = max(MATCH_MIN_RADIUS_PX, MATCH_SIZE_FACTOR * diag) + MATCH_GROW_PX_PER_S * hidden_s
        if dist < radius:
            return 1.0 - dist / radius              # 0..1, closer = better
        return None

    def update(self, detections, now):
        """detections: [{'box': [x1,y1,x2,y2], 'conf': c}, ...]
        Returns the persons visible in this frame (list of Track), new ones included."""
        # All possible (person, detection) pairs, best first. Persons seen in the
        # previous frames get a small bonus so a long-hidden ID never steals a live one.
        pairs = []
        for tid, trk in self.tracks.items():
            recent_bonus = 0.25 if (now - trk.last_seen) < 0.5 else 0.0
            for di, det in enumerate(detections):
                s = self._match_score(trk, det['box'], now)
                if s is not None:
                    pairs.append((s + recent_bonus, tid, di))
        pairs.sort(reverse=True)

        used_tracks, used_dets, visible = set(), set(), []
        for _, tid, di in pairs:
            if tid in used_tracks or di in used_dets:
                continue
            used_tracks.add(tid)
            used_dets.add(di)
            trk, det = self.tracks[tid], detections[di]
            old_cx, old_cy = trk.center()
            dt = now - trk.last_seen
            trk.box, trk.conf = list(det['box']), det['conf']
            new_cx, new_cy = trk.center()
            if dt > 1e-3:
                trk.vx = 0.5 * trk.vx + 0.5 * (new_cx - old_cx) / dt
                trk.vy = 0.5 * trk.vy + 0.5 * (new_cy - old_cy) / dt
            trk.last_seen = now
            visible.append(trk)

        for di, det in enumerate(detections):
            if di in used_dets:
                continue
            trk = Track(self.next_id, det['box'], det['conf'], now)
            self.next_id += 1
            self.tracks[trk.id] = trk
            visible.append(trk)
            print(f"[Track] New person ID {trk.id} (conf {trk.conf:.2f})")

        for tid in [t for t, trk in self.tracks.items() if now - trk.last_seen > self.lost_timeout_s]:
            print(f"[Track] Person ID {tid} lost for more than {self.lost_timeout_s:.0f}s - ID closed")
            del self.tracks[tid]
        return visible


# ==============================================================================
# 6. CAPTURE PLANNING + ASYNC DISK SAVING WORKER (CROP_SIZE x CROP_SIZE images)
# ==============================================================================
def _crop_origin(cx, cy):
    """Top-left of a CROP_SIZE square centred on (cx, cy), kept inside the frame."""
    x = int(round(cx - CROP_SIZE / 2))
    y = int(round(cy - CROP_SIZE / 2))
    x = max(0, min(x, FRAME_WIDTH - CROP_SIZE))
    y = max(0, min(y, FRAME_HEIGHT - CROP_SIZE))
    return x, y


def plan_crops(new_tracks):
    """
    Group the NEW persons of this frame into as few CROP_SIZE squares as possible.
    Persons that fit together in one square share one image; a person somewhere
    else in the 1920x1080 frame gets its own image.
    Returns [(crop_x, crop_y, [tracks in this group]), ...]
    """
    remaining = sorted(new_tracks, key=lambda t: -t.conf)
    groups = []
    while remaining:
        group = [remaining.pop(0)]
        ux1, uy1, ux2, uy2 = group[0].box
        for trk in list(remaining):
            nx1, ny1 = min(ux1, trk.box[0]), min(uy1, trk.box[1])
            nx2, ny2 = max(ux2, trk.box[2]), max(uy2, trk.box[3])
            if nx2 - nx1 <= CROP_SIZE and ny2 - ny1 <= CROP_SIZE:   # still fits in one image
                ux1, uy1, ux2, uy2 = nx1, ny1, nx2, ny2
                group.append(trk)
                remaining.remove(trk)
        cx, cy = _crop_origin((ux1 + ux2) * 0.5, (uy1 + uy2) * 0.5)
        groups.append((cx, cy, group))
    return groups


def disk_writer_worker(save_queue, output_dir):
    os.makedirs(output_dir, exist_ok=True)
    sequence_counter = 1
    for fname in os.listdir(output_dir):
        stem, ext = os.path.splitext(fname)
        if ext in (".jpg", ".txt") and stem.isdigit():
            sequence_counter = max(sequence_counter, int(stem) + 1)
        elif fname.startswith(".") and (fname.endswith(".tmp") or fname.endswith(".tmp.jpg")):
            # Half-written temp file from a previous power loss / kill: never valid, remove it.
            try:
                os.remove(os.path.join(output_dir, fname))
                print(f"[Disk Writer] Removed stale temp file {fname}")
            except OSError:
                pass
    print(f"[Disk Writer] Next capture id: {sequence_counter}")

    while True:
        item = save_queue.get()
        if item is None:
            save_queue.task_done()
            break
        try:
            _save_capture(item, output_dir, sequence_counter)
            sequence_counter += 1
        except Exception:
            # One exception (disk full, bad crop...) must not kill this thread:
            # it is logged and the worker continues with the next capture.
            print("[Disk Writer] ERROR while saving capture:")
            traceback.print_exc()
        finally:
            save_queue.task_done()


def _draw_box(img, box, track_id, off_x, off_y):
    x1, y1 = int(box[0]) - off_x, int(box[1]) - off_y
    x2, y2 = int(box[2]) - off_x, int(box[3]) - off_y
    cv2.rectangle(img, (x1, y1), (x2, y2), BOX_COLOR, BOX_THICKNESS)
    if DRAW_ID_LABELS:
        label = f"ID {track_id}"
        (tw, th), base = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
        ty = y1 - 4 if y1 - th - 6 >= 0 else y2 + th + 4    # above the box, or below at the top edge
        cv2.rectangle(img, (x1, ty - th - 2), (x1 + tw + 4, ty + base - 1), BOX_COLOR, -1)
        cv2.putText(img, label, (x1 + 2, ty - 1), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1, cv2.LINE_AA)


def _save_capture(item, output_dir, sequence_counter):
    frame_bgrx, (crop_x, crop_y), boxes, conf, telem, ts_str = item

    # Crop first (cheap), then draw EVERY person visible in this frame onto the crop.
    cropped_img = np.ascontiguousarray(frame_bgrx[crop_y:crop_y + CROP_SIZE, crop_x:crop_x + CROP_SIZE, :3])
    in_crop = [(tid, b) for tid, b in boxes          # only persons that are (partly) inside this crop
               if b[2] > crop_x and b[0] < crop_x + CROP_SIZE and b[3] > crop_y and b[1] < crop_y + CROP_SIZE]
    for track_id, box in in_crop:
        _draw_box(cropped_img, box, track_id, crop_x, crop_y)

    img_path = os.path.join(output_dir, f"{sequence_counter}.jpg")
    txt_path = os.path.join(output_dir, f"{sequence_counter}.txt")
    tmp_txt_path = os.path.join(output_dir, f".{sequence_counter}.txt.tmp")
    tmp_img_path = os.path.join(output_dir, f".{sequence_counter}.tmp.jpg")

    # Atomic JPG write: a crash can never leave a half-written N.jpg.
    if not cv2.imwrite(tmp_img_path, cropped_img):
        raise IOError(f"cv2.imwrite failed for {tmp_img_path} (disk full / permissions?)")
    os.replace(tmp_img_path, img_path)

    # Rule 5: Strict Telemetry Format (unchanged; atomic + fsync-backed write)
    with open(tmp_txt_path, "w") as f:
        f.write(f"timestamp: {ts_str}\n")
        f.write(f"latitude: {telem['latitude']:.7f}\n")
        f.write(f"longitude: {telem['longitude']:.7f}\n")
        f.write(f"altitude_msl_m: {telem['altitude_msl_m']:.2f}\n")
        f.write(f"altitude_rel_m: {telem['altitude_rel_m']:.2f}\n")
        f.write(f"heading_deg: {telem['heading_deg']:.1f}\n")
        f.write(f"confidence: {conf:.4f}\n")
        f.write(f"gps_status: {telem['gps_status']}\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_txt_path, txt_path)
    ids = ", ".join(str(t) for t, _ in sorted(in_crop))
    print(f"[Capture] #{sequence_counter} saved (conf {conf:.2f}, GPS {telem['gps_status']}, person IDs in image: {ids})")
# ==============================================================================
# 7. VECTORIZED POST-PROCESSING (CORRECTED BOUNDARY MATH)
# ==============================================================================
def postprocess(trt_output, conf_thresh, iou_thresh):
    out = trt_output
    if len(out.shape) == 3 and out.shape[1] >= 5:
        preds = out[0].T

        # Index 4 strictly isolates Class 0 (Human) exclusively
        scores = preds[:, 4]
        mask = scores >= conf_thresh
        valid_preds = preds[mask]
        if valid_preds.shape[0] == 0:
            return []

        cx = valid_preds[:, 0]
        cy = valid_preds[:, 1]
        w = valid_preds[:, 2]
        h = valid_preds[:, 3]
        valid_scores = valid_preds[:, 4]

        # Rule 4: Boundary Box Precision
        x1 = cx - (w * 0.5)
        y1 = cy - (h * 0.5)
        x2 = cx + (w * 0.5)
        y2 = cy + (h * 0.5)

        np.clip(x1, 0, FRAME_WIDTH, out=x1)
        np.clip(y1, 0, FRAME_HEIGHT, out=y1)
        np.clip(x2, 0, FRAME_WIDTH, out=x2)
        np.clip(y2, 0, FRAME_HEIGHT, out=y2)

        box_w = x2 - x1
        box_h = y2 - y1

        boxes = np.column_stack((x1, y1, box_w, box_h)).tolist()
        scores_list = valid_scores.tolist()

        indices = cv2.dnn.NMSBoxes(boxes, scores_list, conf_thresh, iou_thresh)
        results = []
        if len(indices) > 0:
            for idx in indices.flatten():
                bx, by, bw, bh = boxes[idx]
                results.append({
                    'box': [bx, by, bx + bw, by + bh],
                    'conf': scores_list[idx]
                })
        return results
    return []

# ==============================================================================
# 8. MAIN ENGINE LOOP
# ==============================================================================
def main():
    print("[1/4] Starting MAVLink telemetry listener...")
    mav_listener = MavlinkTelemetry(SERIAL_PORT, BAUD_RATE)
    mav_listener.start()

    print("[2/4] Starting Async Disk Writer...")
    save_queue = queue.Queue(maxsize=256)
    writer_thread = threading.Thread(target=disk_writer_worker, args=(save_queue, OUTPUT_DIR), daemon=True)
    writer_thread.start()

    print("[3/4] Initializing TensorRT Engine...")
    model = TensorRTYOLO(ENGINE_PATH)
    out_shape = tuple(model.output_shape)
    if len(out_shape) != 3 or out_shape[1] != 5:
        print(f"[Warning] Engine output is {out_shape}; this code expects (1, 5, N) = "
              f"[cx, cy, w, h, person_score] for a 1-class (person) model.")
    print(f"[Model] {ENGINE_PATH} | input {tuple(model.input_shape)} | output {out_shape} | "
          f"conf >= {CONF_THRESHOLD} | ID kept {TRACK_LOST_TIMEOUT_S:.0f}s while hidden")
    tracker = MultiPersonTracker(TRACK_LOST_TIMEOUT_S)

    print("[4/4] Starting RTSP Hardware Pipeline & Watchdog...")
    gst_pipeline = get_gstreamer_rtsp_pipeline(RTSP_URL)
    stream_reader = RTSPStreamReader(gst_pipeline)
    stream_reader.start()

    watchdog = StreamWatchdog(stream_reader, timeout_sec=2.0)
    watchdog.start()

    print("[Waiting] Acquiring RTSP video stream...")
    if stream_reader.get_latest_frame(timeout=10.0) is None:
        print("[Fatal] Could not acquire video stream within 10 seconds.")
        os.kill(os.getpid(), signal.SIGTERM)
        return

    print("[Ready] In-flight pipeline active. Awaiting targets...")
    prev_time = time.monotonic()
    last_log_time = time.monotonic()
    fps_history = []

    size_warned = False
    try:
        while RUNNING:
            frame_bgrx = stream_reader.get_latest_frame(timeout=0.05)
            if frame_bgrx is None:
                continue

            # The engine and crop math are fixed to 1920x1080. A different camera stream size
            # used to crash the pipeline in cvtColor; now it is reported and the frame skipped.
            if frame_bgrx.shape[0] != FRAME_HEIGHT or frame_bgrx.shape[1] != FRAME_WIDTH:
                if not size_warned:
                    size_warned = True
                    print(f"[Error] Camera frame is {frame_bgrx.shape[1]}x{frame_bgrx.shape[0]}, "
                          f"expected {FRAME_WIDTH}x{FRAME_HEIGHT}. Run zr10_setup.py. Frames skipped.")
                continue

            raw_output = model.infer(frame_bgrx)
            detections = postprocess(raw_output, CONF_THRESHOLD, IOU_THRESHOLD)
            visible = tracker.update(detections, time.monotonic())

            # One image per person ID: capture every person that has not been captured yet.
            # All persons visible in this frame are drawn in the image (with their IDs).
            new_people = [t for t in visible if not t.captured]
            if new_people:
                current_telem = mav_listener.get_snapshot()
                capture_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + " UTC"
                frame_copy = frame_bgrx.copy()          # one copy shared by all crops of this frame
                all_boxes = [(t.id, list(t.box)) for t in visible]
                for crop_x, crop_y, group in plan_crops(new_people):
                    best_conf = max(t.conf for t in group)
                    try:
                        save_queue.put_nowait((frame_copy, (crop_x, crop_y), all_boxes,
                                               best_conf, current_telem, capture_utc))
                    except queue.Full:
                        print("[Capture] Save queue full - will retry on the next frame")
                        break
                    for t in group:
                        t.captured = True

            curr_time = time.monotonic()
            fps = 1.0 / (curr_time - prev_time + 1e-6)
            prev_time = curr_time
            fps_history.append(fps)
            if len(fps_history) > 30:
                fps_history.pop(0)

            if curr_time - last_log_time >= 2.0:
                avg_fps = sum(fps_history) / len(fps_history)
                telem = mav_listener.get_snapshot()
                active_count = len(visible)
                sats, hdop = mav_listener.get_diagnostics()
                # Same line as before; Sats/HDOP/Pos appended at the END for the GCS pre-flight
                # check (log only - nothing here is written to N.txt or sent to the GCS).
                print(
                    f"[Flight Status] FPS: {avg_fps:4.1f} | Active Targets: {active_count} | "
                    f"Alt MSL: {telem['altitude_msl_m']:6.1f}m | GPS: {telem['gps_status']} | "
                    f"Sats: {sats} | HDOP: {hdop:.2f} | "
                    f"Pos: {telem['latitude']:.7f},{telem['longitude']:.7f}"
                )
                last_log_time = curr_time

    except Exception as e:
        print(f"[Error] Pipeline failure: {e}")
        traceback.print_exc()
    finally:
        print("\n[Exiting] Releasing all hardware resources...")
        watchdog.stop()
        stream_reader.stop()
        model.cleanup()
        mav_listener.stop()
        # put() used to block forever if the queue was full -> shutdown hang.
        try:
            save_queue.put(None, timeout=2.0)
        except queue.Full:
            print("[Exiting] Save queue full, pending captures dropped.")
        writer_thread.join(timeout=5.0)
        print("[Finished] Process terminated cleanly.")

if __name__ == "__main__":
    main()
