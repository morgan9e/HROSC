from __future__ import annotations

import argparse
import asyncio
import json
import socket
import struct
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from statistics import median

SETTINGS_FILE = Path.home() / ".hrosc" / "settings.json"
DEFAULTS = {
                "oscHost": "127.0.0.1", 
                "oscPort": 9000, 
                "chatbox": False, 
                "chatboxText": "❤ {hr}",
                "closeToTray": True, 
                "minimizeToTray": True
            }
INSTANCE = "HROSC"
HR_PERCENT_MAX = 200
RESEND_SECONDS = 5
WATCH_FRESH = 30
WATCH_INTERVAL = 5
CHATBOX_MIN_GAP = 1.5
CHATBOX_RESEND = 4


def log(msg: str):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def load_settings() -> dict:
    try:
        return {**DEFAULTS, **json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))}
    except (OSError, ValueError):
        return dict(DEFAULTS)


def lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
    except OSError:
        return "<this machine's IP>"


# --- OSC ---

def _pad(b: bytes) -> bytes:
    return b + b"\0" * (4 - len(b) % 4)


def osc_message(address: str, *args) -> bytes:
    tags, payload = ",", b""
    for a in args:
        if a is True or a is False:
            tags += "T" if a else "F"
        elif isinstance(a, int):
            tags += "i"
            payload += struct.pack(">i", a)
        elif isinstance(a, float):
            tags += "f"
            payload += struct.pack(">f", a)
        else:
            tags += "s"
            payload += _pad(str(a).encode())
    return _pad(address.encode()) + _pad(tags.encode()) + payload


# --- chest strap ---

class ChestStrap:
    SERVICE = "0000180d-0000-1000-8000-00805f9b34fb"
    MEASUREMENT = "00002a37-0000-1000-8000-00805f9b34fb"
    BATTERY = "00002a19-0000-1000-8000-00805f9b34fb"
    FRESH = 5
    SPIKE = 0.25

    def __init__(self):
        self.lock = threading.Lock()
        self.enabled = False
        self.name = None
        self.status = "off"
        self.bpm = None
        self.at = None
        self.battery = None
        self.window = deque(maxlen=10)
        self.started = False

    def set_enabled(self, on: bool):
        self.enabled = on
        if on and not self.started:
            try:
                import bleak  # noqa: F401
            except ImportError as e:
                self.status = str(e)
                return
            self.started = True
            threading.Thread(target=lambda: asyncio.run(self._loop()), daemon=True).start()
        if not on:
            self.status = "off"

    def latest(self, now: float) -> int | None:
        with self.lock:
            return self.bpm if self.at and now - self.at < self.FRESH else None

    def _on_data(self, _, data: bytearray):
        data = bytes(data)
        flags = data[0]
        bpm = int.from_bytes(data[1:3], "little") if flags & 1 else data[1]
        if (flags >> 1) & 3 == 2 or not 30 <= bpm <= 230:
            return
        self.window.append(bpm)
        mid = median(self.window)
        if len(self.window) >= 5 and abs(bpm - mid) > self.SPIKE * mid:
            return
        with self.lock:
            self.bpm, self.at = bpm, time.time()

    async def _loop(self):
        from bleak import BleakClient, BleakScanner
        while True:
            if not self.enabled:
                await asyncio.sleep(2)
                continue
            self.status = "searching"
            try:
                device = await BleakScanner.find_device_by_filter(
                    lambda d, adv: self.SERVICE in adv.service_uuids, timeout=10)
                if device is None:
                    await asyncio.sleep(5)
                    continue
                async with BleakClient(device, timeout=20) as client:
                    self.name = device.name or device.address
                    self.status = "connected"
                    log(f"chest strap connected: {self.name}")
                    await client.start_notify(self.MEASUREMENT, self._on_data)
                    last_battery = 0.0
                    while client.is_connected and self.enabled:
                        if time.monotonic() - last_battery > 300:
                            try:
                                self.battery = (await client.read_gatt_char(self.BATTERY))[0]
                            except Exception:
                                pass
                            last_battery = time.monotonic()
                        await asyncio.sleep(1)
                    if client.is_connected:
                        try:
                            await asyncio.wait_for(client.stop_notify(self.MEASUREMENT), 5)
                        except Exception:
                            pass
                log(f"chest strap disconnected: {self.name}")
            except Exception as e:
                self.status = f"not connected ({e.__class__.__name__})"
            self.name, self.battery = None, None
            self.window.clear()
            await asyncio.sleep(3)


# --- heasetd battery ---

