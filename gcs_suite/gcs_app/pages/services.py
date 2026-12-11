"""
Services page: type your Jetson service names once, then watch any of them live.

Each watched service has its OWN thread and its OWN SSH connection running
    sudo journalctl -u <service> -f -n 100
so several services can be watched at the same time without blocking each other.
Read-only: nothing is started, stopped or changed on the Jetson.
"""
import re
import threading
import time
from html import escape

from PyQt5.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QGuiApplication, QTextCursor
from PyQt5.QtWidgets import (
    QCheckBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QPlainTextEdit, QPushButton, QStackedWidget, QVBoxLayout, QWidget
)

from .. import ssh, theme
from ..widgets import Card, Dot, Pill, confirm, hint, page_header, section_label
from .base import Page

ERR_RE = re.compile(r"error|fatal|traceback|exception|failed|refused|lost|denied", re.I)
WARN_RE = re.compile(r"warn|retry|timeout|timed out|interrupted|no_heartbeat|stale", re.I)
OK_RE = re.compile(r"verified|connected|ready|found|online|started|saved|3D_LOCK", re.I)
# "2026-12-08T10:00:00+0300 hostname proc[123]: message" -> keep time + proc + message
JOURNAL_RE = re.compile(r"^(\d{4}-\d\d-\d\dT(\d\d:\d\d:\d\d))\S*\s+\S+\s+(.*)$")


def state_kind(active):
    return {"active": "ok", "activating": "info", "reloading": "info", "deactivating": "warn",
            "inactive": "idle", "failed": "error"}.get(active, "warn")


class ServiceWatcher(QObject):
    lines = pyqtSignal(list)          # list of str
    state = pyqtSignal(str, str)      # systemd active state, sub-state/detail
    phase = pyqtSignal(str, str)      # watcher phase: connecting/watching/error/stopped, text

    def __init__(self, profile, service):
        super().__init__()
        self.profile = profile
        self.service = service
        self._stop = threading.Event()
        self._client = None
        self.thread = None

    def start(self):
        self._stop.clear()
        self.thread = threading.Thread(target=self._run, name=f"Watch-{self.service}", daemon=True)
        self.thread.start()

    def stop(self):
        self._stop.set()
        c = self._client
        if c is not None:
            try:
                c.close()
            except Exception:
                pass

    def _emit(self, sig, *args):
        try:
            sig.emit(*args)
        except RuntimeError:
            pass

    def _query_state(self, client):
        code, out, _ = ssh.run(client, f"systemctl show -p ActiveState -p SubState -p LoadState "
                                       f"{ssh.q(self.service)}", timeout=6)
        vals = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        if vals.get("LoadState") == "not-found":
            self._emit(self.state, "not-found", "unit does not exist on the Jetson")
        else:
            self._emit(self.state, vals.get("ActiveState", "unknown"), vals.get("SubState", ""))

    def _run(self):
        while not self._stop.is_set():
            self._emit(self.phase, "connecting", "Connecting…")
            try:
                client = ssh.connect(self.profile)
                self._client = client
                self._query_state(client)
                cmd = (f"sudo -S -p '' journalctl -u {ssh.q(self.service)} -f -n 100 "
                       f"--no-pager -o short-iso")
                chan = client.get_transport().open_session()
                chan.settimeout(0.3)
                chan.exec_command(cmd)
                chan.sendall((self.profile.get("password", "") + "\n").encode())
                chan.shutdown_write()  # EOF: a wrong password fails fast instead of waiting forever
                self._emit(self.phase, "watching", "Live")
                buf, err_buf = b"", b""
                last_state = time.monotonic()
                pending = []
                last_flush = time.monotonic()
                while not self._stop.is_set():
                    got = False
                    if chan.recv_ready():
                        buf += chan.recv(65536)
                        got = True
                    if chan.recv_stderr_ready():
                        err_buf += chan.recv_stderr(65536)
                        got = True
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        pending.append(line.decode("utf-8", errors="replace").rstrip("\r"))
                    while b"\n" in err_buf:
                        line, err_buf = err_buf.split(b"\n", 1)
                        text = line.decode("utf-8", errors="replace").strip()
                        if text:
                            if "incorrect password" in text or "Sorry, try again" in text:
                                text = "sudo refused the saved password (update it on the Connection page)"
                            pending.append(f"[stderr] {text}")
                    now = time.monotonic()
                    if pending and (now - last_flush > 0.15 or len(pending) > 200):
                        self._emit(self.lines, pending)
                        pending, last_flush = [], now
                    if chan.exit_status_ready() and not chan.recv_ready() and not chan.recv_stderr_ready():
                        if pending:
                            self._emit(self.lines, pending)
                            pending = []
                        raise ssh.SSHError(f"journalctl ended (exit code {chan.recv_exit_status()})")
                    if now - last_state > 5.0:
                        last_state = now
                        self._query_state(client)
                    if not got:
                        time.sleep(0.05)
                chan.close()
            except Exception as e:  # noqa: BLE001
                if self._stop.is_set():
                    break
                msg = str(e) if isinstance(e, ssh.SSHError) else f"{type(e).__name__}: {e}"
                self._emit(self.phase, "error", f"{msg} — retrying in 3 s")
                self._stop.wait(3.0)
            finally:
                if self._client is not None:
                    try:
                        self._client.close()
                    except Exception:
                        pass
                    self._client = None
        self._emit(self.phase, "stopped", "Stopped")


