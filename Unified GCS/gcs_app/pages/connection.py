"""Connection page: Jetson SSH login (tested before saving) + camera IP + network check."""
import ipaddress

from PyQt5.QtCore import Qt
from PyQt5.QtNetwork import QAbstractSocket, QNetworkInterface
from PyQt5.QtWidgets import (
    QAction, QFormLayout, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QSpinBox, QWidget
)

from .. import jetson_images, ssh, theme
from ..tasks import run_task
from ..widgets import Card, Dot, confirm, hint, page_header, section_label
from .base import Page

GCS_IP = "192.168.144.20"


def _valid_ip(text):
    try:
        ipaddress.ip_address(text.strip())
        return True
    except ValueError:
        return False


class ConnectionPage(Page):
    def __init__(self, ctx):
        super().__init__(ctx)
        self.root.addWidget(page_header(
            "Connection",
            "Enter the Jetson login once. It is tested over SSH and only saved if it really works. "
            "Saved details stay after you close the app until you press Clear."))

        grid = QGridLayout()
        grid.setSpacing(16)
        grid.addWidget(self._build_login_card(), 0, 0, 2, 1)
        grid.addWidget(self._build_camera_card(), 0, 1)
        grid.addWidget(self._build_network_card(), 1, 1)
        grid.addWidget(self._build_images_card(), 2, 0, 1, 2)
        grid.setColumnStretch(0, 3)
        grid.setColumnStretch(1, 2)
        self.root.addLayout(grid)
        self.root.addStretch(1)
        self._load_saved()

    # ------------------------------------------------------------------ UI
    def _build_login_card(self):
        card = Card("Jetson login (SSH)", "Used by Services, Pre-flight Check and Terminal.")
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        form.setHorizontalSpacing(14)
        form.setVerticalSpacing(10)

        self.f_name = QLineEdit()
        self.f_name.setPlaceholderText("e.g. AirUnit-1")
        self.f_host = QLineEdit()
        self.f_host.setPlaceholderText("192.168.144.50")
        self.f_port = QSpinBox()
        self.f_port.setRange(1, 65535)
        self.f_port.setValue(22)
        self.f_port.setFixedWidth(110)
        self.f_user = QLineEdit()
        self.f_user.setPlaceholderText("Jetson username")
        self.f_pass = QLineEdit()
        self.f_pass.setEchoMode(QLineEdit.Password)
        self.f_pass.setPlaceholderText("Jetson password")
        eye = QAction("Show", self.f_pass)
        eye.setToolTip("Show / hide password")
        eye.triggered.connect(self._toggle_password)
        self.f_pass.addAction(eye, QLineEdit.TrailingPosition)
        self._eye = eye

        form.addRow("Name", self.f_name)
        form.addRow("Jetson IP", self.f_host)
        form.addRow("SSH port", self.f_port)
        form.addRow("Username", self.f_user)
        form.addRow("Password", self.f_pass)
        card.body.addLayout(form)
        for w in (self.f_name, self.f_host, self.f_user, self.f_pass):
            w.returnPressed.connect(self._test_and_save)

        btns = QHBoxLayout()
        self.btn_save = QPushButton("Test && Save")
        self.btn_save.setObjectName("Primary")
        self.btn_save.setCursor(Qt.PointingHandCursor)
        self.btn_save.clicked.connect(self._test_and_save)
        self.btn_clear = QPushButton("Clear saved login")
        self.btn_clear.setObjectName("Danger")
        self.btn_clear.setCursor(Qt.PointingHandCursor)
        self.btn_clear.clicked.connect(self._clear)
        btns.addWidget(self.btn_save)
        btns.addStretch(1)
        btns.addWidget(self.btn_clear)
        card.body.addSpacing(6)
        card.body.addLayout(btns)

        status_row = QHBoxLayout()
        self.status_dot = Dot("idle", 12)
        self.status_text = QLabel()
        self.status_text.setWordWrap(True)
        status_row.addWidget(self.status_dot, 0, Qt.AlignTop)
        status_row.addWidget(self.status_text, 1)
        card.body.addSpacing(4)
        card.body.addLayout(status_row)
        return card

    def _build_camera_card(self):
        card = Card("Camera (SIYI ZR10)", "Used by the Gimbal page and the pre-flight snapshot.")
        row = QHBoxLayout()
        self.f_cam = QLineEdit(self.ctx.config.camera_ip())
        self.f_cam.setPlaceholderText("192.168.144.25")
        self.btn_cam = QPushButton("Save")
        self.btn_cam.clicked.connect(self._save_camera)
        self.f_cam.returnPressed.connect(self._save_camera)
        row.addWidget(QLabel("Camera IP"))
        row.addWidget(self.f_cam, 1)
        row.addWidget(self.btn_cam)
        card.body.addLayout(row)
        self.cam_msg = hint("")
        card.body.addWidget(self.cam_msg)
        return card

    def _build_network_card(self):
        card = Card("Network check (this PC)")
        self.net_dot = Dot("idle", 12)
        self.net_text = QLabel()
        self.net_text.setWordWrap(True)
        row = QHBoxLayout()
        row.addWidget(self.net_dot, 0, Qt.AlignTop)
        row.addWidget(self.net_text, 1)
        card.body.addLayout(row)
        card.body.addWidget(section_label("Expected addresses"))
        ref = QLabel(
            f"<table cellspacing=4>"
            f"<tr><td style='color:{theme.MUTED}'>Ground PC (this)</td><td><b>{GCS_IP}</b></td><td style='color:{theme.MUTED}'>receives images on TCP 5055</td></tr>"
            f"<tr><td style='color:{theme.MUTED}'>Jetson</td><td><b>192.168.144.50</b></td><td style='color:{theme.MUTED}'>SSH 22</td></tr>"
            f"<tr><td style='color:{theme.MUTED}'>Camera</td><td><b>192.168.144.25</b></td><td style='color:{theme.MUTED}'>RTSP 8554, gimbal UDP 37260</td></tr>"
            f"</table>")
        card.body.addWidget(ref)
        recheck = QPushButton("Re-check network")
        recheck.setObjectName("Chip")
        recheck.clicked.connect(self._check_network)
        card.body.addWidget(recheck, 0, Qt.AlignLeft)
        return card

    def _build_images_card(self):
        card = Card("Jetson images folder",
                    "The folder where run.py saves N.jpg + N.txt and air_transmitter.py sends from. "
                    "Used by Pre-flight and by Check / Clear on the Detections page.")
        row = QHBoxLayout()
        self.f_images = QLineEdit(self.ctx.config.images_dir())
        self.f_images.setPlaceholderText("/home/jetson/Desktop/mission/images")
        self.f_images.returnPressed.connect(self._check_images_dir)
        self.btn_images = QPushButton("Check && Save")
        self.btn_images.setObjectName("Primary")
        self.btn_images.setCursor(Qt.PointingHandCursor)
        self.btn_images.clicked.connect(self._check_images_dir)
        row.addWidget(QLabel("Folder on the Jetson"))
        row.addWidget(self.f_images, 1)
        row.addWidget(self.btn_images)
        card.body.addLayout(row)
        st = QHBoxLayout()
        self.images_dot = Dot("idle", 12)
        self.images_msg = QLabel()
        self.images_msg.setWordWrap(True)
        st.addWidget(self.images_dot, 0, Qt.AlignTop)
        st.addWidget(self.images_msg, 1)
        card.body.addLayout(st)
        saved = self.ctx.config.images_dir()
        if saved:
            self._images_status("idle", f"Saved: <b>{saved}</b>. It is checked again before every Clear.")
        else:
            self._images_status("idle", "Not set. Enter the full path and press <b>Check &amp; Save</b>.")
        return card

    def _images_status(self, state, text):
        self.images_dot.set_state(state)
        self.images_msg.setText(text)

    def _check_images_dir(self):
        path = self.f_images.text().strip()
        try:
            path = jetson_images.validate_path(path)
        except jetson_images.FolderError as e:
            self._images_status("error", f"<b>Not saved.</b> {e}")
            return
        profile = self.ctx.config.jetson()
        if not profile:
            self._images_status("error", "<b>Not saved.</b> Save the Jetson login above first, "
                                         "so the folder can be checked over SSH.")
            return
        self.btn_images.setEnabled(False)
        self.btn_images.setText("Checking…")
        self._images_status("busy", f"Checking <b>{path}</b> on the Jetson …")
        run_task(jetson_images.inspect, lambda res, err: self._on_images_checked(path, res, err),
                 profile, path)

    def _on_images_checked(self, path, res, err):
        self.btn_images.setEnabled(True)
        self.btn_images.setText("Check && Save")
        if err is not None:
            msg = str(err) if isinstance(err, (ssh.SSHError, jetson_images.FolderError)) \
                else f"{type(err).__name__}: {err}"
            self._images_status("error", f"<b>Not saved.</b> {msg}")
            return
        self.ctx.config.set_images_dir(path)
        self.f_images.setText(path)
        note = "" if res.get("writable") else \
            f"<br><span style='color:{theme.WARN}'>Warning: this login cannot delete files in it " \
            f"(Clear will not work).</span>"
        self._images_status("ok", f"<b>Folder found and saved.</b> {jetson_images.describe(res)}{note}")
        self.ctx.images_dir_changed.emit()

    # ------------------------------------------------------------------ behaviour
    def on_enter(self):
        self._check_network()

    def _toggle_password(self):
        hidden = self.f_pass.echoMode() == QLineEdit.Password
        self.f_pass.setEchoMode(QLineEdit.Normal if hidden else QLineEdit.Password)
        self._eye.setText("Hide" if hidden else "Show")

    def _set_status(self, state, text):
        self.status_dot.set_state(state)
        self.status_text.setText(text)

    def _load_saved(self):
        p = self.ctx.config.jetson()
        if p:
            self.f_name.setText(p.get("name", ""))
            self.f_host.setText(p.get("host", ""))
            self.f_port.setValue(int(p.get("port", 22)))
            self.f_user.setText(p.get("username", ""))
            self.f_pass.setText(p.get("password", ""))
            self._set_status("ok", f"<b>Saved and verified</b> on {p.get('verified_at', '?')}. "
                                   f"You do not need to enter it again.")
        else:
            self.f_host.setText("192.168.144.50")
            self._set_status("idle", "No login saved yet. Fill the form and press <b>Test &amp; Save</b>.")
        self.btn_clear.setEnabled(bool(p))

    def _profile_from_form(self):
        return {
            "name": self.f_name.text().strip() or "Jetson",
            "host": self.f_host.text().strip(),
            "port": self.f_port.value(),
            "username": self.f_user.text().strip(),
            "password": self.f_pass.text(),
        }

    def _test_and_save(self):
        prof = self._profile_from_form()
        if not _valid_ip(prof["host"]):
            self._set_status("error", "Please enter a valid Jetson IP address (e.g. 192.168.144.50).")
            self.f_host.setFocus()
            return
        if not prof["username"]:
            self._set_status("error", "Please enter the Jetson username.")
            self.f_user.setFocus()
            return
        self.btn_save.setEnabled(False)
        self.btn_save.setText("Testing…")
        self._set_status("busy", f"Connecting to {prof['username']}@{prof['host']}:{prof['port']} …")

        def work():
            client = ssh.connect(prof)
            try:
                _, out, _ = ssh.run(client, "hostname; uptime -p 2>/dev/null || uptime", timeout=8)
                return out.strip().splitlines()
            finally:
                client.close()

        run_task(work, lambda res, err: self._on_tested(prof, res, err))

    def _on_tested(self, prof, result, error):
        self.btn_save.setEnabled(True)
        self.btn_save.setText("Test && Save")
        if error is not None:
            msg = str(error) if isinstance(error, ssh.SSHError) else f"{type(error).__name__}: {error}"
            self._set_status("error", f"<b>Not saved.</b> {msg}")
            return
        self.ctx.config.set_jetson(prof)
        host = result[0] if result else prof["host"]
        up = result[1] if len(result) > 1 else ""
        self._set_status("ok", f"<b>Connected and saved.</b> Jetson hostname: <b>{host}</b> {up}")
        self.btn_clear.setEnabled(True)
        self.ctx.jetson_changed.emit()

    def _clear(self):
        if not self.ctx.config.jetson():
            return
        if not confirm(self, "Clear saved login",
                       "Remove the saved Jetson login (IP, username and password) from this PC?\n\n"
                       "Services, Pre-flight Check and Terminal will not work until you save it again.",
                       ok_text="Clear login"):
            return
        self.ctx.config.clear_jetson()
        for w in (self.f_name, self.f_user, self.f_pass):
            w.clear()
        self.f_host.setText("192.168.144.50")
        self.f_port.setValue(22)
        self._set_status("idle", "Saved login cleared.")
        self.btn_clear.setEnabled(False)
        self.ctx.jetson_changed.emit()

    def _save_camera(self):
        ip = self.f_cam.text().strip()
        if not _valid_ip(ip):
            self.cam_msg.setText(f"<span style='color:{theme.ERR}'>Not a valid IP address.</span>")
            return
        self.ctx.config.set_camera_ip(ip)
        self.cam_msg.setText(f"<span style='color:{theme.OK}'>Saved: {ip}</span>")
        self.ctx.camera_changed.emit()

    def _check_network(self):
        ips = []
        for iface in QNetworkInterface.allInterfaces():
            for entry in iface.addressEntries():
                addr = entry.ip()
                if addr.protocol() == QAbstractSocket.IPv4Protocol and not addr.isLoopback():
                    ips.append(addr.toString())
        if GCS_IP in ips:
            self.net_dot.set_state("ok")
            self.net_text.setText(f"This PC has <b>{GCS_IP}</b> — the Jetson can deliver images here.")
        else:
            shown = ", ".join(ips) if ips else "no network address"
            self.net_dot.set_state("warn")
            self.net_text.setText(
                f"This PC is <b>not</b> {GCS_IP} (it has: {shown}).<br>"
                f"The Jetson sends images only to {GCS_IP}. Set that static IP on the Ethernet "
                f"port connected to the SIYI ground unit (mask 255.255.255.0).")
