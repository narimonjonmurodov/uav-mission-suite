"""
Gimbal page (SIYI ZR10): live RTSP video + SET angle / SET zoom / Auto focus.

* Video runs ONLY while this page is open. Leaving the page stops the stream so the
  datalink is not loaded; coming back reconnects automatically.
* GET angle / GET zoom are intentionally not used (unreliable on gimbal fw v0.4.3).
* Commands go through one UDP worker thread with a queue; repeated angle/zoom requests
  are merged so only the newest value is sent.
"""
import os
import socket
import struct
import threading
import time
from collections import deque

import cv2
from PyQt5.QtCore import QEvent, QObject, QRect, QThread, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QImage, QPainter, QPen, QPixmap
from PyQt5.QtWidgets import (
    QDoubleSpinBox, QFrame, QGridLayout, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
    QScrollArea, QSizePolicy, QSlider, QVBoxLayout, QWidget
)

from .. import theme
from ..widgets import Card, Pill, hint, section_label
from .base import Page

GIMBAL_PORT = 37260
CMD_AUTOFOCUS = 0x04
CMD_SET_ANGLE = 0x0E
CMD_SET_ZOOM = 0x0F
YAW_MIN, YAW_MAX = -135.0, 135.0
PITCH_MIN, PITCH_MAX = -90.0, 25.0
ZOOM_MIN, ZOOM_MAX = 1.0, 10.0


# ============================================================================ video
class VideoWorker(QObject):
    frame = pyqtSignal(QImage)
    state = pyqtSignal(str, str)   # state, text

    def __init__(self, url, previous_thread=None):
        super().__init__()
        self.url = url
        self.running = False
        self.frame_busy = False
        self.frame_w, self.frame_h = 1920, 1080
        self._prev = previous_thread
        self.thread = None

    def start(self):
        self.running = True
        self.thread = threading.Thread(target=self._run, name="ZR10-Video", daemon=True)
        self.thread.start()

    def stop(self):
        """Non-blocking: the thread closes the stream by itself within ~3 s."""
        self.running = False

    def _emit(self, sig, *args):
        if self.running:
            try:
                sig.emit(*args)
            except RuntimeError:
                pass

    def _wait(self, seconds):
        end = time.monotonic() + seconds
        while self.running and time.monotonic() < end:
            time.sleep(0.1)
        return self.running

    def _run(self):
        # Never hold two RTSP sessions at once (ZR10 allows only a few streams).
        if self._prev is not None and self._prev.is_alive():
            self._prev.join(timeout=5.0)
        while self.running:
            self._emit(self.state, "busy", "CONNECTING…")
            cap = cv2.VideoCapture(self.url, cv2.CAP_FFMPEG)
            try:
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            except Exception:
                pass
            if not cap.isOpened():
                cap.release()
                self._emit(self.state, "error", "NO VIDEO — retrying")
                if not self._wait(2.0):
                    return
                continue
            announced = False
            frames, t0 = 0, time.monotonic()
            while self.running:
                ok, img = cap.read()
                if not ok or img is None or img.ndim != 3:
                    self._emit(self.state, "error", "SIGNAL LOST — reconnecting")
                    break
                h, w, _ = img.shape
                self.frame_w, self.frame_h = w, h
                frames += 1
                if not announced:
                    announced = True
                    self._emit(self.state, "ok", f"LIVE  {w}×{h}")
                if not self.frame_busy:
                    self.frame_busy = True
                    rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
                    qimg = QImage(rgb.data, w, h, 3 * w, QImage.Format_RGB888).copy()
                    self._emit(self.frame, qimg)
                if time.monotonic() - t0 >= 2.0:
                    fps = frames / (time.monotonic() - t0)
                    frames, t0 = 0, time.monotonic()
                    self._emit(self.state, "ok", f"LIVE  {w}×{h}  ·  {fps:.0f} fps")
            cap.release()
            if not self._wait(1.5):
                return