class ServicePanel(QWidget):
    """Right-hand panel for one service: controls + live log."""

    def __init__(self, page, service):
        super().__init__()
        self.page = page
        self.service = service
        self.watcher = None
        self.active_state = "unknown"
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        head = QHBoxLayout()
        name = QLabel(service)
        name.setObjectName("PageTitle")
        name.setTextInteractionFlags(Qt.TextSelectableByMouse)
        head.addWidget(name)
        head.addSpacing(10)
        self.state_pill = Pill("NOT CHECKED", "idle")
        head.addWidget(self.state_pill)
        head.addStretch(1)
        self.btn_watch = QPushButton("▶  Start watching")
        self.btn_watch.setObjectName("Success")
        self.btn_watch.setCursor(Qt.PointingHandCursor)
        self.btn_watch.setMinimumWidth(170)
        self.btn_watch.clicked.connect(self.toggle)
        head.addWidget(self.btn_watch)
        lay.addLayout(head)

        sub = QHBoxLayout()
        self.phase_dot = Dot("idle", 9)
        self.phase_text = QLabel("Not watching")
        self.phase_text.setObjectName("Hint")
        sub.addWidget(self.phase_dot)
        sub.addWidget(self.phase_text)
        sub.addStretch(1)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Highlight text…")
        self.filter.setFixedWidth(200)
        self.filter.setClearButtonEnabled(True)
        sub.addWidget(self.filter)
        self.follow = QCheckBox("Auto-scroll")
        self.follow.setChecked(True)
        sub.addWidget(self.follow)
        for text, fn in (("Copy log", self.copy_log), ("Clear view", self.clear_log)):
            b = QPushButton(text)
            b.setObjectName("Chip")
            b.clicked.connect(fn)
            sub.addWidget(b)
        lay.addLayout(sub)

        self.log = QPlainTextEdit()
        self.log.setObjectName("LogView")
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(5000)
        self.log.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.log.setPlaceholderText(
            f"Press “Start watching” to stream:\n  sudo journalctl -u {service} -f\n\n"
            "Several services can be watched at the same time.")
        lay.addWidget(self.log, 1)

    # ---------------------------------------------------------------- watching
    def is_watching(self):
        return self.watcher is not None

    def toggle(self):
        self.stop() if self.watcher else self.start()

    def start(self):
        profile = self.page.ctx.config.jetson()
        if not profile:
            self.phase_dot.set_state("error")
            self.phase_text.setText("No Jetson login saved — open the Connection page first.")
            return
        self.watcher = ServiceWatcher(profile, self.service)
        self.watcher.lines.connect(self._on_lines)
        self.watcher.state.connect(self._on_state)
        self.watcher.phase.connect(self._on_phase)
        self.watcher.start()
        self.btn_watch.setText("■  Stop watching")
        self.btn_watch.setObjectName("Stop")
        self.btn_watch.setStyle(self.btn_watch.style())
        self.page.watch_changed()

    def stop(self):
        if self.watcher is None:
            return
        w, self.watcher = self.watcher, None
        for sig in (w.lines, w.state, w.phase):
            try:
                sig.disconnect()
            except TypeError:
                pass
        w.stop()
        self.btn_watch.setText("▶  Start watching")
        self.btn_watch.setObjectName("Success")
        self.btn_watch.setStyle(self.btn_watch.style())
        self.phase_dot.set_state("idle")
        self.phase_text.setText("Stopped")
        self._append_html(f"<span style='color:{theme.MUTED}'>── stopped watching ──</span>")
        self.page.watch_changed()

    # ---------------------------------------------------------------- signals
    def _on_phase(self, phase, text):
        self.phase_dot.set_state({"connecting": "busy", "watching": "ok", "error": "error"}.get(phase, "idle"))
        self.phase_text.setText(text)
        if phase == "error":
            self._append_html(f"<span style='color:{theme.ERR}'>── {escape(text)} ──</span>")
        self.page.watch_changed()

    def _on_state(self, active, sub):
        self.active_state = active
        if active == "not-found":
            self.state_pill.set("NOT FOUND", "error")
        else:
            self.state_pill.set(f"{active.upper()}{(' · ' + sub) if sub else ''}", state_kind(active))
        self.page.state_changed(self.service, active)

    def _on_lines(self, lines):
        needle = self.filter.text().strip().lower()
        html = []
        for raw in lines:
            m = JOURNAL_RE.match(raw)
            if m:
                stamp, msg = m.group(2), m.group(3)
                line = (f"<span style='color:{theme.MUTED}'>{stamp}</span> ")
            else:
                stamp, msg, line = "", raw, ""
            if raw.startswith("[stderr]") or ERR_RE.search(msg):
                color = "#fca5a5"
            elif WARN_RE.search(msg):
                color = "#fcd34d"
            elif OK_RE.search(msg):
                color = "#86efac"
            else:
                color = theme.TEXT
            body = escape(msg)
            if needle and needle in msg.lower():
                body = f"<span style='background:#854d0e'>{body}</span>"
            html.append(f"{line}<span style='color:{color}'>{body}</span>")
        self._append_html("<br>".join(html))

    def _append_html(self, html):
        bar = self.log.verticalScrollBar()
        at_bottom = bar.value() >= bar.maximum() - 4
        cursor = QTextCursor(self.log.document())
        cursor.movePosition(QTextCursor.End)
        if not self.log.document().isEmpty():
            cursor.insertBlock()
        cursor.insertHtml(html)
        if self.follow.isChecked() and at_bottom or self.follow.isChecked() and bar.maximum() == 0:
            bar.setValue(bar.maximum())

    def copy_log(self):
        QGuiApplication.clipboard().setText(self.log.toPlainText())
        self.phase_text.setText("Log copied to clipboard")

    def clear_log(self):
        self.log.clear()