class HeadsetBattery:
    READ_EVERY = 60.0
    STALE_AFTER = 5

    def __init__(self):
        self.level = None
        self.charging = False
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        try:
            import openvr
        except ImportError:
            return
        while True:
            try:
                vr = openvr.init(openvr.VRApplication_Background)
            except (openvr.OpenVRError, OSError):
                self.level = None
                time.sleep(self.READ_EVERY)
                continue
            try:
                self._connected(openvr, vr)
            except (openvr.OpenVRError, OSError):
                pass
            finally:
                openvr.shutdown()
            self.level = None
            time.sleep(self.READ_EVERY)

    def _connected(self, openvr, vr):
        hmd = openvr.k_unTrackedDeviceIndex_Hmd
        quits = (openvr.VREvent_Quit, openvr.VREvent_DriverRequestedQuit)
        event = openvr.VREvent_t()
        next_read, missing = 0.0, 0
        while True:
            while vr.pollNextEvent(event):
                if event.eventType in quits:
                    return
            if time.monotonic() >= next_read:
                next_read = time.monotonic() + self.READ_EVERY
                if vr.isTrackedDeviceConnected(hmd):
                    missing = 0
                    try:
                        level = vr.getFloatTrackedDeviceProperty(hmd, openvr.Prop_DeviceBatteryPercentage_Float)
                        self.level = round(min(max(level, 0.0), 1.0), 3)
                    except openvr.OpenVRError:
                        self.level = None
                    try:
                        self.charging = vr.getBoolTrackedDeviceProperty(hmd, openvr.Prop_DeviceIsCharging_Bool)
                    except openvr.OpenVRError:
                        self.charging = False
                else:
                    self.level = None
                    missing += 1
                    if missing >= self.STALE_AFTER:
                        return
            time.sleep(1)


# --- hr ---

class HeartRate:
    def __init__(self):
        self.lock = threading.Lock()
        self.settings = load_settings()
        self.strap = ChestStrap()
        self.headset = HeadsetBattery()
        self.watch = None
        self.watch_seen = None
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.error = None
        self.last = {}
        self.last_full = 0.0
        self.chat, self.chat_at = None, 0.0

    def save(self, **changes):
        with self.lock:
            self.settings.update(changes)
            SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            SETTINGS_FILE.write_text(json.dumps(self.settings, indent=1, ensure_ascii=False), encoding="utf-8")

    def ingest(self, batch: dict):
        hr = [h for h in batch.get("hr", ()) if len(h) >= 2]
        with self.lock:
            self.watch_seen = time.time()
            if hr:
                newest = max(hr, key=lambda h: h[0])
                if self.watch is None or newest[0] > self.watch[0]:
                    self.watch = (newest[0], newest[1])

    def current(self) -> tuple[int | None, str]:
        now = time.time()
        bpm = self.strap.latest(now)
        if bpm:
            return bpm, self.strap.name or "chest strap"
        with self.lock:
            if self.watch and now - self.watch[0] < WATCH_FRESH:
                return int(round(self.watch[1])), "Apple Watch"
        return None, ""

    def _send(self, address: str, *args):
        with self.lock:
            addr = (self.settings["oscHost"], int(self.settings["oscPort"]))
        try:
            self.sock.sendto(osc_message(address, *args), addr)
            self.error = None
        except OSError as e:
            self.error = str(e)

    def tick(self) -> tuple[int | None, str]:
        bpm, source = self.current()
        now = time.monotonic()
        values = {
                    "HeartRate": bpm,
                    "hr_connected": bpm is not None,
                    "hr_percent": round(min(bpm / HR_PERCENT_MAX, 1.0), 4) if bpm else None,
                    "HeadsetBattery": self.headset.level,
                    "HeadsetCharging": self.headset.charging if self.headset.level is not None else None
                }
        full = now - self.last_full >= RESEND_SECONDS
        for name, value in values.items():
            if value is not None and (full or self.last.get(name) != value):
                self._send(f"/avatar/parameters/{name}", value)
                self.last[name] = value
        if full:
            self.last_full = now

        with self.lock:
            on, template = self.settings["chatbox"], self.settings["chatboxText"]
        text = template.replace("{hr}", str(bpm))[:144] if on and bpm else None
        if text and now - self.chat_at >= CHATBOX_MIN_GAP and (text != self.chat or now - self.chat_at >= CHATBOX_RESEND):
            self._send("/chatbox/input", text, True, False)
            self.chat, self.chat_at = text, now
        elif not text and self.chat:
            self._send("/chatbox/input", "", True, False)
            self.chat = None
        return bpm, source


# --- watch ---

