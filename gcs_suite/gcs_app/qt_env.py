"""
Must be imported FIRST (before cv2): pins the Qt platform-plugin path to PyQt5's own
plugins. opencv-python wheels ship their own Qt plugins and otherwise the app can fail
with "Could not load the Qt platform plugin xcb" on Linux (same fix as the ZR10 app).
Also sets FFmpeg RTSP options for OpenCV before cv2 is imported.
"""
import os
import sys

os.environ.setdefault(
    "OPENCV_FFMPEG_CAPTURE_OPTIONS",
    "rtsp_transport;tcp|fflags;nobuffer|flags;low_delay|timeout;3000000|rw_timeout;3000000",
)
os.environ.setdefault("OPENCV_LOG_LEVEL", "ERROR")

import PyQt5  # noqa: E402
from PyQt5.QtCore import QLibraryInfo  # noqa: E402

_pyqt_dir = os.path.dirname(PyQt5.__file__)
_exe_dir = os.path.dirname(os.path.abspath(sys.executable))
_meipass = getattr(sys, "_MEIPASS", "")
_candidates = [
    os.path.join(_pyqt_dir, "Qt5", "plugins"),
    os.path.join(_pyqt_dir, "Qt", "plugins"),
    os.path.join(_exe_dir, "PyQt5", "Qt5", "plugins"),
    os.path.join(_meipass, "PyQt5", "Qt5", "plugins") if _meipass else "",
    QLibraryInfo.location(QLibraryInfo.PluginsPath),
]
_found = next((p for p in _candidates if p and os.path.isdir(os.path.join(p, "platforms"))), None)
if _found:
    os.environ["QT_QPA_PLATFORM_PLUGIN_PATH"] = _found

if sys.platform.startswith("linux") and not os.environ.get("QT_QPA_PLATFORM"):
    if not os.environ.get("DISPLAY") and os.environ.get("WAYLAND_DISPLAY"):
        os.environ["QT_QPA_PLATFORM"] = "wayland"