class VideoView(QWidget):
    """Draws the latest frame scaled to fit, plus a centre crosshair (to judge aim)."""

    def __init__(self):
        super().__init__()
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMinimumSize(480, 270)
        self._pix = None
        self.message = "Video starts when this page is open"

    def set_image(self, img):
        self._pix = QPixmap.fromImage(img)
        self.update()

    def clear(self, message):
        self._pix = None
        self.message = message
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#000000"))
        if self._pix is None:
            p.setPen(QColor(theme.MUTED))
            p.setFont(QFont(self.font().family(), 12))
            p.drawText(self.rect(), Qt.AlignCenter, self.message)
            return
        scaled = self._pix.size().scaled(self.size(), Qt.KeepAspectRatio)
        x = (self.width() - scaled.width()) // 2
        y = (self.height() - scaled.height()) // 2
        target = QRect(x, y, scaled.width(), scaled.height())
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        p.drawPixmap(target, self._pix)
        cx, cy = target.center().x(), target.center().y()
        pen = QPen(QColor(255, 255, 255, 190), 1)
        p.setPen(pen)
        gap, arm = 6, 22
        p.drawLine(cx - arm, cy, cx - gap, cy)
        p.drawLine(cx + gap, cy, cx + arm, cy)
        p.drawLine(cx, cy - arm, cx, cy - gap)
        p.drawLine(cx, cy + gap, cx, cy + arm)


# ============================================================================ gimbal udp
def crc16(data):
    """CRC16-CCITT (XMODEM) as in the SIYI SDK manual."""
    crc = 0
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