class Server(ThreadingHTTPServer):
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def make_handler(hr: HeartRate):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def _reply(self, status: int, body: bytes = b""):
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/healthz":
                return self._reply(200, json.dumps({"app": "SleepOSC", "name": socket.gethostname().split(".")[0]}).encode())
            self._reply(404)

        def do_POST(self):
            if self.path != "/v1/ingest":
                return self._reply(404)
            try:
                batch = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                assert isinstance(batch, dict)
            except (ValueError, AssertionError):
                return self._reply(400)
            hr.ingest(batch)
            self._reply(200, json.dumps({"interval": WATCH_INTERVAL, "label": "Heart rate only"}).encode())

    return Handler


class Announcer:
    SERVICE = "_sleeposc._tcp.local."

    def __init__(self, port: int):
        from zeroconf import ServiceInfo, Zeroconf
        name = socket.gethostname().split(".")[0]
        self.zc = Zeroconf()
        self.info = ServiceInfo(
            self.SERVICE, f"{name}.{self.SERVICE}", addresses=[socket.inet_aton(lan_ip())], port=port,
            server=f"hrosc-{name}.local.",
            properties={"app": "SleepOSC", "name": name, "url": f"http://{lan_ip()}:{port}"})
        self.zc.register_service(self.info, allow_name_change=True)

    def close(self):
        self.zc.unregister_service(self.info)
        self.zc.close()


# --- window ---

def show_running_copy() -> bool:
    from PySide6.QtNetwork import QLocalSocket
    sock = QLocalSocket()
    sock.connectToServer(INSTANCE)
    if not sock.waitForConnected(500):
        return False
    sock.write(b"show")
    sock.waitForBytesWritten(500)
    sock.disconnectFromServer()
    return True