class ServicesPage(Page):
    def __init__(self, ctx):
        super().__init__(ctx)
        self.panels = {}
        self.root.addWidget(page_header(
            "Services",
            "Add the names of your Jetson services once (they are saved). Select one and press "
            "Start watching to see its live journal. Nothing is changed on the Jetson."))

        body = QHBoxLayout()
        body.setSpacing(16)

        left = Card()
        left.setFixedWidth(330)
        left.body.addWidget(section_label("Add a service"))
        add_row = QHBoxLayout()
        self.f_new = QLineEdit()
        self.f_new.setPlaceholderText("e.g. uav-vision.service")
        self.f_new.returnPressed.connect(self._add)
        btn_add = QPushButton("Add")
        btn_add.setObjectName("Primary")
        btn_add.clicked.connect(self._add)
        add_row.addWidget(self.f_new, 1)
        add_row.addWidget(btn_add)
        left.body.addLayout(add_row)
        self.add_msg = hint("")
        left.body.addWidget(self.add_msg)
        left.body.addWidget(section_label("Your services"))
        self.list = QListWidget()
        self.list.currentRowChanged.connect(self._select)
        left.body.addWidget(self.list, 1)
        row = QHBoxLayout()
        self.btn_remove = QPushButton("Remove selected")
        self.btn_remove.setObjectName("Danger")
        self.btn_remove.clicked.connect(self._remove)
        self.btn_clear = QPushButton("Clear all")
        self.btn_clear.setObjectName("Danger")
        self.btn_clear.clicked.connect(self._clear_all)
        row.addWidget(self.btn_remove)
        row.addWidget(self.btn_clear)
        left.body.addLayout(row)
        self.btn_stop_all = QPushButton("Stop all watching")
        self.btn_stop_all.clicked.connect(self._stop_all)
        left.body.addWidget(self.btn_stop_all)
        body.addWidget(left)

        right = Card()
        self.stack = QStackedWidget()
        self.empty = QLabel("Add a service on the left to begin.\n\n"
                            "Tip: run  systemctl list-units --type=service  in the Terminal page\n"
                            "to see the exact names on the Jetson.")
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setObjectName("Hint")
        self.stack.addWidget(self.empty)
        right.body.addWidget(self.stack, 1)
        body.addWidget(right, 1)
        self.root.addLayout(body, 1)

        for name in ctx.config.services():
            self._create(name)
        if self.list.count():
            self.list.setCurrentRow(0)
        self._update_buttons()
        ctx.jetson_changed.connect(self._on_jetson_changed)

    # ---------------------------------------------------------------- list mgmt
    def _list_item_text(self, name):
        panel = self.panels.get(name)
        watching = panel is not None and panel.is_watching()
        return f"{'● ' if watching else '○ '}{name}"

    def _create(self, name):
        panel = ServicePanel(self, name)
        self.panels[name] = panel
        self.stack.addWidget(panel)
        item = QListWidgetItem(self._list_item_text(name))
        item.setData(Qt.UserRole, name)
        self.list.addItem(item)
        return item

    def _add(self):
        try:
            name = ssh.normalize_service(self.f_new.text())
        except ValueError as e:
            self.add_msg.setText(f"<span style='color:{theme.ERR}'>{escape(str(e))}</span>")
            return
        if not self.ctx.config.add_service(name):
            self.add_msg.setText(f"<span style='color:{theme.WARN}'>“{escape(name)}” is already in the list.</span>")
            return
        item = self._create(name)
        self.list.setCurrentItem(item)
        self.f_new.clear()
        self.add_msg.setText(f"<span style='color:{theme.OK}'>Added and saved.</span>")
        self._update_buttons()
        self.ctx.services_changed.emit()

    def _select(self, row):
        if row < 0:
            self.stack.setCurrentWidget(self.empty)
            return
        name = self.list.item(row).data(Qt.UserRole)
        self.stack.setCurrentWidget(self.panels[name])
        self._update_buttons()

    def _remove(self):
        item = self.list.currentItem()
        if not item:
            return
        name = item.data(Qt.UserRole)
        if not confirm(self, "Remove service", f"Remove “{name}” from the list?\n\n"
                       "This only removes it from this app; the service on the Jetson is not touched.",
                       ok_text="Remove"):
            return
        self._drop(name)
        self.ctx.config.remove_service(name)
        self._update_buttons()
        self.ctx.services_changed.emit()

    def _clear_all(self):
        if not self.panels:
            return
        if not confirm(self, "Clear all services",
                       f"Remove all {len(self.panels)} services from the list?\n\n"
                       "Services on the Jetson are not touched.", ok_text="Clear all"):
            return
        for name in list(self.panels):
            self._drop(name)
        self.ctx.config.clear_services()
        self._update_buttons()
        self.ctx.services_changed.emit()

    def _drop(self, name):
        panel = self.panels.pop(name)
        panel.stop()
        self.stack.removeWidget(panel)
        panel.deleteLater()
        for i in range(self.list.count()):
            if self.list.item(i).data(Qt.UserRole) == name:
                self.list.takeItem(i)
                break
        self.watch_changed()

    def _stop_all(self):
        for panel in self.panels.values():
            panel.stop()

    def _update_buttons(self):
        has = bool(self.panels)
        self.btn_remove.setEnabled(self.list.currentItem() is not None)
        self.btn_clear.setEnabled(has)
        self.btn_stop_all.setEnabled(any(p.is_watching() for p in self.panels.values()))

    def _on_jetson_changed(self):
        # Restart running watchers so they use the new login.
        for panel in self.panels.values():
            if panel.is_watching():
                panel.stop()
                if self.ctx.config.jetson():
                    panel.start()

    # ---------------------------------------------------------------- callbacks from panels
    def watch_changed(self):
        for i in range(self.list.count()):
            item = self.list.item(i)
            item.setText(self._list_item_text(item.data(Qt.UserRole)))
        n = sum(1 for p in self.panels.values() if p.is_watching())
        self.ctx.set_status("services", "ok" if n else "idle", f"Services watched: {n}")
        self._update_buttons()

    def state_changed(self, name, active):
        pass

    def shutdown(self):
        for panel in self.panels.values():
            if panel.watcher:
                panel.watcher.stop()
