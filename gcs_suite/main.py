#!/usr/bin/env python3
"""
Unified GCS - entry point.

    Linux  : python3 main.py
    Windows: py main.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from gcs_app import qt_env  # noqa: F401,E402  (must be first: Qt plugin path + FFmpeg options)

from PyQt5.QtCore import Qt  # noqa: E402
from PyQt5.QtWidgets import QApplication  # noqa: E402


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--map-worker":     # started by the app for the offline map
        from gcs_app.map_worker import main as map_worker
        return map_worker(sys.argv[2:])
    if hasattr(Qt, "AA_EnableHighDpiScaling"):
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    if hasattr(Qt, "AA_UseHighDpiPixmaps"):
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    from PyQt5.QtCore import QLocale
    QLocale.setDefault(QLocale(QLocale.English, QLocale.UnitedStates))  # 1.5 not 1,5 in number fields
    app = QApplication(sys.argv)
    app.setApplicationName("Unified GCS")
    app.setOrganizationName("MNM")

    from gcs_app.main_window import MainWindow
    win = MainWindow()
    win.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