def run_window(hr: HeartRate, watch_url: str, port_error: str | None):
    from PySide6.QtCore import QEvent, QTimer
    from PySide6.QtGui import QAction, QGuiApplication, QIcon, QPalette
    from PySide6.QtNetwork import QLocalServer
    from PySide6.QtWidgets import (QApplication, QCheckBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMenu,
                                   QPushButton, QSpinBox, QStyle, QSystemTrayIcon, QVBoxLayout, QWidget)

    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("HROSC")
    icon = Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / "icon.png"
    if icon.exists():
        app.setWindowIcon(QIcon(str(icon)))

    tray = None
    if QSystemTrayIcon.isSystemTrayAvailable():
        tray_icon = app.windowIcon()
        tray = QSystemTrayIcon(tray_icon if not tray_icon.isNull() else app.style().standardIcon(QStyle.SP_ComputerIcon))
        tray.setToolTip("HROSC")
    told_tray = [False]

    class Window(QWidget):
        quitting = False

        def to_tray(self):
            self.hide()
            if not told_tray[0]:
                told_tray[0] = True
                tray.showMessage("HROSC", "Minimized to system tray",
                                 QSystemTrayIcon.Information, 4000)

        def closeEvent(self, event):
            if tray and not self.quitting and hr.settings["closeToTray"]:
                event.ignore()
                self.to_tray()
            else:
                event.accept()
                app.quit()

        def changeEvent(self, event):
            super().changeEvent(event)
            if (event.type() == QEvent.WindowStateChange and self.isMinimized()
                    and tray and hr.settings["minimizeToTray"]):
                QTimer.singleShot(0, self.to_tray)

    window = Window()

    def show_window():
        window.showNormal()
        window.raise_()
        window.activateWindow()

    def quit_app():
        window.quitting = True
        app.quit()

    if tray:
        app.setQuitOnLastWindowClosed(False)
        menu = QMenu()
        show_action = QAction("Open", menu)
        show_action.triggered.connect(show_window)
        quit_action = QAction("Quit", menu)
        quit_action.triggered.connect(quit_app)
        menu.addAction(show_action)
        menu.addSeparator()
        menu.addAction(quit_action)
        tray.setContextMenu(menu)
        tray.activated.connect(lambda reason: (window.hide() if window.isVisible() and not window.isMinimized()
                                               else show_window()) if reason == QSystemTrayIcon.Trigger else None)
        tray.show()

    instance = QLocalServer(window)
    if not instance.listen(INSTANCE):
        QLocalServer.removeServer(INSTANCE)
        instance.listen(INSTANCE)

    def on_second_launch():
        conn = instance.nextPendingConnection()
        if conn:
            conn.readyRead.connect(conn.readAll)
            conn.disconnected.connect(conn.deleteLater)
        show_window()

    instance.newConnection.connect(on_second_launch)

    window.setWindowTitle("HROSC")
    window.setMinimumWidth(380)
    layout = QVBoxLayout(window)
    layout.setContentsMargins(20, 18, 20, 18)
    layout.setSpacing(10)

    def muted(text=""):
        label = QLabel(text)
        label.setStyleSheet("color: palette(placeholder-text);")
        label.setWordWrap(True)
        return label

    bpm_label = muted()  # number and caption in one label, so they share a baseline
    bpm_label.setWordWrap(False)
    layout.addWidget(bpm_label)
    number_color = app.palette().color(QPalette.WindowText).name()

    s = hr.settings
    form = QFormLayout()
    strap_status = muted()
    form.addRow("Chest strap", strap_status)

    watch_row = QHBoxLayout()
    address = QLineEdit(watch_url)
    address.setReadOnly(True)
    copy = QPushButton("Copy")
    copy.clicked.connect(lambda: QGuiApplication.clipboard().setText(watch_url))
    watch_row.addWidget(address)
    watch_row.addWidget(copy)
    form.addRow("Watch", watch_row)
    watch_status = muted()
    form.addRow("", watch_status)
    headset_status = muted()
    form.addRow("Headset", headset_status)

    osc_row = QHBoxLayout()
    osc_host = QLineEdit(s["oscHost"])
    osc_port = QSpinBox()
    osc_port.setRange(1, 65535)
    osc_port.setValue(int(s["oscPort"]))
    osc_row.addWidget(osc_host)
    osc_row.addWidget(osc_port)
    form.addRow("OSC", osc_row)
    osc_host.editingFinished.connect(lambda: hr.save(oscHost=osc_host.text().strip() or "127.0.0.1"))
    osc_port.valueChanged.connect(lambda v: hr.save(oscPort=v))

    chat_on = QCheckBox()
    chat_on.setChecked(bool(s["chatbox"]))
    chat_text = QLineEdit(s["chatboxText"])
    chat_text.setMaxLength(144)
    chat_on.toggled.connect(lambda on: hr.save(chatbox=on))
    chat_text.textChanged.connect(lambda t: hr.save(chatboxText=t))
    chat_row = QHBoxLayout()
    chat_row.addWidget(chat_on)
    chat_row.addWidget(chat_text, 1)
    form.addRow("Chatbox", chat_row)

    if tray:
        tray_row = QHBoxLayout()
        close_tray = QCheckBox("Close to tray")
        close_tray.setChecked(bool(s["closeToTray"]))
        close_tray.toggled.connect(lambda on: hr.save(closeToTray=on))
        min_tray = QCheckBox("Minimize to tray")
        min_tray.setChecked(bool(s["minimizeToTray"]))
        min_tray.toggled.connect(lambda on: hr.save(minimizeToTray=on))
        tray_row.addWidget(close_tray)
        tray_row.addWidget(min_tray)
        tray_row.addStretch()
        form.addRow("Tray", tray_row)
    layout.addLayout(form)
    layout.addStretch()

    def refresh():
        bpm, source = hr.tick()
        caption = f"bpm from {source}" if bpm else "bpm (not connected)"
        bpm_label.setText(f'<span style="font-size: 40px; font-weight: 700; color: {number_color};">{bpm or "--"}</span>'
                          f'&nbsp;&nbsp;{caption}')
        if tray:
            tray.setToolTip(f"{bpm} bpm" if bpm else "Not connected")
        strap = hr.strap
        if strap.name:
            live = strap.latest(time.time())
            strap_status.setText(" ".join(x for x in (
                strap.name, f"{live} bpm" if live else "no signal",
                f"battery {strap.battery}%" if strap.battery is not None else "") if x))
        else:
            strap_status.setText(strap.status)
        with hr.lock:
            seen = hr.watch_seen
        watch_status.setText("Not connected" if seen is None
                             else f"Last upload {int(time.time() - seen)}s ago")
        level = hr.headset.level
        headset_status.setText(f"battery {level:.0%}{' C' if hr.headset.charging else ''}"
                               if level is not None else "unknown")

    timer = QTimer(window)
    timer.timeout.connect(refresh)
    timer.start(500)
    refresh()
    window.show()
    app.exec()


def main():
    for stream in (sys.stdout, sys.stderr):
        if stream:
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8787, help="port")
    ap.add_argument("--headless", action="store_true", help="no window")
    args = ap.parse_args()

    if not args.headless:
        try:
            from PySide6.QtWidgets import QApplication
            QApplication(sys.argv)
            if show_running_copy():
                return
        except ImportError:
            pass

    hr = HeartRate()
    port_error = None
    try:
        server = Server(("0.0.0.0", args.port), make_handler(hr))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            Announcer(args.port)
        except (ImportError, OSError):
            pass
    except OSError:
        port_error = f"Port {args.port} is in use"
        log(port_error)
    hr.strap.set_enabled(True)
    watch_url = f"http://{lan_ip()}:{args.port}"

    if not args.headless:
        try:
            return run_window(hr, watch_url, port_error)
        except ImportError:
            log("Running headless")
    try:
        while True:
            hr.tick()
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