class GimbalWorker(QThread):
    result = pyqtSignal(bool, str)   # success, message

    def __init__(self, ip):
        super().__init__()
        self.ip = ip
        self.seq = 1
        self._cond = threading.Condition()
        self._tasks = deque()
        self.running = True

    def set_ip(self, ip):
        self.ip = ip

    def enqueue(self, task):
        with self._cond:
            # Merge: only the newest angle/zoom request matters; one pending autofocus is enough.
            self._tasks = deque(t for t in self._tasks if t[0] != task[0])
            self._tasks.append(task)
            self._cond.notify()

    def _packet(self, cmd, data, seq):
        pkt = b"\x55\x66\x01" + struct.pack("<HH", len(data), seq) + bytes([cmd]) + data
        return pkt + struct.pack("<H", crc16(pkt))

    def _send(self, s, cmd, data=b"", min_payload=1, wait=1.0, retries=1):
        try:  # drain stale replies
            s.setblocking(False)
            while True:
                s.recvfrom(2048)
        except (BlockingIOError, OSError):
            pass
        finally:
            s.settimeout(0.2)
        for _ in range(retries + 1):
            if not self.running:
                return None
            seq = self.seq
            self.seq = 1 if self.seq >= 0xFFFF else self.seq + 1
            try:
                s.sendto(self._packet(cmd, data, seq), (self.ip, GIMBAL_PORT))
            except OSError:
                continue
            end = time.monotonic() + wait
            while time.monotonic() < end and self.running:
                try:
                    raw, addr = s.recvfrom(2048)
                except (socket.timeout, OSError):
                    continue
                if addr[0] != self.ip or len(raw) < 10 or raw[:2] != b"\x55\x66" or raw[7] != cmd:
                    continue
                n = struct.unpack("<H", raw[3:5])[0]
                if len(raw) != 10 + n or n < min_payload:
                    continue
                if crc16(raw[:-2]) != struct.unpack("<H", raw[-2:])[0]:
                    continue
                return raw[8:8 + n]
        return None

    def run(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        if os.name == "nt":
            try:  # ignore WinError 10054 when the camera is unreachable
                s.ioctl(0x9800000C, struct.pack("I", 0))
            except (AttributeError, OSError):
                pass
        s.settimeout(0.2)
        while self.running:
            with self._cond:
                if not self._tasks:
                    self._cond.wait(0.2)
                if not self._tasks:
                    continue
                task = self._tasks.popleft()
            try:
                kind = task[0]
                if kind == "angle":
                    yaw = max(YAW_MIN, min(YAW_MAX, float(task[1])))
                    pitch = max(PITCH_MIN, min(PITCH_MAX, float(task[2])))
                    data = struct.pack("<hh", int(round(yaw * 10)), int(round(pitch * 10)))
                    ans = self._send(s, CMD_SET_ANGLE, data, min_payload=4)
                    if ans is not None:
                        self.result.emit(True, f"Angle sent: yaw {yaw:+.1f}°, pitch {pitch:+.1f}°")
                    else:
                        self.result.emit(False, "Angle: no answer from gimbal (check camera IP / power)")
                elif kind == "zoom":
                    zoom = max(ZOOM_MIN, min(ZOOM_MAX, round(float(task[1]), 1)))
                    whole, tenth = divmod(int(round(zoom * 10)), 10)
                    ans = self._send(s, CMD_SET_ZOOM, bytes([whole, tenth]), min_payload=1)
                    if ans is None:
                        self.result.emit(False, "Zoom: no answer from camera")
                    elif ans[0] == 1:
                        self.result.emit(True, f"Zoom set to {zoom:.1f}×")
                    else:
                        self.result.emit(False, "Zoom rejected by camera")
                elif kind == "focus":
                    w, h = task[1], task[2]
                    ans = self._send(s, CMD_AUTOFOCUS, bytes([1]), min_payload=1)
                    if ans is not None and ans[0] == 1:
                        self.result.emit(True, "Auto focus triggered (centre)")
                        continue
                    cx, cy = max(1, w // 2), max(1, h // 2)
                    ans2 = self._send(s, CMD_AUTOFOCUS, struct.pack("<BHH", 1, cx, cy), min_payload=1)
                    if ans2 is not None and ans2[0] == 1:
                        self.result.emit(True, f"Auto focus triggered at ({cx}, {cy})")
                    elif ans is None and ans2 is None:
                        self.result.emit(False, "Auto focus: no answer from camera")
                    else:
                        self.result.emit(False, "Auto focus refused by camera")
            except Exception as e:  # noqa: BLE001
                self.result.emit(False, f"Gimbal error: {e}")
        s.close()

    def stop(self):
        self.running = False
        with self._cond:
            self._cond.notify_all()
        self.wait(2000)


# ============================================================================ page
class _AxisControl(QWidget):
    """Slider + spin box kept in sync (0.1° / 0.1× resolution)."""

    def __init__(self, label, lo, hi, step, suffix, value=0.0):
        super().__init__()
        lay = QGridLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setHorizontalSpacing(10)
        name = QLabel(label)
        name.setMinimumWidth(44)
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(int(lo * 10), int(hi * 10))
        self.spin = QDoubleSpinBox()
        self.spin.setRange(lo, hi)
        self.spin.setDecimals(1)
        self.spin.setSingleStep(step)
        self.spin.setSuffix(suffix)
        self.spin.setKeyboardTracking(False)
        self.spin.setFixedWidth(100)
        lay.addWidget(name, 0, 0)
        lay.addWidget(self.slider, 0, 1)
        lay.addWidget(self.spin, 0, 2)
        rng = QLabel(f"{lo:g} … {hi:g}")
        rng.setObjectName("Hint")
        lay.addWidget(rng, 1, 1)
        self.slider.valueChanged.connect(self._from_slider)
        self.spin.valueChanged.connect(self._from_spin)
        self.set_value(value)

    def _from_slider(self, v):
        self.spin.blockSignals(True)
        self.spin.setValue(v / 10.0)
        self.spin.blockSignals(False)

    def _from_spin(self, v):
        self.slider.blockSignals(True)
        self.slider.setValue(int(round(v * 10)))
        self.slider.blockSignals(False)

    def set_value(self, v):
        self.spin.setValue(v)
        self._from_spin(v)

    def value(self):
        self.spin.interpretText()
        return float(self.spin.value())


class _SideScroll(QScrollArea):
    """Right column: scrolls when the window is too low, so the controls are never squeezed."""

    def __init__(self, content, width):
        super().__init__()
        self.setFixedWidth(width)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.viewport().setAutoFillBackground(False)
        content.setObjectName("Transparent")
        content.setStyleSheet("QWidget#Transparent { background: transparent; }")
        self._inputs = content.findChildren(QSlider) + content.findChildren(QDoubleSpinBox)
        self.setWidget(content)
        for w in self._inputs:
            w.installEventFilter(self)

    def eventFilter(self, obj, event):
        # While the column can scroll, the wheel scrolls it and never changes yaw / pitch / zoom.
        # (Qt also sends the scroll area's own events through here: those must pass.)
        if event.type() == QEvent.Wheel and obj in self._inputs and self.verticalScrollBar().maximum() > 0:
            event.ignore()
            return True
        return super().eventFilter(obj, event)


class GimbalPage(Page):
    def __init__(self, ctx):
        super().__init__(ctx)
        self.video = None
        self._last_video_thread = None
        self.gimbal = GimbalWorker(ctx.config.camera_ip())
        self.gimbal.result.connect(self._on_result)
        self.gimbal.start()
        ctx.camera_changed.connect(self._on_camera_changed)
        self._build_ui()

    def _rtsp_url(self):
        return f"rtsp://{self.ctx.config.camera_ip()}:8554/main.264"

    def _build_ui(self):
        row = QHBoxLayout()
        row.setSpacing(16)

        video_card = Card()
        top = QHBoxLayout()
        title = QLabel("Live camera")
        title.setObjectName("CardTitle")
        top.addWidget(title)
        top.addStretch(1)
        self.stream_pill = Pill("OFF", "idle")
        top.addWidget(self.stream_pill)
        video_card.body.addLayout(top)
        self.view = VideoView()
        video_card.body.addWidget(self.view, 1)
        self.url_hint = hint(f"{self._rtsp_url()}  ·  stream stops when you leave this page")
        video_card.body.addWidget(self.url_hint)
        row.addWidget(video_card, 1)

        side = QWidget()
        sl = QVBoxLayout(side)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.setSpacing(14)

        angle = Card("Gimbal angle")
        self.yaw = _AxisControl("Yaw", YAW_MIN, YAW_MAX, 1.0, " °")
        self.pitch = _AxisControl("Pitch", PITCH_MIN, PITCH_MAX, 1.0, " °")
        angle.body.addWidget(self.yaw)
        angle.body.addWidget(self.pitch)
        b = QPushButton("Set angle")
        b.setObjectName("Primary")
        b.setCursor(Qt.PointingHandCursor)
        b.clicked.connect(self._set_angle)
        angle.body.addWidget(b)
        angle.body.addWidget(section_label("Quick (sends immediately)"))
        presets = QHBoxLayout()
        for text, y, p in (("Centre 0°/0°", 0, 0), ("Down −45°", 0, -45), ("Nadir −90°", 0, -90)):
            c = QPushButton(text)
            c.setObjectName("Chip")
            c.clicked.connect(lambda _=False, y=y, p=p: self._preset_angle(y, p))
            presets.addWidget(c)
        angle.body.addLayout(presets)
        sl.addWidget(angle)

        zoom = Card("Optical zoom")
        self.zoom = _AxisControl("Zoom", ZOOM_MIN, ZOOM_MAX, 0.5, " ×", 1.0)
        zoom.body.addWidget(self.zoom)
        bz = QPushButton("Set zoom")
        bz.setObjectName("Primary")
        bz.setCursor(Qt.PointingHandCursor)
        bz.clicked.connect(self._set_zoom)
        zoom.body.addWidget(bz)
        zp = QHBoxLayout()
        for z in (1, 2, 4, 6, 10):
            c = QPushButton(f"{z}×")
            c.setObjectName("Chip")
            c.clicked.connect(lambda _=False, z=z: self._preset_zoom(z))
            zp.addWidget(c)
        zoom.body.addLayout(zp)
        sl.addWidget(zoom)

        focus = Card("Focus")
        bf = QPushButton("Auto focus")
        bf.setObjectName("Primary")
        bf.setCursor(Qt.PointingHandCursor)
        bf.clicked.connect(self._autofocus)
        focus.body.addWidget(bf)
        sl.addWidget(focus)

        log = Card("Command results")
        self.log = QPlainTextEdit()
        self.log.setObjectName("LogView")
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(100)
        log.body.addWidget(self.log, 1)
        sl.addWidget(log, 1)

        row.addWidget(_SideScroll(side, 380))
        self.root.addLayout(row, 1)

    # ------------------------------------------------------------------ video lifecycle
    def on_enter(self):
        self._start_video()

    def on_leave(self):
        self._stop_video("Video paused (page not open) — saves datalink bandwidth")

    def _start_video(self):
        if self.video is not None:
            return
        self.video = VideoWorker(self._rtsp_url(), previous_thread=self._last_video_thread)
        self.video.frame.connect(self._on_frame)
        self.video.state.connect(self._on_video_state)
        self.video.start()
        self._last_video_thread = self.video.thread
        self.view.clear("Connecting to camera…")

    def _stop_video(self, message):
        if self.video is None:
            return
        self.video.stop()
        try:
            self.video.frame.disconnect()
            self.video.state.disconnect()
        except TypeError:
            pass
        self.video = None
        self.view.clear(message)
        self.stream_pill.set("OFF", "idle")
        self.ctx.set_status("video", "idle", "Camera video: off")

    def _on_frame(self, img):
        try:
            if self.video is not None:
                self.view.set_image(img)
        finally:
            if self.video is not None:
                self.video.frame_busy = False

    def _on_video_state(self, state, text):
        self.stream_pill.set(text, state)
        self.ctx.set_status("video", state, f"Camera video: {text.split('·')[0].strip().lower()}")
        if state == "error":
            self.view.clear(f"{text}\n{self._rtsp_url()}")

    def _on_camera_changed(self):
        self.gimbal.set_ip(self.ctx.config.camera_ip())
        self.url_hint.setText(f"{self._rtsp_url()}  ·  stream stops when you leave this page")
        if self.video is not None:
            self._stop_video("Camera IP changed — reconnecting…")
            self._start_video()

    # ------------------------------------------------------------------ commands
    def _log(self, ok, text):
        color = theme.OK if ok else theme.ERR
        stamp = time.strftime("%H:%M:%S")
        self.log.appendHtml(f"<span style='color:{theme.MUTED}'>{stamp}</span> "
                            f"<span style='color:{color}'>{'✔' if ok else '✖'}</span> {text}")

    def _on_result(self, ok, text):
        self._log(ok, text)

    def _set_angle(self):
        y, p = self.yaw.value(), self.pitch.value()
        self._log(True, f"<span style='color:{theme.MUTED}'>sending angle {y:+.1f}° / {p:+.1f}°…</span>")
        self.gimbal.enqueue(("angle", y, p))

    def _preset_angle(self, y, p):
        self.yaw.set_value(y)
        self.pitch.set_value(p)
        self._set_angle()

    def _set_zoom(self):
        z = self.zoom.value()
        self._log(True, f"<span style='color:{theme.MUTED}'>sending zoom {z:.1f}×…</span>")
        self.gimbal.enqueue(("zoom", z))

    def _preset_zoom(self, z):
        self.zoom.set_value(float(z))
        self._set_zoom()

    def _autofocus(self):
        w, h = (self.video.frame_w, self.video.frame_h) if self.video else (1920, 1080)
        self._log(True, f"<span style='color:{theme.MUTED}'>triggering auto focus…</span>")
        self.gimbal.enqueue(("focus", w, h))

    def shutdown(self):
        if self.video is not None:
            self.video.stop()
        self.gimbal.stop()
