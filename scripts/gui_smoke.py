#!/usr/bin/env python3
"""Headless GUI smoke test and screenshot tool.

Builds twinfi-gtk in several states against a fake backend on a Broadway
display (no desktop session needed), exercises the main interactions, and
saves a PNG of every view. Exits non-zero on any exception; run with
G_DEBUG=fatal-criticals to also fail on GTK criticals (CI does).

    python3 scripts/gui_smoke.py [OUTPUT_DIR]        # default: ./gui-screenshots
    python3 scripts/gui_smoke.py --jobs 8            # in eight parts at the same time

Needs PyGObject, GTK 4, libadwaita and a headless display: gtk4-broadwayd
(Debian 12+/Ubuntu 24.04+: libgtk-4-bin, Arch: gtk4, Fedora: gtk4) or, where
GTK was built without Broadway (Ubuntu 22.04), Xvfb.

Screenshots need PyGObject >= 3.44; on older bindings the test still builds
and exercises every view but skips the PNGs.
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple, Type, TypeVar, cast
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# A per-process display number avoids clashing with a leftover server.
DISPLAY = os.environ.get("BROADWAY_DISPLAY", f":{40 + os.getpid() % 50}")


def arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build every view of the app on a headless display.")
    parser.add_argument("out", nargs="?", type=Path, default=Path("gui-screenshots"), help="where screenshots go")
    parser.add_argument("--jobs", type=int, default=1, help="do it in this many parts at the same time")
    parser.add_argument("--part", type=int, help=argparse.SUPPRESS)  # which of them, for the processes it starts
    return parser.parse_args()


def run_parts(jobs: int, out: Path) -> int:
    """Every check in one of ``jobs`` processes, each with a display and a D-Bus session of its own."""
    first = 100 + os.getpid() % 800
    command = ["dbus-run-session", "--", sys.executable, __file__, str(out), "--jobs", str(jobs), "--part"]

    def run_part(part: int) -> bool:
        env = {**os.environ, "BROADWAY_DISPLAY": f":{first + part}"}
        done = subprocess.run([*command, str(part)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
        print(done.stdout.decode(errors="replace"), flush=True)
        return done.returncode == 0

    with ThreadPoolExecutor(jobs) as pool:
        passed = sum(pool.map(run_part, range(jobs)))
    print(f"{passed} of {jobs} parts passed")
    return 0 if passed == jobs else 1


ARGS = arguments()
if ARGS.jobs > 1 and ARGS.part is None:
    sys.exit(run_parts(ARGS.jobs, ARGS.out))


def serve_display(*command: str) -> None:
    """Run ``command`` until this process has ended: GDK ends it with an error if the display goes first."""
    ended, _ours = os.pipe()  # nothing closes ours before that
    until = '"$@" & read -r _; kill $!'
    quiet = subprocess.DEVNULL
    subprocess.Popen(["sh", "-c", until, "sh", *command], stdin=ended, stdout=quiet, stderr=quiet)
    os.close(ended)


def start_display() -> None:
    """Start a headless display server and point GDK at it."""
    broadwayd = shutil.which("gtk4-broadwayd") or shutil.which("broadwayd")
    if broadwayd:
        serve_display(broadwayd, DISPLAY)
        os.environ.update(GDK_BACKEND="broadway", BROADWAY_DISPLAY=DISPLAY)
    elif shutil.which("Xvfb"):
        serve_display("Xvfb", DISPLAY, "-screen", "0", "1280x1024x24", "-nolisten", "tcp")
        os.environ.update(GDK_BACKEND="x11", DISPLAY=DISPLAY, GSK_RENDERER="cairo")
    else:
        sys.exit("Need gtk4-broadwayd or Xvfb for a headless display.")
    time.sleep(1.5)


start_display()
SCREENSHOTS: Dict[str, bool] = {"enabled": True}

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from tests import documents  # noqa: E402
from twinfi_cli.config import groups  # noqa: E402
from twinfi_cli.config.vpnfile import LARGEST  # noqa: E402
from twinfi_cli.core.errors import UsageError  # noqa: E402
from twinfi_cli.hw.capability import HardwareCapability  # noqa: E402
from twinfi_cli.hw.interfaces import StaLink  # noqa: E402
from twinfi_cli.net.channels import Channel  # noqa: E402
from twinfi_cli.schema import (  # noqa: E402
    VPN_STEP,
    ClientJson,
    Detect,
    DeviceGroup,
    HotspotJson,
    PhoneJson,
    SlowJson,
    Status,
    StatusConfig,
    UsageDays,
    VpnJson,
)
from twinfi_cli.services.slow import Facts, Neighbour, findings  # noqa: E402
from twinfi_gui import compat, logview, vpnfile  # noqa: E402

# PyGObject < 3.44 can't return GskRenderNode from Gtk.Snapshot.to_node()
# (3.42.1 even emits a GLib critical), so only the screenshots are skipped there.
if gi.version_info < (3, 44, 0):
    print(f"note: PyGObject {gi.__version__} is too old for screenshots; building views only")
    SCREENSHOTS["enabled"] = False
from twinfi_gui.app import AppTray, TwinfiApp  # noqa: E402
from twinfi_gui.backend import Result, TwinfiBackend  # noqa: E402
from twinfi_gui.helpers import APP_ID, NEWS, SHORTCUTS, TRAY_ICONS, load_gui_prefs, save_gui_prefs, tray_icons_installed  # noqa: E402
from twinfi_gui.pages.charts import Bars  # noqa: E402
from twinfi_gui.pages.clients import ClientRow  # noqa: E402
from twinfi_gui.pages.device import DevicePage  # noqa: E402
from twinfi_gui.pages.settings import SCHEDULE_KEYS, SettingsPage  # noqa: E402
from twinfi_gui.pages.slow import NOTHING  # noqa: E402
from twinfi_gui.pages.usage import UsagePage  # noqa: E402
from twinfi_gui.pages.vpn import FileRow, VpnPage  # noqa: E402
from twinfi_gui.pages.widgets import Badges  # noqa: E402
from twinfi_gui.share import PhoneDialog  # noqa: E402
from twinfi_gui.tray.bus import register_object  # noqa: E402
from twinfi_gui.window import MissingTwinfiWindow, TwinfiWindow  # noqa: E402

W = TypeVar("W", bound=Gtk.Widget)
SSID = "Café <Laptop> & co"


def smoke_hotspot(blocked: Sequence[str] = ("de:ad:be:ef:00:01",), capped: Sequence[str] = ()) -> HotspotJson:
    hotspot = documents.hotspot(
        ssid=SSID,
        capped=capped,
        subnet="192.168.42.0/24",
        gateway="192.168.42.1",
        blocked=blocked,
        notes=[
            "Method hostapd: the best one for this card and setup.",
            "Your band setting is 5 GHz, but the hotspot is on 2.4 GHz because it shares your WiFi's channel. ",
            "To always use your band, set method to p2p (Wi-Fi Direct; shares the radio's speed).",
            "Channel 6 (2.4 GHz): the same as your WiFi's (this card uses one channel for both).",
        ],
    )
    hotspot["started_at"] = (datetime.now(timezone.utc) - timedelta(hours=3, minutes=5)).isoformat()
    return hotspot


def smoke_config(blocked_macs: Optional[List[str]] = None) -> StatusConfig:
    return documents.status_config(
        profiles=["default", "travel"],
        ssid=SSID,
        band="a",
        channel="157",
        method="p2p",
        security="wpa2",
        metered="no",
        isolate=True,
        idle_stop=45,  # not one of the app's presets
        data_cap=1500,  # nor this
        data_cap_period="daily",
        total_cap=25_000,  # nor this
        total_cap_action="stop",
        allowed_macs=["aa:bb:cc:dd:ee:ff"],
        blocked_macs=blocked_macs,
        # One connected device (its limit shows in its row) and one that isn't.
        client_limits={"aa:bb:cc:dd:ee:ff": 8000, "12:34:56:78:9a:bc": 2000},
        device_names={"12:34:56:78:9a:bc": "Living room TV"},
    )


def smoke_status(
    hotspot: Optional[HotspotJson],
    clients: Sequence[ClientJson] = (),
    config: Optional[StatusConfig] = None,
    stale: bool = False,
    idle_stop_at: Optional[str] = None,
    data_used_bytes: Optional[int] = None,
    total_cap_used_bytes: Optional[int] = None,
) -> Status:
    return documents.status(
        hotspot=hotspot,
        clients=clients,
        idle_stop_at=idle_stop_at,
        data_used_bytes=data_used_bytes,
        total_cap_bytes=25_000_000_000 if total_cap_used_bytes else None,
        total_cap_used_bytes=total_cap_used_bytes,
        interfaces=[documents.interface("wlo1", "Home")],
        autostart=documents.autostart("systemd", enabled=False, running=False),
        config=config or smoke_config(),
        stale=stale,
    )


CLIENTS = [
    documents.client(
        "aa:bb:cc:dd:ee:ff",
        ip="192.168.42.17",
        hostname="pixel-8",
        limit_kbps=8000,
        download_bytes=1_203_398_811,
        upload_bytes=84_213_377,
        signal_dbm=-52,
        connected_seconds=1502,
        used_bytes=1_850_000_000,  # it reconnected: more than this connection
        cap_bytes=750_000_000,
        cap_used_bytes=510_000_000,
    ),
    documents.client(  # used its data_cap
        "11:22:33:44:55:66", limit_kbps=256, capped=True, cap_bytes=1_500_000_000, cap_used_bytes=1_600_000_000
    ),
]
DETECT_OK = documents.detect(
    documents.capability(driver="iwlwifi", chipset="Intel Wi-Fi 6 AX201", ap_frequencies=[2412, 2437, 5180, 5745])
)
DETECT_SINGLE = documents.detect(
    documents.capability(ap_sta=False, driver="rtl88x2bu", chipset=""),
    methods={"hostapd": "needs hostapd, dnsmasq", "nmcli": "ready"},
)

SCENARIOS: Dict[str, Tuple[Optional[Status], Optional[Detect]]] = {
    "on": (
        smoke_status(
            smoke_hotspot(capped=["11:22:33:44:55:66"]),
            CLIENTS,
            data_used_bytes=1_287_612_188,
            total_cap_used_bytes=21_300_000_000,
        ),
        DETECT_OK,
    ),
    # idle_stop is on and nobody is connected: the Hotspot tab says when it stops.
    "on-empty": (smoke_status(smoke_hotspot(blocked=()), idle_stop_at="2026-01-02T10:30:00+00:00"), DETECT_OK),
    "off": (smoke_status(None), DETECT_OK),
    # Blocked devices are saved in the profile: the Devices tab lists them while the hotspot is off.
    "off-blocked": (smoke_status(None, config=smoke_config(blocked_macs=["de:ad:be:ef:00:01"])), DETECT_OK),
    "off-settings-lost": (documents.status(settings_lost=True, config=smoke_config()), DETECT_OK),
    "off-single-radio": (smoke_status(None, stale=True), DETECT_SINGLE),
    "unavailable": (None, None),
}


class FakeBackend(TwinfiBackend):
    """Answers with fixed documents; privileged commands are recorded instead of run."""

    def __init__(self, status: Optional[Status], detect: Optional[Detect]) -> None:
        super().__init__("/usr/bin/twinfi")
        self._status, self._detect = status, detect
        self.commands: List[Tuple[str, ...]] = []
        self.history: UsageDays = {}
        self.csv: Optional[str] = "date,device,mac,bytes\n"
        self.slow: Optional[SlowJson] = None
        self.fail_start = ""  # what a start says when it fails
        self.fail_vpn = ""  # and what `vpn` does
        self.log: List[str] = []  # what connecting a VPN prints
        self.goes_on = threading.Event()  # unset while it connects
        self.goes_on.set()
        self.given: List[Optional[str]] = []  # what the commands got through standard input
        self.phone: PhoneJson = {
            "on": False,
            "devices": [],
            "address": "https://192.168.42.1:8443",
            "fingerprint": ":".join(["A1", "B2", "C3", "D4"] * 8),
            "problem": None,
            "password": None,
        }
        self.restart_needed = False  # does the CLI say that what is saved waits for a restart?

    def available(self) -> bool:
        return True

    def status(self) -> Optional[Status]:
        return self._status

    def detect(self) -> Optional[Detect]:
        return self._detect

    def why_slow(self, speed: bool = False) -> Optional[SlowJson]:
        self.commands.append(("why-slow", *(["--speed"] if speed else [])))
        return self.slow

    def usage(self) -> Optional[UsageDays]:
        return self.history

    def phones(self) -> Optional[PhoneJson]:
        return self.phone

    def usage_csv(self) -> Optional[str]:
        return self.csv

    def text(self, *args: str) -> str:
        return "No USB WiFi adapters detected."

    def _tell(self, heard: Optional[Callable[[str], object]]) -> None:
        if heard is not None:
            for line in self.log:
                heard(line)
            self.goes_on.wait(20)

    def _phone(self, action: str, *more: str) -> PhoneJson:
        devices = [mac for mac in self.phone["devices"] if action != "remove" or mac not in more]
        added = [mac for mac in more if ":" in mac and action == "on"]
        self.phone = {**self.phone, "on": action != "off" and bool(devices + added), "devices": devices + added}
        return {**self.phone, "password": "Rk4mPz8wXc2nVb7T" if action == "password" or added else None}

    def privileged(
        self,
        *args: str,
        stdin: Optional[str] = None,
        success: str = "Done.",
        timeout: float = 120,
        heard: Optional[Callable[[str], object]] = None,
    ) -> Result:
        self.commands.append(args)
        self.given.append(stdin)
        self._tell(heard)
        if self.fail_vpn and args[0] == "vpn":
            return Result(False, self.fail_vpn)
        if self.restart_needed and args[0] == "config":
            return Result(True, success, "Restart the hotspot to apply: sudo twinfi restart")
        if self.fail_start and args[0] == "start":
            return Result(False, self.fail_start)
        if args == ("report", "-"):
            return Result(True, success, "the report")
        if args[0] == "phone":
            return Result(True, success, json.dumps(self._phone(*args[1:])))
        if args == ("backup", "-"):
            return Result(True, success, "the backup")
        if args[:3] == ("config", "--json", "--show-password"):
            return Result(True, success, json.dumps(documents.config_json(smoke_config(), "kd7Ws3qPzT9mXbR2")))
        if args[:2] in (("people", "add"), ("people", "show"), ("guest", "on"), ("guest", "show")):
            join = {"ssid": "HomeSpot", "password": "Rk4mPz8wXc2nVb7T", "hidden": False}
            return Result(True, success, json.dumps({"join": join, "problem": None}))
        return Result(True, success)

    def ran(self, *prefix: str) -> Optional[Tuple[str, ...]]:
        """The last twinfi command run that starts with ``prefix``."""
        return next((c for c in reversed(self.commands) if c[: len(prefix)] == prefix), None)


def pump(seconds: float) -> None:
    ctx = GLib.MainContext.default()
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        ctx.iteration(False)
        time.sleep(0.005)


def draw(widget: Gtk.Widget, seconds: float = 0.8) -> None:
    """As pump, for what moves: without a viewer, the display draws only when it is asked to."""
    for _ in range(round(seconds / 0.05)):
        widget.queue_draw()
        pump(0.05)


def x11_screenshot(widget: Gtk.Widget, path: Path) -> bool:
    """Grab the window from Xvfb with ImageMagick (for PyGObject < 3.44)."""
    if os.environ.get("GDK_BACKEND") != "x11" or not shutil.which("import"):
        return False
    pump(0.6)
    geometry = f"{widget.get_width()}x{widget.get_height()}+0+0"
    subprocess.run(["import", "-window", "root", "-crop", geometry, str(path)], check=False)
    return True


def screenshot(widget: Gtk.Widget, path: Path) -> None:
    if not SCREENSHOTS["enabled"]:
        if not x11_screenshot(widget, path):
            pump(0.3)  # still let the view lay out and draw
        return
    for _ in range(100):
        widget.queue_draw()
        pump(0.05)
        snapshot = Gtk.Snapshot.new()
        Gtk.WidgetPaintable.new(widget).snapshot(snapshot, widget.get_width(), widget.get_height())
        try:
            node = snapshot.to_node()
        except TypeError:  # PyGObject < 3.44 can't return GskRenderNode
            print("note: PyGObject too old for screenshots; building views only")
            SCREENSHOTS["enabled"] = False
            pump(0.3)
            return
        native = widget.get_native()
        renderer = native.get_renderer() if native else None
        if node is not None and renderer is not None:
            renderer.render_texture(node, None).save_to_png(str(path))
            return
    raise RuntimeError(f"nothing rendered for {path.name}")


def capture_dialog(main: Adw.ApplicationWindow, path: Path, whole: bool = False) -> None:
    """Screenshot and close the dialog the main window just opened; ``whole``: all of it must be in view.

    libadwaita >= 1.5 shows Adw.Dialog inside its parent window; older versions
    open a separate window.
    """
    pump(0.8)
    dialog = main.get_visible_dialog() if hasattr(main, "get_visible_dialog") else None
    if dialog is not None:
        screenshot(dialog, path)  # a window snapshot doesn't include the dialog layer
        if whole:
            child = dialog.get_child()
            assert child is not None
            # The least height: libadwaita >= 1.6 reports a natural one with room to spare.
            needed = child.measure(Gtk.Orientation.VERTICAL, child.get_width())[0]
            assert child.get_height() >= needed, f"{path.name}: {child.get_height()} px high, needs {needed}"
            for area in descendants(child):
                if isinstance(area, Gtk.ScrolledWindow):
                    scroll = area.get_vadjustment()
                    shown, whole_height = scroll.get_page_size(), scroll.get_upper()
                    assert shown >= whole_height, f"{path.name}: shows {shown:.0f} of {whole_height:.0f} px"
        dialog.force_close()
        pump(0.3)
        return
    others = [w for w in Gtk.Window.list_toplevels() if w is not main and w.get_visible()]
    assert others, f"no dialog opened for {path.name}"
    screenshot(others[0], path)
    for window in others:
        if isinstance(window, Gtk.Window):
            window.close()


WATCHER_XML = """<node><interface name="org.kde.StatusNotifierWatcher">
  <method name="RegisterStatusNotifierItem"><arg type="s" direction="in"/></method>
</interface></node>"""


def fake_tray_watcher(bus: Gio.DBusConnection) -> List[str]:
    """Stand in for a panel's tray: own the watcher name and record registrations."""
    items: List[str] = []

    def call(
        _bus: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        _method: str,
        params: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        items.append(str(params.unpack()[0]))
        invocation.return_value(None)

    iface = Gio.DBusNodeInfo.new_for_xml(WATCHER_XML).interfaces[0]
    register_object(bus, "/StatusNotifierWatcher", iface, call)
    Gio.bus_own_name_on_connection(bus, "org.kde.StatusNotifierWatcher", Gio.BusNameOwnerFlags.NONE, None, None)
    return items


def visible_share(texture: Gdk.Texture, rgb: Tuple[int, int, int]) -> float:
    """Share of a texture's opaque pixels close to ``rgb`` (0 when nothing is drawn)."""
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf

    loader = GdkPixbuf.PixbufLoader.new_with_type("png")
    loader.write(texture.save_to_png_bytes().get_data())
    loader.close()
    loaded = loader.get_pixbuf()
    assert loaded is not None, "the texture isn't a PNG"
    pixbuf = loaded.add_alpha(False, 0, 0, 0)
    assert pixbuf is not None
    pixels, stride = pixbuf.get_pixels(), pixbuf.get_rowstride()
    seen = close = 0
    for y in range(pixbuf.get_height()):
        for x in range(pixbuf.get_width()):
            r, g, b, a = pixels[y * stride + x * 4 : y * stride + x * 4 + 4]
            if a > 128:
                seen += 1
                close += all(abs(c - want) < 60 for c, want in zip((r, g, b), rgb, strict=True))
    return close / seen if seen > 100 else 0.0


def check_tray_icons() -> None:
    """Each tray icon takes the colour GTK asks for, as on a light or dark panel."""
    if not SCREENSHOTS["enabled"]:
        return  # rendering needs PyGObject >= 3.44
    host = Gtk.Window()
    host.present()
    pump(0.3)
    red = Gdk.RGBA()
    red.parse("#ff0000")
    for name in TRAY_ICONS:
        path = compat.ICONS_DIR / "hicolor/symbolic/apps" / f"{name}.svg"
        paintable = Gtk.IconPaintable.new_for_file(Gio.File.new_for_path(str(path)), 64, 1)
        snapshot = Gtk.Snapshot.new()
        paintable.snapshot_symbolic(snapshot, 64, 64, [red])
        renderer, node = host.get_renderer(), snapshot.to_node()
        assert renderer is not None and node is not None, name
        texture = renderer.render_texture(node, None)
        share = visible_share(texture, (255, 0, 0))
        assert share > 0.95, f"{name}: only {share:.0%} of the icon took the panel colour"
    host.close()


def check_qr_without_pillow() -> None:
    """The share dialog's QR code draws from qrcode's matrix; Pillow isn't needed."""
    try:
        import qrcode
    except ImportError:
        print("note: python qrcode is not installed; QR check skipped")
        return
    from twinfi_gui import share

    payload = "WIFI:T:WPA;S:Smoke Test;P:kd7Ws3qPzT9mXbR2;;"
    blocked = ("PIL", "PIL.Image", "qrcode.image.pil")
    saved = {name: sys.modules.get(name) for name in blocked}
    for name in blocked:
        sys.modules[name] = None  # type: ignore[assignment]  # None: any import of it fails
    try:
        texture = share.qr_texture(payload)
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
    assert texture is not None, "no QR code without Pillow"

    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=2)
    qr.add_data(payload)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    scale = texture.get_width() // len(matrix)
    assert scale > 0 and texture.get_width() == texture.get_height() == len(matrix) * scale, texture.get_width()

    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf

    loader = GdkPixbuf.PixbufLoader.new_with_type("png")
    loader.write(texture.save_to_png_bytes().get_data())
    loader.close()
    pixbuf = loader.get_pixbuf()
    assert pixbuf is not None, "the QR texture isn't a PNG"
    pixels, stride, step = pixbuf.get_pixels(), pixbuf.get_rowstride(), pixbuf.get_n_channels()
    for y, row in enumerate(matrix):
        for x, dark in enumerate(row):
            cx, cy = x * scale + scale // 2, y * scale + scale // 2
            red = pixels[cy * stride + cx * step]
            assert (red < 64) == dark, f"module ({x}, {y}) drawn {'light' if dark else 'dark'}"


class MenuEntry(NamedTuple):
    """One entry of a dbusmenu layout: (id, properties, children)."""

    id: int
    props: Dict[str, object]
    children: List[MenuEntry]


def menu_entry(value: object) -> MenuEntry:
    """A dbusmenu ``(ia{sv}av)`` layout as unpacked by GLib."""
    assert isinstance(value, tuple) and len(value) == 3, value
    item_id, props, children = value
    assert isinstance(item_id, int) and isinstance(props, dict) and isinstance(children, list), value
    return MenuEntry(item_id, {str(k): v for k, v in props.items()}, [menu_entry(c) for c in children])


class TrayClient:
    """Calls the tray icon over D-Bus as a panel would."""

    def __init__(self, bus: Gio.DBusConnection, name: str):
        self.bus, self.name = bus, name

    def call(self, path: str, iface: str, method: str, args: GLib.Variant) -> Tuple[object, ...]:
        """Async, as the tray answers on this main loop."""
        reply: List[GLib.Variant] = []

        def finish(conn: Gio.DBusConnection, result: Gio.AsyncResult) -> None:
            reply.append(conn.call_finish(result))

        self.bus.call(self.name, path, iface, method, args, None, Gio.DBusCallFlags.NONE, 2000, None, finish)
        for _ in range(100):
            pump(0.02)
            if reply:
                values = reply[0].unpack()
                assert isinstance(values, tuple), values
                return values
        raise RuntimeError(f"no reply to {method}")

    def click(self, item_id: int) -> None:
        event = GLib.Variant("(isvu)", (item_id, "clicked", GLib.Variant("s", ""), 0))
        self.call("/MenuBar", "com.canonical.dbusmenu", "Event", event)
        pump(0.5)

    def menu(self) -> List[MenuEntry]:
        layout = self.call("/MenuBar", "com.canonical.dbusmenu", "GetLayout", GLib.Variant("(iias)", (0, -1, [])))
        return menu_entry(layout[1]).children

    def prop(self, name: str) -> object:
        args = GLib.Variant("(ss)", ("org.kde.StatusNotifierItem", name))
        return self.call("/StatusNotifierItem", "org.freedesktop.DBus.Properties", "Get", args)[0]

    def statuses(self) -> List[str]:
        """The NewStatus signals from now on."""
        seen: List[str] = []

        def new_status(
            _conn: Gio.DBusConnection,
            _sender: Optional[str],
            _path: str,
            _iface: str,
            _signal: str,
            params: GLib.Variant,
        ) -> None:
            seen.append(str(params.unpack()[0]))

        self.bus.signal_subscribe(
            self.name,
            "org.kde.StatusNotifierItem",
            "NewStatus",
            "/StatusNotifierItem",
            None,
            Gio.DBusSignalFlags.NONE,
            new_status,
        )
        return seen


class AppStub:
    quit_called = False

    def on_tray_change(self, available: bool) -> None:
        pass

    def quit(self) -> None:
        AppStub.quit_called = True


def check_tray(app: Adw.Application) -> None:
    """The tray icon registers, its menu drives the window, and closing hides to it."""
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    registered = fake_tray_watcher(bus)
    backend = FakeBackend(*SCENARIOS["on"])
    win = TwinfiWindow(app, backend)
    win.present()
    tray = AppTray(AppStub(), win)
    for _ in range(200):  # registered, and the first status is in (slow runners need a while)
        pump(0.05)
        if tray.available and win.data:
            break
    assert tray.available and registered == [tray.icon.name], registered
    assert win.data, "no status after 10 s"
    client = TrayClient(bus, tray.icon.name)
    labels = check_tray_menu(client)
    check_tray_icon(client, tray, win, backend)
    check_tray_drives_the_window(client, labels, win, backend)
    tray.close()
    win.tray = None
    win.close()
    pump(0.2)


def check_tray_icon(client: TrayClient, tray: AppTray, win: TwinfiWindow, backend: FakeBackend) -> None:
    """The app's own icon: by name when it's installed in the system theme, and always as
    pixmaps (no IconThemePath: Quickshell reads it as a flat folder); passive while off, if asked."""
    tray.set_hide_when_off(False)  # whatever this user's saved setting is
    named = tray_icons_installed()

    def shown(name: str) -> str:
        return name if named else ""

    assert client.prop("IconName") == shown(f"{APP_ID}-symbolic"), client.prop("IconName")
    assert client.prop("IconThemePath") == "", client.prop("IconThemePath")
    assert client.prop("IconPixmap"), "no pixmaps"
    assert client.prop("Status") == "Active"
    statuses = client.statuses()
    saved = backend.status()
    assert saved is not None
    off = saved.copy()
    off["hotspot"] = None
    # From the backend, not into the window: it reads the status again every two seconds.
    backend._status = off
    win.refresh_now()
    until(lambda: win.data == off, "the window never saw it off")
    tray.set_hide_when_off(True)
    pump(0.2)
    assert client.prop("Status") == "Passive" and statuses == ["Passive"], statuses
    assert client.prop("IconName") == shown(f"{APP_ID}-off-symbolic"), client.prop("IconName")
    assert tray.icon.icon == f"{APP_ID}-off-symbolic", tray.icon.icon
    tray.set_hide_when_off(False)
    backend._status = saved
    win.refresh_now()
    until(lambda: win.data == saved, "the window never saw it on again")
    pump(0.2)
    assert client.prop("Status") == "Active" and statuses == ["Passive", "Active"], statuses


def check_tray_menu(client: TrayClient) -> Dict[str, int]:
    """The menu's items and submenus; their ids by label."""
    children = client.menu()
    labels = {str(e.props["label"]): e.id for e in children if "label" in e.props}
    assert "Stop Hotspot" in labels and "Quit" in labels, labels
    submenus = {str(e.props.get("label")): e.children for e in children if e.children}
    profiles = {str(e.props["label"]): e.props.get("toggle-state") for e in submenus["Profile"]}
    assert profiles == {"default": 1, "travel": 0}, profiles
    bands = {str(e.props["label"]): e.props.get("toggle-state") for e in submenus["Band"]}
    assert bands == {"Automatic": 0, "2.4 GHz": 0, "5 GHz": 1}, bands
    return labels


def check_tray_drives_the_window(
    client: TrayClient, labels: Dict[str, int], win: TwinfiWindow, backend: FakeBackend
) -> None:
    client.click(labels["Settings…"])
    assert win.stack.get_visible_child_name() == "settings"
    client.click(labels["Stop Hotspot"])
    assert backend.ran("stop"), backend.commands
    win.close()  # with a tray: hide, don't quit
    pump(0.2)
    assert not win.get_visible(), "closing with a tray should hide the window"
    client.call("/StatusNotifierItem", "org.kde.StatusNotifierItem", "Activate", GLib.Variant("(ii)", (0, 0)))
    pump(0.3)
    assert win.get_visible(), "clicking the tray icon should show the window"
    client.click(labels["Quit"])
    assert AppStub.quit_called


def check_clipboard() -> None:
    """The Copy buttons' helper puts the text on the clipboard."""
    label = Gtk.Label()
    compat.copy_to_clipboard(label, "Smoke Test network")
    read: List[Optional[str]] = []

    def finish(clipboard: Gdk.Clipboard, result: Gio.AsyncResult) -> None:
        read.append(clipboard.read_text_finish(result))

    label.get_clipboard().read_text_async(None, finish)
    deadline = time.monotonic() + 5
    while not read and time.monotonic() < deadline:
        pump(0.05)
    assert read == ["Smoke Test network"], read


class SlowBackend(FakeBackend):
    """Its privileged commands and its status take as long as they are told to."""

    def __init__(self) -> None:
        super().__init__(*SCENARIOS["on"])
        self.ends = threading.Event()  # what runs waits for it
        self.reads = 0

    def status(self) -> Optional[Status]:
        self.reads += 1
        read = json.loads(json.dumps(super().status()))
        time.sleep(0.2)
        return cast(Status, read)

    def privileged(
        self,
        *args: str,
        stdin: Optional[str] = None,
        success: str = "Done.",
        timeout: float = 120,
        heard: Optional[Callable[[str], object]] = None,
    ) -> Result:
        self.ends.wait(10)
        status = super().status()
        assert status is not None
        if args == ("sites", "ads", "on") and not self.fail_vpn:
            status["config"]["block_ads"] = True
        return Result(False, self.fail_vpn) if self.fail_vpn else super().privileged(*args, stdin=stdin)


def check_feedback(app: Adw.Application, out: Path) -> None:
    """What is clicked shows so at once and until its result does; what is clicked meanwhile waits its turn."""
    backend = SlowBackend()
    backend._status = cast(Status, json.loads(json.dumps(backend._status)))
    win = TwinfiWindow(app, backend)
    win.present()
    pump(0.8)
    win.show_page("settings")
    win.settings_page.open("sites")
    ads, button = win.settings_page.sites.ads, win.settings_page.sites.update_list
    ads.set_active(True)
    assert ads.has_css_class("working") and win.busy, "nothing shows that it was clicked"
    button.emit("clicked")
    button.emit("clicked")
    assert button.has_css_class("working"), "what waits for its turn doesn't show it"
    win._on_poll()
    pump(0.5)
    assert ads.get_active(), "a status read meanwhile put the switch back"
    assert win.hotspot_page.toggle.get_sensitive(), "another action takes the hotspot's button away"
    screenshot(win, out / "working.png")
    win.refresh()  # an answer from before the change is on its way when it ends
    pump(0.05)
    backend.ends.set()
    until(lambda: not win.busy)
    assert ads.get_active() and not ads.has_css_class("working"), "the switch went back for a moment"
    assert not button.has_css_class("working") and button.get_can_target()
    assert backend.commands.count(("sites", "ads", "update")) == 1, backend.commands

    backend.fail_vpn = "Authentication cancelled."
    ads.set_active(False)
    until(lambda: not win.busy)
    assert ads.get_active(), "an action that failed left the switch where it was put"
    win.close()
    pump(0.2)


def until(done: Callable[[], bool], why: str = "it never ended", seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < deadline, why
        pump(0.02)


def check_profile_delete(page: SettingsPage, backend: FakeBackend) -> None:
    """Deleting a profile asks for a second click first."""
    page.delete_btn.emit("clicked")
    pump(0.5)
    assert not backend.ran("profile", "delete"), "deleted a profile without confirmation"
    assert page.delete_btn.get_label() == "Confirm Delete", page.delete_btn.get_label()
    page.delete_btn.emit("clicked")
    pump(0.5)
    assert backend.ran("profile", "delete", "travel"), backend.commands
    assert page.delete_btn.get_label() == "Delete"


def check_data_cap_rows(page: SettingsPage) -> None:
    """The profile's cap and its period are shown; the period only with a cap. Leaves 2 GB a session chosen."""
    from twinfi_gui.helpers import DATA_CAP_PERIOD

    assert page._cap_choices.at(page.data_cap.get_selected()).label == "1.5 GB", page._cap_choices.labels
    assert DATA_CAP_PERIOD.at(page.cap_period.get_selected()).value == "daily", page.cap_period.get_selected()
    assert page.cap_period.get_visible(), "the cap's period hidden though a cap is set"
    assert page._total_choices.at(page.total_cap.get_selected()).label == "25 GB", page._total_choices.labels
    page.data_cap.set_selected(page._cap_choices.index("off"))
    assert page.cap_period.get_visible() and page.total_action.get_visible()  # the total cap needs them
    page.total_cap.set_selected(page._total_choices.index("off"))
    assert not page.total_action.get_visible()
    assert not page.cap_period.get_visible(), "the cap's period shown without a cap"
    page.data_cap.set_selected(page._cap_choices.index("2000"))
    page.cap_period.set_selected(DATA_CAP_PERIOD.index("session"))


def descendants(widget: Gtk.Widget) -> List[Gtk.Widget]:
    found, child = [], widget.get_first_child()
    while child is not None:
        found += [child, *descendants(child)]
        child = child.get_next_sibling()
    return found


def press_toast(win: TwinfiWindow, label: str) -> None:
    """Press the button of the last toast, which must say ``label``."""
    assert win.last_toast is not None and win.last_toast.get_button_label() == label, win.last_toast
    buttons = [w for w in descendants(win.toasts) if isinstance(w, Gtk.Button) and w.get_label() == label]
    assert buttons, f"no {label} button is shown"
    buttons[-1].emit("clicked")
    pump(0.5)


def badges(row: ClientRow) -> List[str]:
    return badge_texts(row.badges)


def check_device_caps(app: Adw.Application, out: Path) -> None:
    """A device's own data cap: shown, changed in its menu, and removed for one that isn't connected."""
    phone, laptop, tv = "aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66", "12:34:56:78:9a:bc"
    config = smoke_config()
    config["client_caps"] = {phone: 750, tv: 0}  # 750 MB: not one of the app's presets
    status = smoke_status(smoke_hotspot(blocked=()), CLIENTS, config=config)
    backend = FakeBackend(status, DETECT_OK)
    backend.history = smoke_history()
    win = TwinfiWindow(app, backend)
    win.present()
    pump(0.8)
    win.show_page("clients")
    pump(0.3)
    page = win.clients_page
    assert "750 MB cap" in badges(page.rows[phone]), badges(page.rows[phone])
    assert not any(text.endswith(" cap") for text in badges(page.rows[laptop])), badges(page.rows[laptop])

    check_device_cap(win, backend, phone, out)
    check_saved_caps(win, backend, phone, status, out)
    win.close()
    pump(0.2)


def open_device(win: TwinfiWindow, mac: str) -> DevicePage:
    """Choose the device's row, as a click or Enter does, and return its page."""
    page = win.clients_page
    rows = page.rows[mac].widget.get_parent()
    assert isinstance(rows, Gtk.ListBox), rows
    rows.emit("row-activated", page.rows[mac].widget)
    pump(0.5)
    assert page.widget.get_visible_child_name() == "device" and page.device.mac == mac, page.device.mac
    return page.device


def badge_texts(badges: Badges) -> List[str]:
    return [badge.text for badge in badges.shown]


def check_device_cap(win: TwinfiWindow, backend: FakeBackend, mac: str, out: Path) -> None:
    """Setting the device's cap on its page: another size, none, and the profile's again."""
    device = open_device(win, mac)
    assert device.cap.choices.at(device.cap.field.get_selected()).label == "750 MB", device.cap.choices.labels
    assert device.cap.choices.at(0).label == "Profile's (1.5 GB)", device.cap.choices.labels
    assert device.cap_use.used.get_label() == "510 MB of 750 MB used today", device.cap_use.used.get_label()
    assert not device.cap.button.get_sensitive(), "Apply offered with nothing changed"
    screenshot(win, out / "device.png")
    for value, command in (("2000", ("cap", mac, "2000")), ("off", ("cap", mac, "off")), ("", ("uncap", mac))):
        device.cap.choose(value)
        win.refresh()  # a refresh keeps the choice
        pump(0.3)
        assert device.cap.button.get_sensitive(), "Apply not offered after a change"
        device.cap.button.emit("clicked")
        pump(0.5)
        assert backend.ran("clients") == ("clients", *command), backend.commands
    device.back.emit("clicked")
    pump(0.3)
    assert win.clients_page.widget.get_visible_child_name() == "list"


def smoke_history() -> UsageDays:
    """A month of two devices, busier at weekends, with a few days off."""
    history: UsageDays = {}
    for ago in range(30):
        day = date.today() - timedelta(days=ago)
        if ago % 9 != 4:
            busy = 3 if day.weekday() >= 5 else 1
            phone = (400 + 137 * ago % 600) * busy * 1_000_000
            history[day.isoformat()] = {"aa:bb:cc:dd:ee:ff": phone, "12:34:56:78:9a:bc": 350_000_000 * (ago % 4)}
    return history


def check_usage(app: Adw.Application, out: Path) -> None:
    """The Usage tab, and the speed on the Hotspot tab, which grows with the devices' counters."""
    status = smoke_status(smoke_hotspot(), [client.copy() for client in CLIENTS], data_used_bytes=1_287_612_188)
    backend = FakeBackend(status, DETECT_OK)
    win = TwinfiWindow(app, backend)
    win.present()
    pump(0.8)
    assert win.usage_page.widget.get_visible_child_name() == "empty"
    assert win.hotspot_page.speed.title.get_label() == "Measuring…", win.hotspot_page.speed.title.get_label()
    phone = status["clients"][0]
    now = time.clock_gettime(time.CLOCK_BOOTTIME)
    for i in range(1, 50):
        phone["download_bytes"] = (phone["download_bytes"] or 0) + 1_000_000 * (3 + i * 7 % 11)
        phone["upload_bytes"] = (phone["upload_bytes"] or 0) + 400_000
        win.speeds.add(status, now + 5 * i)
    win.hotspot_page.update(win.data, win.detect)
    pump(0.3)
    speed = win.hotspot_page.speed
    assert "Mbit/s" in speed.title.get_label() and "Peak" in speed.top.get_label(), speed.title.get_label()
    assert not speed.bars.tips[5] and "Mbit/s" in speed.bars.tips[-1], speed.bars.tips  # the newest on the right
    screenshot(win, out / "speed.png")
    assert "now download" in speed.bars.summary, speed.bars.summary  # what a screen reader says
    speed.bars._point_at(speed.bars.get_width() - 1)
    assert speed.bars.bar_at(speed.bars.get_width() - 1) == len(speed.bars.values) - 1

    check_device_speeds(win, status, out)
    check_usage_tab(win, backend, phone["mac"], out)
    # The status can't be read: no speed "now", but the graph is back with the next one that can.
    win.hotspot_page.update(None, None)
    assert not win.hotspot_page.speed_group.get_visible(), "a speed with nothing known"
    win.hotspot_page.update(win.data, None)
    assert win.hotspot_page.speed_group.get_visible()
    win.close()
    pump(0.2)


def check_export(win: TwinfiWindow, backend: FakeBackend, page: UsagePage) -> None:
    """Export asks where to save the CSV file, and says so when it can't be read or written."""
    asked: List[Tuple[str, str]] = []
    save_file = win.save_file

    def ask(name: str, text: str, private: bool = False, saved: Optional[Callable[[str], object]] = None) -> None:
        asked.append((name, text))

    win.save_file = ask  # type: ignore[method-assign]
    page._on_export()
    pump(0.3)
    assert asked == [(f"twinfi-usage-{date.today().isoformat()}.csv", backend.csv)], asked
    backend.csv = None
    page._on_export()
    pump(0.3)
    assert len(asked) == 1 and win.last_toast is not None, asked
    win.save_file = save_file  # type: ignore[method-assign]
    with tempfile.TemporaryDirectory() as folder:
        file = Gio.File.new_for_path(f"{folder}/usage.csv")
        win.write_file(file, "a,b\n")
        assert Path(f"{folder}/usage.csv").read_text() == "a,b\n"
        assert win.last_toast.get_title() == "Saved usage.csv.", win.last_toast.get_title()
        win.write_file(Gio.File.new_for_path(f"{folder}/no/usage.csv"), "a,b\n")
        assert (win.last_toast.get_title() or "").startswith("Could not save"), win.last_toast.get_title()
    win.save_file("usage.csv", "a,b\n")  # the real dialog opens
    pump(0.5)


def check_device_speeds(win: TwinfiWindow, status: Status, out: Path) -> None:
    """Which device uses the connection now, in the Devices list."""
    phone, laptop = status["clients"]
    now = time.clock_gettime(time.CLOCK_BOOTTIME) + 1000
    laptop["download_bytes"], laptop["upload_bytes"] = 0, 0
    win.speeds.add(status, now)
    phone["download_bytes"] = (phone["download_bytes"] or 0) + 12_000_000
    laptop["upload_bytes"] = 500_000
    win.speeds.add(status, now + 5)
    win.clients_page.update(status, None)
    win.show_page("clients")
    rows = win.clients_page.rows
    assert "Using the most now" in badges(rows[phone["mac"]]), badges(rows[phone["mac"]])
    assert "Using the most now" not in badges(rows[laptop["mac"]]), badges(rows[laptop["mac"]])
    assert rows[laptop["mac"]].speed.get_label() == "Now ↓ 0 kbit/s ↑ 800 kbit/s", rows[laptop["mac"]].speed.get_label()
    screenshot(win, out / "device-speeds.png")


def check_shortcuts(app: Adw.Application, out: Path) -> None:
    """Ctrl+1 to 4 go to the tabs, and every shortcut's action is there."""
    win = TwinfiWindow(app, FakeBackend(*SCENARIOS["on"]))
    win.present()
    pump(0.5)
    for shortcut in SHORTCUTS:
        scope, _, action = shortcut.action.partition(".")
        name, _, page = action.partition("::")
        if scope == "win":
            assert win.lookup_action(name) is not None, shortcut
        if page:
            win.activate_action("win.show-page", GLib.Variant("s", page))
            assert win.stack.get_visible_child_name() == page, page
    overlay = win.get_help_overlay()
    assert overlay is not None, "no shortcuts window"
    overlay.present()
    pump(0.5)
    screenshot(overlay, out / "shortcuts.png")
    overlay.close()
    win.close()
    pump(0.2)


def check_bars_drawn(bars: Bars) -> None:
    """The graph really paints its bars (PyGObject < 3.44 can't tell)."""
    if not SCREENSHOTS["enabled"]:
        return
    snapshot = Gtk.Snapshot()
    bars.do_snapshot(snapshot)
    drawn = snapshot.to_node()
    assert drawn is not None, "the bars aren't drawn"
    bounds, size = drawn.get_bounds(), (bars.get_width(), bars.get_height())
    assert bounds.get_height() > 100, f"the bars aren't drawn: {bounds.get_width()}x{bounds.get_height()} of {size}"


def check_usage_tab(win: TwinfiWindow, backend: FakeBackend, phone: str, out: Path) -> None:
    """Totals, the graph, devices and days; new counts change the rows without making them again."""
    backend.history = smoke_history()
    win._usage_read = float("-inf")
    win.refresh()
    pump(0.5)
    win.show_page("usage")
    pump(0.3)
    page = win.usage_page
    assert page.widget.get_visible_child_name() == "usage"
    assert [row.widget.get_title() for row in page.device_rows] == ["pixel-8", "Living room TV"], page.device_rows
    assert len(page.day_rows) == len(backend.history), len(page.day_rows)
    pump(0.5)  # laid out by now
    screenshot(win, out / "usage.png")
    check_bars_drawn(page.chart.bars)
    page.days.set_expanded(True)
    kept = page.day_rows[0].widget
    backend.history = {**backend.history, date.today().isoformat(): {phone: 5_000_000_000}}
    win._usage_read = float("-inf")
    win.refresh()
    pump(0.5)
    assert page.days.get_expanded() and page.day_rows[0].widget is kept, "the rows were made again"
    assert page.day_rows[0].size.get_label() == "5.0 GB", page.day_rows[0].size.get_label()
    check_export(win, backend, page)
    page.update(None, None)  # the status can't be read: the names stay
    assert "Living room TV" in [row.widget.get_title() for row in page.device_rows], "names lost"
    page.failed, win.usage = True, None
    page.update(win.data, None)
    assert page.empty.get_title() == "Usage unavailable", page.empty.get_title()
    win.usage = backend.history
    win.show_page("clients")
    device = open_device(win, phone)
    assert device.used_tiles.values["Last 30 days"].get_label() != "–"


def check_speed_limit(win: TwinfiWindow, backend: FakeBackend, config: StatusConfig) -> None:
    """On the open device page: type a limit, apply it, and remove it."""
    device = win.clients_page.device
    phone = device.mac
    assert device.rate.get_value() == 8 and not device.apply_limit.get_sensitive(), device.rate.get_value()
    device.rate.set_text("12.5")  # typed, without Enter
    win.refresh()
    pump(0.3)
    assert device.rate.get_text() == "12.5" and device.apply_limit.get_sensitive(), device.rate.get_text()
    device.apply_limit.emit("clicked")
    pump(0.5)
    assert backend.ran("clients") == ("clients", "limit", phone, "12500"), backend.commands
    config["client_limits"] = {phone: 12500}  # saved: nothing left to apply
    win.refresh()
    pump(0.3)
    assert not device.apply_limit.get_sensitive() and device.rate.get_value() == 12.5
    device.rate.set_value(0)
    device.apply_limit.emit("clicked")
    pump(0.5)
    assert backend.ran("clients") == ("clients", "unlimit", phone), backend.commands
    press_toast(win, "Undo")
    assert backend.ran("clients") == ("clients", "limit", phone, "12500"), backend.commands


def check_device_page(app: Adw.Application, out: Path) -> None:
    """A device's page: its name and speed limit, a device that leaves, blocking, and the way back."""
    phone, laptop = "aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66"
    status = smoke_status(smoke_hotspot(blocked=()), [client.copy() for client in CLIENTS])
    config = status["config"]
    backend = FakeBackend(status, DETECT_OK)
    backend.history = smoke_history()
    win = TwinfiWindow(app, backend)
    win.present()
    pump(0.8)
    win.show_page("clients")
    pump(0.3)
    device = open_device(win, phone)
    check_speed_limit(win, backend, config)
    check_pause(win, backend, status, out)
    check_device_group(win, backend, status, out)
    check_guest_pass(win, backend, config, out)
    check_ports(win, backend, status, out)
    check_device_sites(win, backend, status, out)

    # It leaves while its name is typed: the page and the text stay.
    device.name.set_text(" Mia's phone ")
    status["clients"] = status["clients"][1:]
    win.refresh()
    pump(0.3)
    assert badge_texts(device.badges)[0] == "Not connected", badge_texts(device.badges)
    assert not device.cap_use.group.get_visible(), "what a device used that has left"
    assert not device.disconnect.get_sensitive(), "can't disconnect what isn't connected"
    device.save_name.emit("clicked")
    pump(0.5)
    assert backend.ran("clients") == ("clients", "name", "--", phone, "Mia's phone"), backend.commands
    config["device_names"] = {phone: "Mia's phone"}
    win.refresh()
    pump(0.3)
    assert device.title.get_label() == "Mia's phone" and not device.save_name.get_sensitive()
    device.back.emit("clicked")

    check_other_device(win, backend, status, laptop, out)
    win.close()
    pump(0.2)


def check_screen_time(win: TwinfiWindow, backend: FakeBackend, status: Status, out: Path) -> None:
    """On the open device page: set a screen time, see how much is used, and remove it."""
    page, device, config = win.clients_page, win.clients_page.device, status["config"]
    tv, client, net = "12:34:56:78:9a:bc", status["clients"][0], device.internet
    assert net.screen_row.get_subtitle() == "How long it has internet each day", net.screen_row.get_subtitle()
    net.screen_time.choose("120m")
    net.screen_time.button.emit("clicked")
    pump(0.5)
    assert backend.ran("clients") == ("clients", "screentime", device.mac, "120m"), backend.commands
    config["client_screen_time"], client["screen_time_seconds"] = {device.mac: 75, tv: 60}, 1800
    win.refresh()
    pump(0.3)
    assert net.screen_row.get_subtitle() == "30 min of 1 h 15 min used today", net.screen_row.get_subtitle()
    screenshot(net.pause_row.get_parent() or device.widget, out / "device-screen-time.png")
    net.screen_time.choose("75m")  # no edit under way
    config["client_screen_time"] = {device.mac: 100, tv: 60}  # with the CLI, meanwhile
    win.refresh()
    pump(0.3)
    assert net.screen_time.chosen() == "100m" and not net.screen_time.button.get_sensitive()
    config["client_screen_time"] = {device.mac: 75, tv: 60}
    win.refresh()
    pump(0.3)
    net.screen_time.choose("off")
    net.screen_time.button.emit("clicked")
    pump(0.5)
    press_toast(win, "Undo")
    assert backend.ran("clients") == ("clients", "screentime", device.mac, "75m"), backend.commands
    assert set(page.screen_times.rows) == {tv}, "that of a connected device shows on its page"
    page.screen_times.buttons[tv].emit("clicked")
    pump(0.5)
    assert backend.ran("clients") == ("clients", "screentime", tv, "off"), backend.commands
    config["client_screen_time"], client["screen_time_seconds"] = None, None


def check_pause(win: TwinfiWindow, backend: FakeBackend, status: Status, out: Path) -> None:
    """Taking the open device's internet now and at set times, and what the list keeps for others."""
    page, device, config = win.clients_page, win.clients_page.device, status["config"]
    tv, client, net = "12:34:56:78:9a:bc", status["clients"][0], device.internet
    assert not net.downtime.get_expanded() and net.set_downtime.get_sensitive(), "a suggestion to set"
    net.pause.emit("clicked")
    pump(0.5)
    assert backend.ran("clients") == ("clients", "pause", device.mac), backend.commands
    net.down_from.set_text("9 pm")
    net.set_downtime.emit("clicked")
    assert win.last_toast is not None and "9 pm" in (win.last_toast.get_title() or ""), win.last_toast
    net.down_from.set_text("21:30")
    net.down_days.set_selected(net.days.index("mon-thu,sun"))
    net.set_downtime.emit("clicked")
    pump(0.5)
    want = ("clients", "downtime", device.mac, "21:30-07:00", "--days", "mon-thu,sun")
    assert backend.ran("clients") == want, backend.commands

    check_screen_time(win, backend, status, out)

    config["paused_macs"], client["paused"] = [device.mac, tv], True
    config["client_downtime"] = {device.mac: "21:30-07:00 mon-thu,sun", tv: "13:00-14:00 tue"}
    win.refresh()
    pump(0.3)
    assert "No internet" in badge_texts(device.badges), badge_texts(device.badges)
    assert net.downtime.get_subtitle() == "No internet 21:30–07:00, Sunday to Thursday"
    assert not net.set_downtime.get_sensitive(), "nothing left to set"
    net.downtime.set_expanded(True)
    pump(0.5)
    screenshot(net.pause_row.get_parent() or device.widget, out / "device-downtime.png")
    net.pause.emit("clicked")
    pump(0.5)
    assert backend.ran("clients") == ("clients", "resume", device.mac), backend.commands
    net.remove_downtime.emit("clicked")
    pump(0.5)
    assert backend.ran("clients") == ("clients", "downtime", device.mac, "off"), backend.commands
    press_toast(win, "Undo")
    assert backend.ran("clients") == want, backend.commands
    assert set(page.paused.rows) == set(page.downtimes.rows) == {tv}, "those of connected devices show in their rows"
    page.paused.buttons[tv].emit("clicked")
    pump(0.5)
    press_toast(win, "Undo")
    assert backend.ran("clients") == ("clients", "pause", tv), backend.commands
    page.downtimes.buttons[tv].emit("clicked")
    pump(0.5)
    press_toast(win, "Undo")
    assert backend.ran("clients") == ("clients", "downtime", tv, "13:00-14:00", "--days", "tue"), backend.commands
    net.downtime.set_expanded(False)
    config["paused_macs"], config["client_downtime"], client["paused"] = None, None, False
    win.refresh()
    pump(0.3)


def check_ports(win: TwinfiWindow, backend: FakeBackend, status: Status, out: Path) -> None:
    """On the open device page: keep its address, forward a port to it, and remove both."""
    page, device, config = win.clients_page, win.clients_page.device, status["config"]
    tv = "12:34:56:78:9a:bc"
    device.fix_address.emit("clicked")
    pump(0.5)
    assert backend.ran("clients") == ("clients", "address", device.mac), backend.commands
    assert not device.add_port.get_sensitive(), "a port to forward, though none is typed"
    device.port_form.set_expanded(True)
    device.port.set_text("80 80")
    device.add_port.emit("clicked")
    assert win.last_toast is not None and "80 80" in (win.last_toast.get_title() or ""), win.last_toast
    device.port.set_text("8080")
    device.to_port.set_text("80")
    device.add_port.emit("clicked")
    pump(0.5)
    assert backend.ran("clients") == ("clients", "forward", device.mac, "8080", "80"), backend.commands
    assert not device.port_form.get_expanded(), "still typing a port that is forwarded"
    config["client_addresses"] = {device.mac: 17, tv: 201}
    config["port_forwards"] = {"8080/tcp": f"{device.mac}/80", "25565/udp": f"{device.mac}/25565", "22/tcp": f"{tv}/22"}
    win.refresh()
    pump(0.3)
    assert device.address_row.get_subtitle() == "Always 192.168.42.17", device.address_row.get_subtitle()
    assert [row.get_title() for row in device.port_rows.values()] == [
        "Port 8080 to its port 80 (TCP)",
        "Port 25565 (UDP)",
    ]
    screenshot(device.ports_group, out / "device-ports.png")
    device.port_buttons["25565/udp"].emit("clicked")
    pump(0.5)
    assert backend.ran("clients") == ("clients", "unforward", "25565", "--udp"), backend.commands
    assert set(page.addresses.rows) == {tv}, "that of a connected device shows on its page"
    page.addresses.buttons[tv].emit("clicked")
    pump(0.5)
    assert backend.ran("clients") == ("clients", "address", tv, "off"), backend.commands
    assert status["hotspot"] is not None
    status["hotspot"]["subnet"] = None  # NetworkManager's: it can't
    win.refresh()
    pump(0.3)
    assert not device.ports_group.get_visible(), "ports offered on a hotspot that can't forward them"
    status["hotspot"]["subnet"] = "192.168.42.0/24"
    config["client_addresses"], config["port_forwards"] = None, None
    win.refresh()
    pump(0.3)


def check_device_sites(win: TwinfiWindow, backend: FakeBackend, status: Status, out: Path) -> None:
    """On the open device page: block an app for the device alone, and unblock it."""
    device = win.clients_page.device
    device.sites.choice.set_selected(device.sites.options.index("tiktok"))
    device.sites.add.emit("clicked")
    pump(0.5)
    assert backend.ran("sites") == ("sites", "block", "tiktok", "--device", device.mac), backend.commands
    status["config"]["client_blocked_sites"] = {device.mac: ["tiktok"]}
    win.refresh()
    pump(0.3)
    assert list(device.sites.rows) == ["tiktok"] and "tiktok" not in device.sites.options.values
    screenshot(device.sites.group, out / "device-sites.png")
    device.sites.buttons["tiktok"].emit("clicked")
    pump(0.5)
    assert backend.ran("sites") == ("sites", "unblock", "tiktok", "--device", device.mac), backend.commands
    # Of a device that isn't connected, in the list.
    tv, config = "12:34:56:78:9a:bc", status["config"]
    config["client_blocked_sites"] = {tv: ["tiktok", "a.com"]}
    win.refresh()
    pump(0.3)
    assert not device.sites.rows, list(device.sites.rows)
    page = win.clients_page
    assert "TikTok, a.com" in (page.sites.rows[tv].get_subtitle() or ""), page.sites.rows[tv].get_subtitle()
    page.sites.buttons[tv].emit("clicked")
    pump(0.5)
    assert backend.ran("sites") == ("sites", "unblock", "all", "--device", tv), backend.commands
    press_toast(win, "Undo")
    assert backend.ran("sites") == ("sites", "block", "tiktok", "a.com", "--device", tv), backend.commands
    config["client_blocked_sites"] = None
    win.refresh()
    pump(0.3)


def check_guest_pass(win: TwinfiWindow, backend: FakeBackend, config: StatusConfig, out: Path) -> None:
    """On the open device page: give a guest pass, then call it off; and one of a device not connected."""
    page, device, tv = win.clients_page, win.clients_page.device, "12:34:56:78:9a:bc"
    assert device.guest.get_label() == "Give Pass", device.guest.get_label()
    device.length.set_selected(3)
    device.guest.emit("clicked")
    pump(0.5)
    assert backend.ran("clients") == ("clients", "guest", device.mac, "1d"), backend.commands
    ends = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    blocked = "de:ad:be:ef:00:01"  # since its pass was given: no guest any more
    assert win.data is not None and win.data["hotspot"] is not None
    hotspot = win.data["hotspot"]
    hotspot["blocked"] = [blocked]
    config["guest_passes"] = {device.mac: ends, tv: ends, blocked: ends}
    win.refresh()
    pump(0.3)
    assert badge_texts(device.badges)[-1].startswith("Guest until "), badge_texts(device.badges)
    assert (device.guest_row.get_subtitle() or "").startswith("Blocked after "), device.guest_row.get_subtitle()
    screenshot(device.guest_row.get_parent() or device.widget, out / "device-guest.png")
    hotspot["method"] = "p2p"  # every method can block devices, so end a pass
    win.refresh()
    pump(0.3)
    assert device.guest.get_sensitive() and device.block.get_sensitive()
    hotspot["method"] = "hostapd"
    device.guest.emit("clicked")
    pump(0.5)
    assert backend.ran("clients") == ("clients", "guest", device.mac, "off"), backend.commands
    assert set(page.passes.rows) == {tv}, page.passes.rows  # the connected device's is in its row
    hotspot["blocked"] = []
    config["guest_passes"] = None
    page.passes.buttons[tv].emit("clicked")
    pump(0.5)
    assert backend.ran("clients") == ("clients", "guest", tv, "off"), backend.commands


def check_other_device(win: TwinfiWindow, backend: FakeBackend, status: Status, laptop: str, out: Path) -> None:
    """After one device's page, another's; then it's blocked, and the hotspot stopped."""
    # It shows its own values, not what was typed for the last one. This one used up its cap.
    device = open_device(win, laptop)
    assert device.name.get_text() == "" and device.rate.get_value() == 0, device.name.get_text()
    assert device.length.get_selected() == 1, "the last device's guest pass length"
    assert device.cap_use.bar.get_fraction() == 1 and device.cap_use.bar.has_css_class("full"), (
        device.cap_use.bar.get_fraction()
    )
    screenshot(win, out / "device-capped.png")
    # Blocked while another device's page is open by then: that page stays.
    device.block.emit("clicked")
    device.back.emit("clicked")
    other = smoke_status(smoke_hotspot(blocked=()), CLIENTS)["clients"][0]
    status["clients"].insert(0, other)
    assert win.data is not None
    win.data["clients"] = status["clients"]
    win.clients_page.update(win.data, None)
    win.clients_page.open_device(other["mac"])
    pump(0.5)
    assert win.clients_page.widget.get_visible_child_name() == "device", "closed another device's page"
    device.back.emit("clicked")
    open_device(win, laptop)
    device.block.emit("clicked")
    pump(0.5)
    assert backend.ran("clients") == ("clients", "disconnect", laptop, "--block"), backend.commands
    screenshot(win, out / "undo.png")
    press_toast(win, "Undo")
    assert backend.ran("clients") == ("clients", "unblock", laptop), backend.commands
    assert win.clients_page.widget.get_visible_child_name() == "list", "still on a blocked device's page"
    open_device(win, laptop)
    status["hotspot"], status["clients"] = None, []
    win.refresh()
    pump(0.5)
    assert win.clients_page.widget.get_visible_child_name() != "device", "a device's page with the hotspot off"


def check_saved_caps(win: TwinfiWindow, backend: FakeBackend, mac: str, status: Status, out: Path) -> None:
    """The caps of devices that aren't connected (``mac``: one that is), with the hotspot on and off."""
    page, tv = win.clients_page, "12:34:56:78:9a:bc"
    assert set(page.caps.rows) == {tv}, page.caps.rows
    assert page.caps.rows[tv].get_subtitle() == f"{tv} · No data cap", page.caps.rows[tv].get_subtitle()
    screenshot(win, out / "devices-caps.png")
    page.caps.buttons[tv].emit("clicked")
    pump(0.5)
    assert backend.ran("clients") == ("clients", "uncap", tv), backend.commands
    press_toast(win, "Undo")
    assert backend.ran("clients") == ("clients", "cap", tv, "off"), backend.commands

    # The running hotspot's profile isn't the active one: its caps aren't known, so none are shown.
    assert status["hotspot"] is not None
    status["hotspot"]["profile"] = "travel"
    win.refresh()
    pump(0.5)
    laptop = page.rows["11:22:33:44:55:66"].usage.get_label()
    assert "11:22:33:44:55:66" in laptop, laptop  # no name: its address
    assert not page.caps.rows, page.caps.rows
    assert badges(page.rows[mac]) == ["8 Mbit/s limit"], badges(page.rows[mac])
    device = open_device(win, mac)
    assert not device.cap_row.get_visible(), "a cap offered that may be another one"
    device.back.emit("clicked")

    # Off, with nothing else saved: the caps can still be removed.
    status["hotspot"], status["clients"] = None, []
    status["config"]["client_limits"] = None
    win.refresh()
    pump(0.5)
    assert set(page.caps.rows) == {mac, tv}, page.caps.rows
    assert page.widget.get_visible_child_name() == "list"


def check_schedule(app: Adw.Application, out: Path) -> None:
    """The Schedule group shows what is set, checks the times, and sets and removes a schedule."""
    status = smoke_status(None)
    backend = FakeBackend(status, DETECT_OK)
    win = TwinfiWindow(app, backend)
    win.present()
    pump(0.8)
    win.show_page("settings")
    page = win.settings_page
    page.open("schedule")
    assert page.schedule_row.get_title() == "No schedule", page.schedule_row.get_title()
    assert not page.schedule_remove.get_visible(), "Remove shown without a schedule"
    # Setting one can stop a running hotspot there and then: it says so beforehand.
    assert "Applies at once" in (page.schedule.get_description() or ""), page.schedule.get_description()
    page.schedule_on.set_text("8 am")
    page._on_set_schedule()
    pump(0.3)
    assert not backend.ran("schedule"), "set a schedule with a bad time"
    page.schedule_on.set_text("22:00")
    page.schedule_off.set_text("6:00")
    page.schedule_days.set_selected(page._schedule_days.index("mon-fri"))
    # Saving the network settings keeps what is typed here, and a refresh too.
    page._on_save("network")
    pump(0.5)
    assert page.schedule_on.get_text() == "22:00", page.schedule_on.get_text()
    page._on_set_schedule()
    pump(0.5)
    assert backend.ran("schedule") == ("schedule", "22:00-06:00", "--days", "mon-fri"), backend.commands

    # Days set with the CLI, which the app doesn't offer.
    status["schedule"] = {"on": "07:30", "off": "18:00", "days": "mon,wed-fri"}
    page._forget_synced(SCHEDULE_KEYS)
    win.refresh()
    pump(0.5)
    assert page.schedule_row.get_title() == "On 07:30–18:00, Mon, Wed–Fri", page.schedule_row.get_title()
    assert page.schedule_on.get_text() == "07:30", page.schedule_on.get_text()
    assert page._schedule_days.at(page.schedule_days.get_selected()).value == "mon,wed-fri", page._schedule_days.values
    screenshot(win, out / "settings-schedule.png")
    page.schedule_off.set_text("19:00")  # being typed: a refresh leaves it
    win.refresh()
    pump(0.5)
    assert page.schedule_off.get_text() == "19:00", page.schedule_off.get_text()
    page.schedule_remove.emit("clicked")
    pump(0.5)
    assert backend.ran("schedule") == ("schedule", "off"), backend.commands

    status["autostart"] = documents.autostart("openrc", enabled=False)
    win.refresh()
    pump(0.5)
    assert not page.schedule.get_sensitive(), "a schedule offered without systemd"
    win.close()
    pump(0.2)


def check_no_password(app: Adw.Application, out: Path) -> None:
    """The switch for everyday actions without a password: it says so to the CLI, and shows what is so."""
    status = smoke_status(None)
    backend = FakeBackend(status, DETECT_OK)
    win = TwinfiWindow(app, backend)
    win.present()
    pump(0.8)
    win.show_page("settings")
    page = win.settings_page
    page.open("startup")
    page.no_password.set_active(True)
    pump(0.5)
    assert backend.ran("no-password") == ("no-password", "on"), backend.commands
    status["without_asking"] = True
    count = len(backend.commands)
    win.refresh()
    pump(0.5)
    assert page.no_password.get_active() and len(backend.commands) == count, backend.commands
    screenshot(win, out / "settings-no-password.png")
    page.no_password.set_active(False)
    pump(0.5)
    assert backend.ran("no-password") == ("no-password", "off"), backend.commands
    win.close()
    pump(0.2)


def check_update(app: Adw.Application, out: Path) -> None:
    """twinfi was updated: the open window offers a restart, a hidden one restarts, neither while something runs."""
    restarts: List[bool] = []

    def restart(hidden: bool) -> bool:
        restarts.append(hidden)
        return True

    backend = FakeBackend(smoke_status(None), DETECT_OK)
    win = TwinfiWindow(app, backend, restart)
    win.present()
    pump(0.8)
    assert not win.update_notice.widget.get_reveal_child(), "an update offered without one"
    backend.updated_to = "99.0"
    win.refresh()
    pump(0.8)
    assert win.update_notice.widget.get_reveal_child() and not restarts, restarts
    assert "99.0" in win.update_notice.text.get_text(), win.update_notice.text.get_text()
    screenshot(win, out / "updated.png")

    backend.goes_on.clear()
    win.run_privileged(None, lambda: (backend.goes_on.wait(5), Result(True, ""))[1])
    win.update_notice.button.emit("clicked")
    pump(0.3)
    assert not restarts and not win.update_notice.button.get_sensitive(), "restarted while something runs"
    backend.goes_on.set()
    pump(0.8)
    assert restarts == [False], restarts
    win.close()

    win = TwinfiWindow(app, backend, restart)  # never shown: in the tray
    pump(0.8)
    assert restarts == [False, True], restarts
    win.close()

    win = TwinfiWindow(app, backend, lambda _hidden: False)  # nothing to start is found
    pump(0.8)
    assert not win.update_notice.button.get_visible() and "Quit" in win.update_notice.text.get_text()
    win.close()
    pump(0.2)


def check_save_offered(page: SettingsPage) -> None:
    """Save lights up with a change on its own page only, and goes out when it's undone."""
    network, radio = page.save_buttons["network"], page.save_buttons["radio"]
    assert not network.get_sensitive(), "Save offered with nothing changed"
    page.ssid.set_text("Other")
    assert network.get_sensitive() and not radio.get_sensitive(), "Save not offered after a change, or elsewhere too"
    assert page.part_rows["network"].get_subtitle() == "Changes not saved", page.part_rows["network"].get_subtitle()
    page.ssid.set_text(SSID)
    assert not network.get_sensitive(), "Save still offered after undoing the change"


def check_setting_pages(win: TwinfiWindow, page: SettingsPage, out: Path) -> None:
    """Every page opens from the list and leads back to it."""
    win.show_page("settings")
    pump(0.3)
    for name, row in page.part_rows.items():
        row.emit("activated")
        pump(0.3)
        assert page.widget.get_visible_child_name() == name, page.widget.get_visible_child_name()
        needed = page.pages[name].measure(Gtk.Orientation.HORIZONTAL, -1)[0]
        assert needed <= 360, f"{name} needs {needed}px"
        screenshot(win, out / f"settings-{name}.png")
        find(page.pages[name], Gtk.Button).emit("clicked")
        assert page.widget.get_visible_child_name() == "list", page.widget.get_visible_child_name()
    check_sites(win, page, out)
    check_people(win, page, out)
    check_guest_network(win, page, out)
    check_phones(win, page, out)
    check_vpn(win, page, out)
    check_vpn_files(win, page, out)
    check_backup(win, page, out)
    check_groups(win, page, out)


def check_groups(win: TwinfiWindow, page: SettingsPage, out: Path) -> None:
    """Making a group, choosing its devices and limits, and deleting it; and a device's own page."""
    backend, shown, data = win.backend, page.device_groups, win.data
    assert isinstance(backend, FakeBackend) and data is not None
    config, tv = data["config"], "12:34:56:78:9a:bc"
    page.open("groups")
    assert not shown.choice.get_visible() and not shown.devices.get_visible() and not shown.create.get_sensitive()
    shown.new_name.set_text(" Kids ")
    shown.create.emit("clicked")
    pump(0.5)
    assert backend.ran("groups") == ("groups", "add", "--", "Kids"), backend.commands
    assert not shown.new_name.get_text(), "the name stays typed once created"
    config["device_names"] = {tv: "Mia & Bo's TV", "12:34:56:78:9a:bd": "Tablet"}
    config["device_groups"] = {"Guests": groups.new(), "Kids": {**groups.new(), "devices": [tv]}}
    win.refresh()
    pump(0.3)
    assert shown.name == "Kids" and shown.choice.get_selected() == 1, "the new group isn't shown"
    assert list(shown.rows) == [tv] and "Tablet" in shown.newcomers.labels, shown.newcomers.labels
    shown.newcomer.set_selected(shown.newcomers.index("12:34:56:78:9a:bd"))
    shown.add.emit("clicked")
    pump(0.5)
    assert backend.ran("groups") == ("groups", "add", "--", "Kids", "12:34:56:78:9a:bd"), backend.commands
    shown.removes[tv].emit("clicked")
    pump(0.5)
    assert backend.ran("groups") == ("groups", "remove", "--", "Kids", tv), backend.commands
    press_toast(win, "Undo")
    assert backend.ran("groups") == ("groups", "add", "--", "Kids", tv), backend.commands

    check_group_limits(win, page, out)

    shown.choice.set_selected(0)
    assert shown.name == "Guests" and not shown.rows and not shown.sites.rows, shown.name
    shown.delete.emit("clicked")
    shown.choice.set_selected(1)
    shown.delete.emit("clicked")
    pump(0.3)
    assert backend.ran("groups", "remove") == ("groups", "remove", "--", "Kids", tv), "deleted by one click"
    shown.delete.emit("clicked")
    pump(0.5)
    assert backend.ran("groups") == ("groups", "remove", "--", "Kids"), backend.commands
    config["device_groups"], config["device_names"] = None, {}
    win.refresh()
    pump(0.3)
    assert not shown.devices.get_visible()


def check_group_limits(win: TwinfiWindow, page: SettingsPage, out: Path) -> None:
    backend, shown, data = win.backend, page.device_groups, win.data
    assert isinstance(backend, FakeBackend) and data is not None and data["config"]["device_groups"]
    shown.internet.pause.emit("clicked")
    pump(0.5)
    assert backend.ran("groups") == ("groups", "pause", "--", "Kids"), backend.commands
    shown.internet.screen_time.choose("120m")
    shown.internet.screen_time.button.emit("clicked")
    pump(0.5)
    assert backend.ran("groups") == ("groups", "screentime", "--", "Kids", "120m"), backend.commands
    shown.internet.set_downtime.emit("clicked")
    pump(0.5)
    assert backend.ran("groups") == ("groups", "downtime", "--", "Kids", "21:00-07:00", "daily"), backend.commands
    shown.sites.choice.set_selected(shown.sites.options.index("tiktok"))
    shown.sites.add.emit("clicked")
    pump(0.5)
    assert backend.ran("groups") == ("groups", "block", "--", "Kids", "tiktok"), backend.commands
    kids: DeviceGroup = {
        "devices": data["config"]["device_groups"]["Kids"]["devices"],
        "paused": True,
        "screen_time": 120,
        "downtime": "21:00-07:00 daily",
        "blocked_sites": ["tiktok"],
    }
    data["config"]["device_groups"]["Kids"] = kids
    win.refresh()
    pump(0.3)
    assert shown.internet.pause.get_label() == "Resume" and list(shown.sites.rows) == ["tiktok"]
    assert shown.internet.screen_row.get_subtitle() == "2 h a day for each device"
    screenshot(win, out / "groups.png")
    shown.sites.buttons["tiktok"].emit("clicked")
    pump(0.5)
    assert backend.ran("groups") == ("groups", "unblock", "--", "Kids", "tiktok"), backend.commands
    shown.internet.remove_downtime.emit("clicked")
    pump(0.5)
    press_toast(win, "Undo")
    assert backend.ran("groups") == ("groups", "downtime", "--", "Kids", "21:00-07:00", "daily"), backend.commands


def check_device_group(win: TwinfiWindow, backend: FakeBackend, status: Status, out: Path) -> None:
    """On the open device page: its group, whose limits show, and leaving it."""
    device, config, client = win.clients_page.device, status["config"], status["clients"][0]
    assert not device.group_row.get_visible(), "offers a group though there is none"
    config["device_groups"] = {"Mia & Bo": groups.new()}
    win.refresh()
    pump(0.3)
    device.group.choose("Mia & Bo")
    device.group.button.emit("clicked")
    pump(0.5)
    assert backend.ran("groups") == ("groups", "add", "--", "Mia & Bo", device.mac), backend.commands
    config["device_groups"] = {
        "Mia & Bo": {**groups.new(), "devices": [device.mac], "screen_time": 60, "paused": True},
    }
    client["screen_time_seconds"], client["paused"] = 600, True
    win.refresh()
    pump(0.3)
    text = device.internet.screen_row.get_subtitle()
    want = "10 min of 1 h used today (group Mia & Bo)"
    assert text in (want, compat.esc(want)), text  # some libadwaita versions give it without the markup
    assert "is paused: no internet" in (device.internet.pause_row.get_subtitle() or "")
    screenshot(win, out / "device-group.png")
    device.group.choose("")
    device.group.button.emit("clicked")
    pump(0.5)
    assert backend.ran("groups") == ("groups", "remove", "--", "Mia & Bo", device.mac), backend.commands
    press_toast(win, "Undo")
    assert backend.ran("groups") == ("groups", "add", "--", "Mia & Bo", device.mac), backend.commands
    config["device_groups"], client["screen_time_seconds"], client["paused"] = None, None, False
    win.refresh()
    pump(0.3)


def check_backup(win: TwinfiWindow, page: SettingsPage, out: Path) -> None:
    """Saving the settings to a file only the user can read, and putting them back."""
    backend, backup = win.backend, page.backup
    assert isinstance(backend, FakeBackend)
    page.open("backup")
    pump(0.3)
    screenshot(win, out / "backup.png")
    asked: List[str] = []
    with tempfile.TemporaryDirectory() as folder:
        file = Gio.File.new_for_path(f"{folder}/mine.json")

        def save(_parent: Gtk.Window, name: str, chosen: Callable[[Gio.File], object]) -> None:
            asked.append(name)
            chosen(file)

        with (
            mock.patch("twinfi_gui.window.ask_where_to_save", side_effect=save),
            mock.patch("twinfi_gui.window.ask_what_to_open", side_effect=lambda _parent, chosen: chosen(file)),
        ):
            press(backup.save)
            pump(0.5)
            assert backend.ran("backup") == ("backup", "-"), backend.commands
            assert asked and asked[0].startswith("twinfi-backup-"), asked
            saved = Path(f"{folder}/mine.json")
            assert saved.read_text() == "the backup" and saved.stat().st_mode & 0o777 == 0o600, oct(
                saved.stat().st_mode
            )
            press(backup.restore)
            pump(0.5)
            assert backend.ran("restore") == ("restore", "-"), backend.commands
            commands = len(backend.commands)
            saved.write_bytes(b"\xff\xfe")
            press(backup.restore)
            saved.unlink()
            press(backup.restore)
            pump(0.3)
            assert len(backend.commands) == commands, "restores what can't be read"
    page.show_list()


def press(button: Gtk.Widget) -> None:
    """Choose what compat.button_row gave: a button, or since libadwaita 1.6 a whole row."""
    button.emit("clicked" if isinstance(button, Gtk.Button) else "activated")


def check_phones(win: TwinfiWindow, page: SettingsPage, out: Path) -> None:
    """Letting a phone control the hotspot, showing it the address, and taking that back."""
    backend, phones = win.backend, page.phones
    assert isinstance(backend, FakeBackend)
    page.open("phone")
    pump(0.3)
    assert not phones.row.get_visible() and not phones.code_row.get_visible(), "nothing to turn on yet"
    shown: List[PhoneJson] = []
    with mock.patch.object(win, "show_phone_page", side_effect=shown.append):
        assert not phones.add.get_sensitive(), "allows a device no one chose"
        phones.choice.set_selected(1)
        chosen = phones.options.at(1).value if phones.options else ""
        joined = documents.client("00:00:00:00:00:09", hostname="aaa")
        assert win.data is not None
        win.data["clients"].insert(0, joined)
        win.refresh()
        pump(0.3)
        press(phones.add)
        pump(0.5)
        ran = list(backend.ran("phone") or ())
        assert ran[:4] == ["phone", "on", "--json", "--"], backend.commands
        mac = ran[4]
        assert mac == chosen, "another device joined, and that one was allowed"
        win.data["clients"].remove(joined)
        assert phones.switch.get_active() and list(phones.rows) == [mac], phones.rows
        screenshot(win, out / "phone.png")
        press(phones.code)
        pump(0.3)
        press(phones.password)
        pump(0.5)
    assert [bool(each["password"]) for each in shown] == [True, False, True], shown
    dialog = PhoneDialog(win, shown[0])
    dialog.present()
    pump(0.6)
    screenshot(win, out / "phone-code.png")
    dialog.dialog.close()
    pump(0.3)
    phones.switch.set_active(False)
    pump(0.5)
    assert backend.ran("phone") == ("phone", "off") and not phones.switch.get_active(), backend.commands
    phones.switch.set_active(True)
    pump(0.5)
    press(phones.rows[mac][1])
    pump(0.5)
    assert backend.ran("phone") == ("phone", "remove", mac) and not phones.rows, backend.commands
    backend.phone = {**backend.phone, "on": True, "devices": [mac], "problem": "Another program uses port 8443."}
    win.refresh()  # while the page is open, it follows by itself
    pump(0.3)
    assert phones.note.get_visible() and "8443" in (phones.note.get_subtitle() or "")
    page.show_list()


def check_guest_network(win: TwinfiWindow, page: SettingsPage, out: Path) -> None:
    """Turning the guest network on, changing it, showing its code, and turning it off."""
    backend, guest, data = win.backend, page.guest, win.data
    assert isinstance(backend, FakeBackend) and data is not None
    page.open("guest")
    assert not guest.switch.get_active() and not guest.save_row.get_visible() and not guest.note.get_visible()
    before, shown = data["hotspot"], []
    with mock.patch.object(win, "show_join", side_effect=lambda join, title, note: shown.append(title)):
        guest.name.set_text("Visitors")
        guest.switch.set_active(True)
        pump(0.5)
        assert backend.ran("guest") == ("guest", "on", "--json", "--", "Visitors"), backend.commands
        hotspot = data["hotspot"] = smoke_hotspot()
        data["config"]["guest_ssid"] = "Visitors & friends"
        hotspot["guest"] = {"interface": "w_gu", "ssid": "V", "subnet": "10.42.42.0/24", "gateway": "10.42.42.1"}
        data["clients"].append(documents.client("aa:bb:cc:dd:ee:02", hostname="visitor", guest=True))
        commands = len(backend.commands)
        win.refresh()
        pump(0.3)
        assert len(backend.commands) == commands, "showing the state runs a command"
        assert guest.switch.get_active() and "1 device" in (guest.row.get_subtitle() or ""), guest.row.get_subtitle()
        assert guest.name.get_text() == "Visitors & friends" and not guest.save.get_sensitive()
        screenshot(win, out / "guest-network.png")
        guest.password.set_text("new password")
        press(guest.save)
        pump(0.5)
        ran = backend.ran("guest")
        assert ran == ("guest", "on", "--json", "--password-stdin", "--", "Visitors & friends"), ran
        assert not guest.password.get_text(), "the password stays typed once saved"
        press(guest.code)
        pump(0.5)
        assert backend.ran("guest") == ("guest", "show", "--json"), backend.commands
    assert shown == ["For guests"] * 3, shown
    guest.switch.set_active(False)
    pump(0.5)
    assert backend.ran("guest") == ("guest", "off"), backend.commands
    hotspot["guest"] = None
    win.refresh()
    pump(0.3)
    assert guest.note.get_visible() and "Restart" in (guest.note.get_subtitle() or "")
    data["hotspot"], data["config"]["guest_ssid"] = before, None
    data["clients"].pop()
    win.refresh()
    pump(0.3)
    page.show_list()


def check_vpn_files(win: TwinfiWindow, page: SettingsPage, out: Path) -> None:
    """Adding a VPN from its file, one that is refused, and connecting and deleting those added."""
    backend, vpn, data = win.backend, page.vpn, win.data
    assert isinstance(backend, FakeBackend) and data is not None
    page.open("vpn")
    certificate = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
    shown: List[vpnfile.VpnFileDialog] = []
    refused: List[str] = []

    class Asked(vpnfile.VpnFileDialog):
        def present(self) -> None:
            shown.append(self)
            super().present()

    class Refused(vpnfile.RefusedDialog):
        def __init__(self, parent: Gtk.Window, exc: UsageError) -> None:
            refused.append(exc.message)
            super().__init__(parent, exc)

        def present(self) -> None:
            super().present()
            draw(win)
            screenshot(win, out / "vpn-file-refused.png")
            self.dialog.close()
            draw(win)
            assert not self.dialog.widget.get_mapped(), "the dialog doesn't close"

    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "Home VPN.ovpn"

        def choose(text: str) -> None:
            path.write_text(text)
            file = Gio.File.new_for_path(str(path))
            with (
                mock.patch("twinfi_gui.window.ask_what_to_open", side_effect=lambda _parent, chosen: chosen(file)),
                mock.patch.object(vpnfile, "VpnFileDialog", Asked),
                mock.patch.object(vpnfile, "RefusedDialog", Refused),
            ):
                press(vpn.add_file)
                pump(0.5)

        choose("client\nremote h\nup /tmp/x.sh\n")
        choose("client\nremote h\nca missing.crt\n")
        choose("x" * (LARGEST + 1))
        assert "runs a command" in refused[0] and "missing.crt" in refused[1] and not shown, refused
        assert "too large" in refused[2], refused
        (Path(folder) / "ca.crt").write_text(certificate)
        choose("client\nremote vpn.example.com 1194\nauth-user-pass\nca ca.crt\nroute-nopull\n")
    check_vpn_login(win, vpn, shown[0], out)
    check_vpn_rows(win, vpn, data, out)
    page.show_list()


def check_vpn_login(win: TwinfiWindow, vpn: VpnPage, asked: vpnfile.VpnFileDialog, out: Path) -> None:
    """The dialog that asks for the name and the login: a wrong one can be typed again."""
    backend, data = win.backend, win.data
    assert isinstance(backend, FakeBackend) and data is not None
    assert asked.user is not None and asked.password is not None and asked.passphrase is None
    assert asked.name.get_text() == "Home-VPN" and not asked.button.get_sensitive(), "can be added without a login"
    asked.user.set_text("robin")
    asked.password.set_text("secret")
    asked.name.set_text("a b")
    assert asked.wrong.get_visible() and not asked.button.get_sensitive(), "takes a name no VPN can have"
    asked.name.set_text("home")
    asked.password.set_text("two\nlines")
    assert asked.wrong.get_visible() and not asked.button.get_sensitive(), "takes a password of two lines"
    asked.password.set_text("secret\n")  # pasted with its line's end
    assert not asked.wrong.get_visible() and asked.button.get_sensitive()
    draw(win)
    screenshot(win, out / "vpn-file.png")
    backend.fail_vpn, backend.log = "The VPN refused the login.", VPN_LOG
    backend.goes_on.clear()
    asked.button.emit("clicked")
    until(lambda: "signing in…" in (asked.button.get_label() or ""), "it doesn't say how far it is")
    asked.log_shown.set_expanded(True)
    pump(0.5)
    screenshot(win, out / "vpn-file-connecting.png")
    backend.goes_on.set()
    until(asked.button.get_sensitive, "it can't be tried again")
    assert asked.log.said().endswith("refused the login."), asked.log.said()
    assert "refused" in asked.wrong.get_label() and not asked.dialog.closed and asked.button.get_sensitive()
    screenshot(win, out / "vpn-file-wrong.png")
    backend.fail_vpn = ""
    data["vpns"] = [{"name": "home", "kind": "tun", "up": True, "imported": True, "wanted": True, "connecting": False}]
    asked.button.emit("clicked")
    draw(win)
    assert asked.dialog.closed and backend.ran("vpn") == ("vpn", "import", "-", "--log", "--name", "home"), (
        backend.commands
    )
    given = backend.given[-1] or ""
    assert "robin\nsecret" in given and "MIIB" in given and "ca.crt" not in given, given
    assert not any("secret" in each for command in backend.commands for each in command)
    assert vpn.options.at(vpn.choice.get_selected()).value == "home", "the VPN just added isn't picked"
    press_toast(win, "Undo")
    assert backend.ran("vpn") == ("vpn", "delete", "home"), backend.commands


def check_vpn_rows(win: TwinfiWindow, vpn: VpnPage, data: Status, out: Path) -> None:
    backend = win.backend
    assert isinstance(backend, FakeBackend)
    data["vpns"] = [
        {"name": "home", "kind": "tun", "up": True, "imported": True, "wanted": True, "connecting": False},
        {"name": "work", "kind": "wireguard", "up": False, "imported": True, "wanted": False, "connecting": False},
        {"name": "far", "kind": "openvpn", "up": False, "imported": True, "wanted": True, "connecting": False},
        {"name": "tun0", "kind": "tun", "up": False, "imported": False, "wanted": False, "connecting": False},
    ]
    win.refresh()
    pump(0.3)
    assert list(vpn.file_rows) == ["home", "work", "far"], vpn.file_rows
    assert [row.stop.get_visible() for row in vpn.file_rows.values()] == [False, False, True]
    vpn.file_rows["work"].switch.grab_focus()
    pump(0.5)
    screenshot(win, out / "vpn-files.png")
    vpn.file_rows["home"].switch.emit("clicked")
    pump(0.5)
    assert backend.ran("vpn") == ("vpn", "disconnect", "home"), backend.commands
    check_vpn_connecting(win, vpn, out)
    check_vpn_cancel(win, vpn, data)
    vpn.file_rows["far"].stop.emit("clicked")
    pump(0.5)
    assert backend.ran("vpn") == ("vpn", "disconnect", "far"), backend.commands
    vpn.file_rows["work"].delete.emit("clicked")
    assert backend.ran("vpn") == ("vpn", "disconnect", "far"), "deleted by one click"
    vpn.file_rows["work"].delete.emit("clicked")
    pump(0.5)
    assert backend.ran("vpn") == ("vpn", "delete", "work"), backend.commands
    data["vpns"] = []
    win.refresh()
    pump(0.3)
    assert not vpn.file_rows


VPN_LOG = [
    "Connecting the VPN work…",
    VPN_STEP + "Getting ready",
    VPN_STEP + "Reaching the server",
    "10:02:11 OpenVPN 2.6.14 x86_64-pc-linux-gnu [SSL (OpenSSL)] [LZO] [LZ4] [EPOLL] [MH/PKTINFO] [AEAD]",
    "10:02:11 TCP/UDP: Preserving recently used remote address: [AF_INET]198.51.100.7:1194",
    "10:02:11 UDPv4 link remote: [AF_INET]198.51.100.7:1194",
    "10:02:12 TLS: Initial packet from [AF_INET]198.51.100.7:1194, sid=5c1d2a90 7be0113f",
    VPN_STEP + "The server answered, signing in",
    "10:02:12 VERIFY OK: depth=1, CN=Example VPN CA",
    "10:02:12 VERIFY OK: depth=0, CN=vpn.example.com",
]


def shown_buttons(row: FileRow) -> Tuple[bool, ...]:
    return tuple(each.get_visible() for each in (row.log, row.cancel, row.stop, row.switch, row.delete))


def check_vpn_connecting(win: TwinfiWindow, vpn: VpnPage, out: Path) -> None:
    """While a VPN is connected, its row says how far it is, shows the log, and can cancel it."""
    backend, row = win.backend, vpn.file_rows["work"]
    assert isinstance(backend, FakeBackend)

    logs: List[logview.LogDialog] = []

    class Shown(logview.LogDialog):
        def present(self) -> None:
            logs.append(self)
            super().present()

    backend.log = VPN_LOG
    backend.goes_on.clear()
    row.switch.emit("clicked")
    pump(0.1)
    assert shown_buttons(row) == (True, True, False, False, False), shown_buttons(row)
    until(lambda: "signing in… 0 s" in (row.row.get_subtitle() or ""), "the step isn't shown")
    assert backend.ran("vpn") == ("vpn", "connect", "--log", "work"), backend.commands
    until(lambda: "signing in… 1 s" in (row.row.get_subtitle() or ""), "the seconds don't pass")
    win.refresh()  # a status that comes meanwhile doesn't hide it
    pump(0.3)
    assert shown_buttons(row) == (True, True, False, False, False), shown_buttons(row)
    vpn.file_rows["home"].switch.emit("clicked")  # others don't wait for it
    until(lambda: backend.ran("vpn") == ("vpn", "disconnect", "home"), "another action waits for the VPN")
    screenshot(win, out / "vpn-connecting.png")

    with mock.patch("twinfi_gui.window.LogDialog", Shown):
        row.log.emit("clicked")
    pump(0.6)
    place = logs[0].log.widget.get_vadjustment()
    until(lambda: place.get_value() + place.get_page_size() >= place.get_upper() - 1, "it doesn't show the newest")
    draw(win)
    assert "VERIFY OK: depth=0" in logs[0].log.said(), logs[0].log.said()
    screenshot(win, out / "vpn-log.png")
    backend.fail_vpn = "The VPN server didn't answer."
    data = win.data
    assert data is not None
    work = next(each for each in data["vpns"] if each["name"] == "work")
    work["wanted"] = True
    backend.goes_on.set()
    until(lambda: row.switch.get_visible(), "it doesn't say that it failed")
    assert logs[0].log.said().endswith("didn't answer.") and not logs[0].dialog.closed, "the log is gone"
    logs[0].dialog.close()
    pump(0.6)
    assert shown_buttons(row) == (True, False, True, True, True), shown_buttons(row)
    said, why = row.row.get_subtitle() or "", "The VPN server didn't answer."
    assert why in said or compat.esc(why) in said, said  # some libadwaita versions give it without the markup
    draw(win)
    screenshot(win, out / "vpn-failed.png")
    work["wanted"] = False
    backend.fail_vpn = ""


def check_vpn_cancel(win: TwinfiWindow, vpn: VpnPage, data: Status) -> None:
    """Cancelling a VPN that is being connected: by the app, or by a command in the terminal."""
    backend, row = win.backend, vpn.file_rows["work"]
    assert isinstance(backend, FakeBackend)
    backend.log = VPN_LOG
    backend.goes_on.clear()
    row.switch.emit("clicked")
    until(row.cancel.get_sensitive, "it can't be cancelled")
    row.cancel.emit("clicked")
    until(lambda: backend.ran("vpn") == ("vpn", "disconnect", "work"), "Cancel waits for what it cancels")
    assert "Cancelling" in (row.row.get_subtitle() or "") and not row.cancel.get_sensitive()
    backend.fail_vpn = "It was disconnected meanwhile."
    backend.goes_on.set()
    until(lambda: row.switch.get_visible(), "still cancelling")
    assert not row.log.get_visible() and "meanwhile" not in (row.row.get_subtitle() or "")
    backend.fail_vpn, backend.log = "", []

    work = next(each for each in data["vpns"] if each["name"] == "work")
    work["connecting"] = True  # by a command in the terminal
    win.refresh()
    pump(0.3)
    assert shown_buttons(row) == (False, True, False, False, False) and row.cancel.get_sensitive(), shown_buttons(row)
    work["connecting"] = False
    win.refresh()
    pump(0.3)


def check_vpn(win: TwinfiWindow, page: SettingsPage, out: Path) -> None:
    """Sending devices through the VPN: all, one, one more, and none."""
    backend, vpn, data = win.backend, page.vpn, win.data
    assert isinstance(backend, FakeBackend) and data is not None
    before, names = data["hotspot"], data["config"]["device_names"]
    data["hotspot"] = smoke_hotspot()
    data["vpns"] = [
        {"name": "wg0", "kind": "wireguard", "up": True, "imported": False, "wanted": False, "connecting": False},
        {"name": "tun0", "kind": "tun", "up": False, "imported": False, "wanted": False, "connecting": False},
    ]
    data["config"]["device_names"] = {"12:34:56:78:9a:bc": "Work laptop", "de:ad:be:ef:00:07": "TV"}
    page.open("vpn")

    def show(change: Optional[VpnJson]) -> None:
        assert data is not None
        data["vpn"] = change
        win.refresh()
        pump(0.3)

    def expect(act: Callable[[], object], *command: str) -> None:
        act()
        pump(0.5)
        assert backend.ran("vpn") == ("vpn", *command), backend.commands

    show(None)
    assert not vpn.switch.get_active() and not vpn.devices.get_visible() and not vpn.note.get_visible()
    commands = len(backend.commands)
    vpn.choice.set_selected(1)
    show(None)
    assert len(backend.commands) == commands, "picking a VPN while it is off runs a command"
    expect(lambda: vpn.switch.set_active(True), "on", "--all", "--", "wg0")
    found: VpnJson = {
        "setting": "wg0",
        "devices": None,
        "state": "on",
        "interface": "wg0",
        "dns": ["10.2.0.1"],
        "problem": None,
        "hint": None,
    }
    show(found)
    assert vpn.switch.get_active() and "through wg0" in (vpn.row.get_subtitle() or ""), vpn.row.get_subtitle()
    first, second = vpn.newcomers.values[:2]
    expect(lambda: vpn.add.emit("clicked"), "on", "--only", first)
    show({**found, "devices": [first]})
    assert list(vpn.rows) == [first] and first not in vpn.newcomers.values, vpn.rows
    screenshot(win, out / "vpn.png")
    expect(lambda: vpn.choice.set_selected(2), "on", "--only", first, "--", "tun0")  # not every device now
    show({**found, "devices": [first]})
    expect(lambda: vpn.add.emit("clicked"), "add", second)
    expect(lambda: vpn.removes[first].emit("clicked"), "remove", first)
    expect(lambda: press(vpn.all), "on", "--all")
    states: List[Tuple[VpnJson, str, str]] = [
        (
            {**found, "state": "not_applied", "interface": None, "problem": "It isn't applied."},
            "Not protected",
            "past it",
        ),
        ({**found, "hint": "If devices get no DNS: allow UDP 10153."}, "Worth checking", "through wg0"),
        ({**found, "state": "down", "interface": None, "problem": "It isn't up."}, "No internet", "without internet"),
    ]
    for shown, title, about in states:
        show(shown)
        assert vpn.note.get_visible() and title in vpn.note.get_title(), vpn.note.get_title()
        assert about in (vpn.row.get_subtitle() or ""), vpn.row.get_subtitle()
        assert "goes through" not in (vpn.devices.get_description() or ""), "says devices are safe that aren't"
        screenshot(win, out / f"vpn-{title.lower().replace(' ', '-')}.png")
    expect(lambda: vpn.choice.set_selected(0), "on", "--all", "--", "auto")
    expect(lambda: vpn.switch.set_active(False), "off")
    data["hotspot"], data["vpns"], data["config"]["device_names"] = before, [], names
    show(None)
    page.show_list()


def check_people(win: TwinfiWindow, page: SettingsPage, out: Path) -> None:
    """Giving people passwords of their own, showing one again and taking it away."""
    backend, people, data = win.backend, page.people, win.data
    assert isinstance(backend, FakeBackend) and data is not None
    page.open("people")
    assert not people.list.get_visible() and not people.add.get_sensitive()
    before = data["hotspot"]
    hotspot = data["hotspot"] = smoke_hotspot()
    data["config"]["people"] = ["Ana", "TV & console"]
    data["clients"].append(documents.client("aa:bb:cc:dd:ee:01", name="Ana's phone", person="Ana"))
    win.refresh()
    pump(0.3)
    assert list(people.rows) == ["Ana", "TV & console"], list(people.rows)
    assert people.rows["Ana"].get_subtitle() in ("Ana's phone", compat.esc("Ana's phone")), people.rows[
        "Ana"
    ].get_subtitle()
    assert people.rows["TV & console"].get_subtitle() == "", people.rows["TV & console"].get_subtitle()
    assert not people.note.get_visible(), people.note.get_subtitle()
    screenshot(win, out / "people.png")
    shown: List[Tuple[str, str]] = []
    with mock.patch.object(win, "show_join", side_effect=lambda join, title, note: shown.append((title, note))):
        people.codes["Ana"].emit("clicked")
        pump(0.5)
        assert backend.ran("people") == ("people", "show", "--json", "--", "Ana"), backend.commands
        people.name.set_text(" Bo ")
        people.add.emit("clicked")
        pump(0.5)
        assert backend.ran("people") == ("people", "add", "--json", "--", "Bo"), backend.commands
    assert shown == [("For Ana", ""), ("For Bo", "")], shown
    assert not people.name.get_text(), "the name stays typed once added"
    people.removes["TV & console"].emit("clicked")
    pump(0.3)
    assert backend.ran("people", "remove") is None, "removed without a second click"
    people.removes["Ana"].emit("clicked")
    assert people.removes["TV & console"].get_label() == "Remove", "two rows ask for a second click"
    people.removes["Ana"].emit("clicked")
    pump(0.5)
    assert backend.ran("people") == ("people", "remove", "--", "Ana"), backend.commands
    hotspot["security"] = "wpa2/wpa3"
    win.refresh()
    pump(0.3)
    assert people.note.get_visible() and "Restart" in (people.note.get_subtitle() or "")
    data["hotspot"], data["config"]["people"] = before, None
    data["clients"].pop()
    win.refresh()
    pump(0.3)
    page.show_list()


def check_sites_of_another_profile(win: TwinfiWindow, page: SettingsPage) -> None:
    """With another profile on the air, the command would change that one, not the one shown."""
    data, sites_page = win.data, page.sites
    assert data is not None
    before, other = data["hotspot"], smoke_hotspot()
    other["profile"] = "travel"
    data["hotspot"] = other
    win.refresh()
    pump(0.3)
    rows = (sites_page.ads_row, sites_page.everyone.group)
    assert not any(row.get_sensitive() for row in rows), "changes another profile"
    data["hotspot"] = before
    win.refresh()
    pump(0.3)


def check_sites(win: TwinfiWindow, page: SettingsPage, out: Path) -> None:
    """Blocking ads and sites for everyone, and unblocking them."""
    backend, sites_page, data = win.backend, page.sites, win.data
    assert isinstance(backend, FakeBackend) and data is not None
    page.open("sites")
    assert not sites_page.update_row.get_visible(), "an ad list to update, though there is none"
    sites_page.ads.set_active(True)
    pump(0.5)
    assert backend.ran("sites") == ("sites", "ads", "on"), backend.commands
    data["config"]["block_ads"], data["config"]["blocked_sites"] = True, ["tiktok", "example.com"]
    data["ad_list"] = {"names": 91974, "updated_at": "2026-12-18T12:00:00+00:00"}
    ran = len(backend.commands)
    win.refresh()
    pump(0.3)
    assert len(backend.commands) == ran, "showing what is saved ran a command"
    everyone = sites_page.everyone
    assert [row.get_title() for row in everyone.rows.values()] == ["TikTok", "example.com"], list(everyone.rows)
    everyone.form.set_expanded(True)
    assert not everyone.add.get_sensitive(), "a site to block, though none is typed"
    everyone.site.set_text("not a site")
    everyone.add.emit("clicked")
    assert win.last_toast is not None and "a site" in (win.last_toast.get_title() or ""), (
        win.last_toast and win.last_toast.get_title()
    )
    everyone.site.set_text("https://www.example.org/")
    pump(0.3)
    screenshot(win, out / "sites.png")
    everyone.add.emit("clicked")
    pump(0.5)
    assert backend.ran("sites") == ("sites", "block", "example.org"), backend.commands
    assert not everyone.form.get_expanded() and not everyone.site.get_text(), "still typing what is blocked"
    everyone.choice.set_selected(everyone.options.index("youtube"))
    assert not everyone.site.widget.get_visible() and everyone.add.get_sensitive(), "a name to type for YouTube"
    everyone.add.emit("clicked")
    pump(0.5)
    assert backend.ran("sites") == ("sites", "block", "youtube"), backend.commands
    everyone.buttons["tiktok"].emit("clicked")
    pump(0.5)
    assert backend.ran("sites") == ("sites", "unblock", "tiktok"), backend.commands
    press_toast(win, "Undo")
    assert backend.ran("sites") == ("sites", "block", "tiktok"), backend.commands
    sites_page.update_list.emit("clicked")
    pump(0.5)
    assert backend.ran("sites") == ("sites", "ads", "update"), backend.commands
    check_sites_of_another_profile(win, page)
    page.show_list()


def check_saved_elsewhere(app: Adw.Application) -> None:
    """Settings changed outside the app are shown without offering Save; one it has no choice for can be replaced."""
    status = smoke_status(None)
    win = TwinfiWindow(app, FakeBackend(status, DETECT_OK))
    win.present()
    pump(0.8)
    page, config = win.settings_page, status["config"]
    assert page._channels.at(page.channel.get_selected()).value == "157", page._channels.values
    config["band"], config["channel"] = "bg", "6"  # another profile, or the tray's menu
    win.refresh()
    pump(0.5)
    assert page._channels.at(page.channel.get_selected()).value == "6", page._channels.values
    offered = [name for name, button in page.save_buttons.items() if button.get_sensitive()]
    assert not offered, f"Save offered after a change made elsewhere: {offered}"
    config["interface"] = "wlan9"  # unplugged
    win.refresh()
    pump(0.5)
    assert page.iface.get_selected() == 0 and page.save_buttons["radio"].get_sensitive(), (
        "a missing interface can't be replaced"
    )
    assert page.part_rows["radio"].get_subtitle() != "Changes not saved", "nobody changed the interface"
    win.close()
    pump(0.2)


def check_widths(app: Adw.Application, out: Path) -> None:
    """The Hotspot tab and a device's page fit every width the window can have, with the longest network name."""
    hotspot = smoke_hotspot()
    hotspot["ssid"] = "MyVeryLongHotspotNetworkName2026"
    hotspot["started_at"] = (datetime.now(timezone.utc) - timedelta(hours=23, minutes=59)).isoformat()
    for width in (360, 560, 700, 860):
        backend = FakeBackend(smoke_status(hotspot, CLIENTS), DETECT_OK)
        backend.history = smoke_history()
        win = TwinfiWindow(app, backend)
        win.set_default_size(width, 700)
        win.present()
        pump(0.8)
        needed = win.hotspot_page.page.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
        assert needed <= win.stack.get_width(), f"{width}px: the page needs {needed}, has {win.stack.get_width()}"
        assert win.get_width() <= width, f"{width}px: the window grew to {win.get_width()}"
        screenshot(win, out / f"width-{width}.png")
        win.show_page("settings")
        needed = win.settings_page.widget.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
        assert needed <= win.stack.get_width(), f"{width}px: settings need {needed}, has {win.stack.get_width()}"
        win.show_page("usage")
        pump(0.3)
        needed = win.usage_page.widget.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
        assert needed <= win.stack.get_width(), f"{width}px: usage needs {needed}, has {win.stack.get_width()}"
        screenshot(win, out / f"width-{width}-usage.png")
        win.show_page("clients")
        pump(0.3)
        needed = open_device(win, "11:22:33:44:55:66").widget.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
        assert needed <= win.stack.get_width(), f"{width}px: a device needs {needed}, has {win.stack.get_width()}"
        screenshot(win, out / f"width-{width}-device.png")
        win.close()


def check_method_notes(page: SettingsPage) -> None:
    """With Wi-Fi Direct chosen, the rows say there is no WPA3, but IPv6."""
    page.security.set_selected(0)
    page.method.set_selected(3)
    assert "if this computer has it" in (page.ipv6_row.get_subtitle() or ""), page.ipv6_row.get_subtitle()
    assert "WPA2 only" in (page.security.get_subtitle() or ""), page.security.get_subtitle()


def check_other_saves(page: SettingsPage, backend: FakeBackend) -> None:
    """The radio's settings, then the network's with a new password."""
    page._on_save("radio")
    pump(0.5)
    assert "ipv6=yes" in (backend.ran("config", "--set") or ()), backend.commands[-1]
    page.password.set_text("kd7Ws3qPzT9mXbR2")
    page._on_save("network")
    pump(0.5)
    saved = backend.ran("config", "--set") or ()
    assert "security=auto" in saved and "ssid=Not saved yet" in saved, saved
    assert not page.password.get_text(), "the password is still in its field"


def check_restart_now(win: TwinfiWindow, backend: FakeBackend, out: Path) -> None:
    """A saved change that waits for a restart comes with a button for it."""
    page = win.settings_page
    backend.restart_needed = True  # the CLI says so while the hotspot runs
    page.band.set_selected((page.band.get_selected() + 1) % 3)
    page._on_save("radio")
    pump(0.5)
    page.open("radio")
    screenshot(win, out / "restart-now.png")
    press_toast(win, "Restart Now")
    assert backend.ran("restart"), backend.commands
    backend.restart_needed = False


def check_settings(app: Adw.Application, out: Path) -> None:
    """Security, the allowlist, a new password and profile deletion reach the CLI."""
    from twinfi_gui.helpers import METERED, SECURITY

    backend = FakeBackend(*SCENARIOS["off"])
    win = TwinfiWindow(app, backend)
    win.present()
    pump(0.8)
    win.show_page("settings")
    page = win.settings_page
    assert SECURITY.at(page.security.get_selected()).value == "wpa2", page.security.get_selected()
    assert METERED.at(page.metered.get_selected()).value == "no", page.metered.get_selected()
    assert page._idle_choices.at(page.idle_stop.get_selected()).label == "After 45 min", page._idle_choices.labels
    assert page.allowed.get_text() == "aa:bb:cc:dd:ee:ff", page.allowed.get_text()
    assert page.isolate.get_active(), "isolate not shown from the profile"
    assert page.delete_row.get_visible() and page._deletable == ["travel"], page._deletable

    check_setting_pages(win, page, out)
    check_save_offered(page)
    page.allowed.set_text("aa:bb:cc:dd:ee:ff, phone")
    page._on_save("limits")
    pump(0.3)
    assert not backend.ran("config", "--set"), "saved a list with a bad MAC address"
    page.allowed.set_text("AA-BB-CC-DD-EE-FF 11:22:33:44:55:66")
    page.security.set_selected(0)
    page.metered.set_selected(METERED.index("yes"))
    page.idle_stop.set_selected(page._idle_choices.index("off"))
    page.isolate.set_active(False)
    page.ipv6.set_active(True)
    check_data_cap_rows(page)
    page.ssid.set_text("Not saved yet")
    page._on_save("limits")
    pump(0.5)
    saved = backend.ran("config", "--set") or ()
    assert {"total_cap=off", "total_cap_action=stop"} <= set(saved), saved
    limits = {"metered=yes", "idle_stop=off", "isolate=no", "data_cap=2000", "data_cap_period=session"}
    assert limits | {"allowed_macs=aa:bb:cc:dd:ee:ff,11:22:33:44:55:66"} <= set(saved), saved
    assert not any(change.startswith(("ssid=", "security=", "ipv6=")) for change in saved), saved  # other pages'
    assert page.ssid.get_text() == "Not saved yet", page.ssid.get_text()
    check_other_saves(page, backend)
    check_restart_now(win, backend, out)
    page._on_generate_password()
    pump(0.5)
    assert backend.ran("config", "--generate-password"), backend.commands
    check_method_notes(page)
    check_profile_delete(page, backend)

    # A background task that crashes must not leave the window busy.
    def crash() -> Result:
        raise ZeroDivisionError

    win.run_privileged(None, crash)
    pump(0.5)
    assert not win.busy, "a crashed task left the window busy"
    win.close()
    pump(0.2)


def run(app: Adw.Application, out: Path) -> None:
    compat.register_bundled_icons("com.github.twinfi.Gtk")
    compat.load_styles()
    compat.ensure_font_dpi()  # same startup steps as twinfi_gui.app
    # Headless displays have no frame clock driving animations, so dialogs would
    # stay at their first (transparent) frame. Real sessions are unaffected.
    settings = Gtk.Settings.get_default()
    assert settings is not None, "no display"
    settings.set_property("gtk-enable-animations", False)
    steps: List[Tuple[str, Callable[[], None]]] = [
        *((f"scenario {name}", functools.partial(scenario, app, name, out)) for name in SCENARIOS),
        ("sidebar", lambda: check_sidebar(app)),
        ("window widths", lambda: check_widths(app, out)),
        ("settings saved elsewhere", lambda: check_saved_elsewhere(app)),
        ("narrow window", lambda: check_narrow(app, out)),
        ("why it runs this way", lambda: check_why(app, out)),  # below the fold of the Hotspot tab
        ("why it is slow", lambda: check_slow(app, out)),
        ("settings", lambda: check_settings(app, out)),
        ("feedback", lambda: check_feedback(app, out)),
        ("usage", lambda: check_usage(app, out)),
        ("device page", lambda: check_device_page(app, out)),
        ("device data caps", lambda: check_device_caps(app, out)),
        ("schedule", lambda: check_schedule(app, out)),
        ("no-password", lambda: check_no_password(app, out)),
        ("update", lambda: check_update(app, out)),
        ("setup guide", lambda: check_guide(app, out)),
        ("join notifications", lambda: check_joins(app)),
        ("keyboard shortcuts", lambda: check_shortcuts(app, out)),
        ("problem report", lambda: check_report(app, out)),
        ("about window", lambda: check_about(app, out)),
        ("system tray", lambda: check_tray(app)),
        ("tray icons", check_tray_icons),
        ("QR code without Pillow", check_qr_without_pillow),
        ("clipboard", check_clipboard),
        ("missing twinfi", lambda: check_missing(app, out)),
    ]
    for title, step in steps[ARGS.part or 0 :: ARGS.jobs]:
        print(title, flush=True)
        step()


def scenario(app: Adw.Application, name: str, out: Path) -> None:
    check_scenario(app, name, FakeBackend(*SCENARIOS[name]), out)


def check_scenario(app: Adw.Application, name: str, backend: FakeBackend, out: Path) -> None:
    """Each page renders the scenario, and its buttons run the right commands."""
    status = backend.status()
    win = TwinfiWindow(app, backend)
    win.present()
    pump(0.8)
    for tab in ("hotspot", "clients", "settings"):
        print(f"  page {tab}", flush=True)
        win.show_page(tab)
        screenshot(win, out / f"{name}-{tab}.png")
    if status and status["config"]["blocked_macs"] and not status["hotspot"]:
        print("  unblock while off", flush=True)
        check_saved_devices(win, backend, status)
    if status and status["hotspot"]:
        check_running(win, backend, status, out / f"{name}-share.png")
        page = win.hotspot_page
        assert page.title.get_label() == SSID and page.badge.get_label() == "On", page.title.get_label()
        assert ("Stops at" in page.subtitle.get_label()) == bool(status["idle_stop_at"]), page.subtitle.get_label()
        assert page.tiles.values["Devices"].get_label() == str(len(status["clients"]))
        assert page.cap_use.group.get_visible() == bool(status["total_cap_bytes"]), "the total cap"
        assert (page.tiles.values["Data used"].get_label() != "–") == bool(status["data_used_bytes"])
    print("  toggle", flush=True)
    win.hotspot_page.toggle.emit("clicked")
    pump(0.5)
    if status:
        assert backend.ran("stop") or backend.ran("start"), backend.commands
    else:
        assert win.hotspot_page.toggle.get_label() == "Try Again"
    win.close()
    pump(0.2)


def check_saved_devices(win: TwinfiWindow, backend: FakeBackend, status: Status) -> None:
    """With the hotspot off, the Devices tab lists saved blocks and limits, and removes them."""
    blocked_macs = status["config"]["blocked_macs"] or []
    assert set(win.clients_page.blocked_rows) == set(blocked_macs), win.clients_page.blocked_rows
    assert win.clients_page.widget.get_visible_child_name() == "list"
    win.show_page("clients")
    win.clients_page.unblock_buttons[blocked_macs[0]].emit("clicked")
    pump(0.5)
    assert backend.ran("clients", "unblock"), backend.commands
    assert set(win.clients_page.limits.rows) == set(status["config"]["client_limits"] or {}), "saved limits"
    win.clients_page.limits.buttons["12:34:56:78:9a:bc"].emit("clicked")
    pump(0.5)
    assert backend.ran("clients", "unlimit", "12:34:56:78:9a:bc"), backend.commands
    press_toast(win, "Undo")
    assert backend.ran("clients") == ("clients", "limit", "12:34:56:78:9a:bc", "2000"), backend.commands


def check_running(win: TwinfiWindow, backend: FakeBackend, status: Status, share_shot: Path) -> None:
    """With the hotspot on: the share dialog, and which devices have their limit listed."""
    win.show_page("hotspot")
    print("  share dialog", flush=True)
    win.share()
    capture_dialog(win, share_shot, whole=True)
    # A connected device's limit is in its row, not again under Speed limits.
    connected = {c["mac"] for c in status["clients"]}
    assert not connected & set(win.clients_page.limits.rows), win.clients_page.limits.rows
    assert "12:34:56:78:9a:bc" in win.clients_page.limits.rows
    tv = win.clients_page.limits.rows["12:34:56:78:9a:bc"]
    assert tv.get_title() == "Living room TV", tv.get_title()  # a saved device shows its name
    assert (tv.get_subtitle() or "").startswith("12:34:56:78:9a:bc · Limited to"), tv.get_subtitle()


def check_guide(app: Adw.Application, out: Path) -> None:
    """The setup guide opens by itself once, starts the hotspot with what was chosen and shows how to join."""
    new = smoke_status(None, config=documents.status_config(ssid="twinfi-hotspot"))
    backend = FakeBackend(new, DETECT_SINGLE)
    win = TwinfiWindow(app, backend)
    win.present()
    pump(1.0)
    guide = win.guide
    assert guide is not None and load_gui_prefs().get("guide_shown") is True, load_gui_prefs()
    screenshot(guide.dialog.widget, out / "guide-card.png")
    guide.next.emit("clicked")
    pump(0.3)
    assert guide.stack.get_visible_child_name() == "network" and guide.allow_row.get_visible()
    suggested = guide.password.get_text()
    assert len(suggested) == 16, suggested
    guide.password.set_text("short")
    guide.start.emit("clicked")
    assert guide.problem.get_visible() and not backend.commands, backend.commands
    guide.ssid.set_text("Café")
    guide.password.set_text(suggested)
    guide.allow.set_active(True)
    screenshot(guide.dialog.widget, out / "guide-network.png")
    backend.fail_start = "No WiFi interface found."
    guide.start.emit("clicked")
    assert guide.stack.get_visible_child_name() == "starting"
    pump(0.5)
    assert guide.stack.get_visible_child_name() == "network" and "No WiFi" in guide.problem.get_label()
    backend.fail_start = ""
    guide.start.emit("clicked")
    pump(0.5)
    assert backend.ran("start") == ("start", "--allow-disconnect", "--ssid=Café", "--password-stdin"), backend.commands
    assert guide.stack.get_visible_child_name() == "joined"
    assert guide.stack.get_width() <= 420, guide.stack.get_width()  # no step makes the dialog wider
    capture_dialog(win, out / "guide-joined.png", whole=True)
    win.close()

    check_guide_again(app, backend, out)


def check_guide_again(app: Adw.Application, backend: FakeBackend, out: Path) -> None:
    again = TwinfiWindow(app, backend)  # not a second time, unless asked for
    again.present()
    pump(0.8)
    assert again.guide is None
    again.activate_action("win.guide", None)
    pump(0.3)
    assert again.guide is not None
    again.guide.password.set_text("secret123")
    backend.fail_start = "No WiFi interface found."
    again.guide.start.emit("clicked")
    again.guide._close()  # before the start fails: the window says so
    pump(0.8)
    assert again.last_toast is not None and "No WiFi" in (again.last_toast.get_title() or "")
    backend.fail_start = ""
    again.close()

    backend = FakeBackend(*SCENARIOS["off"])  # set up before: its password may stay
    known = TwinfiWindow(app, backend)
    known.present()
    pump(0.8)
    known.show_guide()
    assert known.guide is not None and not known.guide.password.get_text() and not known.guide.allow_row.get_visible()
    known.guide.start.emit("clicked")
    pump(0.5)
    assert backend.ran("start") == ("start", f"--ssid={SSID}"), backend.commands
    capture_dialog(known, out / "guide-share.png", whole=True)
    known.close()


def check_joins(app: Adw.Application) -> None:
    """A device that joins is announced, as a notification while the window is hidden; the switch turns it off."""
    backend = FakeBackend(*SCENARIOS["on-empty"])
    joining = SCENARIOS["on"][0]
    assert joining is not None
    save_gui_prefs({**load_gui_prefs(), "known_devices": [client["mac"] for client in joining["clients"] or []]})
    win = TwinfiWindow(app, backend)
    win.present()
    pump(0.8)
    told: List[Tuple[str, str]] = []
    real_notify = win._notify

    def notify(notification_id: str, message: str, action: Optional[str] = None) -> None:
        told.append((notification_id, message))
        real_notify(notification_id, message, action)  # builds the notification for real

    win._notify = notify  # type: ignore[method-assign]
    win.set_visible(False)  # in the tray
    pump(0.3)
    backend._status = SCENARIOS["on"][0]
    win.refresh()
    pump(0.8)
    # The hotspot went from no devices to two, one of them slowed by the data cap: two separate notices.
    ids = [notification_id for notification_id, _ in told]
    assert ids == ["twinfi-joined", "twinfi-total-cap", "twinfi-capped"], told
    assert "joined the hotspot" in told[0][1], told
    assert told[2][1] == "11:22:33:44:55:66 used its data cap and was slowed", told
    win.show_page("settings")
    # The notification's click runs TwinfiApp's show-devices action.
    assert TwinfiApp(backend).lookup_action("show-devices") is not None
    assert TwinfiApp(backend).lookup_action("show-device") is not None
    assert TwinfiApp(backend).lookup_action("show-settings") is not None  # twinfi-gtk --settings
    TwinfiApp.show_page(app, "clients")  # type: ignore[arg-type]  # the smoke test's app holds the window
    pump(0.3)
    assert win.stack.get_visible_child_name() == "clients", win.stack.get_visible_child_name()
    assert win.get_visible(), "the window stayed in the tray"
    win.set_visible(False)

    told.clear()
    backend._status = SCENARIOS["on-empty"][0]
    win.refresh()
    pump(0.5)
    win.settings_page.news.set_selected(NEWS.values.index("none"))
    assert win.news == "none"
    assert load_gui_prefs().get("notify_joins") is False, load_gui_prefs()
    backend._status = SCENARIOS["on"][0]
    win.refresh()
    pump(0.8)
    assert not told, told
    win.settings_page.news.set_selected(NEWS.values.index("new"))
    win.close()
    check_new_device(app, told)


def check_new_device(app: Adw.Application, told: List[Tuple[str, str]]) -> None:
    """A device never seen before is announced when only new ones are wanted; a click opens its page."""
    status = SCENARIOS["on"][0]
    assert status is not None and status["clients"]
    mac = status["clients"][0]["mac"]
    save_gui_prefs({**load_gui_prefs(), "known_devices": [client["mac"] for client in status["clients"][1:]]})
    win = TwinfiWindow(app, FakeBackend(*SCENARIOS["on"]))
    win._notify = lambda *args: told.append(args[:2])  # type: ignore[method-assign]
    told.clear()
    pump(0.8)
    assert [notification_id for notification_id, _ in told] == [f"twinfi-new-{mac}"], told
    assert mac in (load_gui_prefs().get("known_devices") or []), load_gui_prefs()
    TwinfiApp.show_page(app, "clients", mac)  # type: ignore[arg-type]
    pump(0.3)
    assert win.clients_page.device.mac == mac and win.clients_page.widget.get_visible_child_name() == "device"
    win.settings_page.news.set_selected(NEWS.values.index("all"))
    win.close()


def check_sidebar(app: Adw.Application) -> None:
    """The sidebar shows the current page, however it was opened, and opens the one you choose."""
    if not compat.HAS_BREAKPOINT:
        return
    win = TwinfiWindow(app, FakeBackend(*SCENARIOS["on"]))
    win.present()
    pump(0.8)
    split = win.get_content()
    assert isinstance(split, Adw.OverlaySplitView), split
    if split.get_collapsed():  # large text: the window counts as narrow
        win.close()
        return
    sidebar = find(split.get_sidebar(), Gtk.ListBox)
    win.show_page("settings")
    selected = sidebar.get_selected_row()
    assert selected is not None and selected.get_index() == 3, "the sidebar didn't follow the page"
    sidebar.select_row(sidebar.get_row_at_index(1))
    assert win.stack.get_visible_child_name() == "clients", win.stack.get_visible_child_name()
    win.close()


def find(widget: Optional[Gtk.Widget], kind: Type[W]) -> W:
    """The first ``kind`` in ``widget``, depth first."""
    todo = [widget]
    while todo:
        current = todo.pop()
        if isinstance(current, kind):
            return current
        child = current.get_last_child() if current else None
        while child is not None:
            todo.append(child)
            child = child.get_prev_sibling()
    raise AssertionError(f"no {kind.__name__}")


def check_narrow(app: Adw.Application, out: Path) -> None:
    narrow = TwinfiWindow(app, FakeBackend(*SCENARIOS["on"]))
    narrow.set_default_size(360, 700)
    narrow.present()
    pump(1.0)
    screenshot(narrow, out / "narrow.png")
    narrow.close()


def check_why(app: Adw.Application, out: Path) -> None:
    why = TwinfiWindow(app, FakeBackend(*SCENARIOS["on"]))
    why.present()
    pump(1.0)
    assert why.hotspot_page.why.get_visible(), "notes of a running hotspot aren't shown"
    screenshot(why.hotspot_page.why, out / "on-hotspot-why.png")
    why.close()


def check_slow(app: Adw.Application, out: Path) -> None:
    """Why it is slow: each cause with a button that helps."""
    backend = FakeBackend(*SCENARIOS["on"])
    win = TwinfiWindow(app, backend)
    win.present()
    pump(1.0)
    page, slow = win.hotspot_page, win.hotspot_page.slow
    phone = win.clients_page.device
    status = win.data
    assert status is not None
    facts = Facts(
        {
            **status,
            "clients": [{**status["clients"][0], "signal_dbm": -77, "limit_kbps": 2000}],
            "config": {**status["config"], "band": "auto"},
        },
        documents.hotspot(ssid="HomeSpot", channel=6, tied=False),
        uplink="wlo1",
        wifi={"wlo1": StaLink("Tom & Ana", 5180, -73)},
        neighbours=[Neighbour(f"N{i}", Channel(6, "bg"), 80, False) for i in range(6)],
        card=HardwareCapability("wlo1", "phy0", True, True, True, False, 2, ap_frequencies=[2412, 2437, 5180]),
    )
    backend.slow = {"active": True, "findings": findings(facts), "speed": None}
    page.show_slow()
    pump(0.5)
    assert len(slow.rows) == 6 and slow.again.get_sensitive(), [row.get_title() for row in slow.rows]
    screenshot(win, out / "why-slow.png")
    slow.buttons["band"].emit("clicked")
    pump(0.3)
    assert backend.ran("config", "--set") == ("config", "--set", "band=a", "--set", "channel=auto")
    slow.buttons["limit"].emit("clicked")
    pump(0.3)
    assert win.stack.get_visible_child_name() == "clients" and phone.mac == status["clients"][0]["mac"]
    assert win.clients_page.widget.get_visible_child_name() == "device"
    win.show_device("no such device")
    assert win.clients_page.widget.get_visible_child_name() == "list"

    win.show_page("hotspot")
    mac = status["clients"][0]["mac"]
    facts.speed = {"internet_mbps": 23.4, "devices": {mac: 212.0}, "problem": None}
    backend.slow = {"active": True, "findings": findings(facts)[1:3], "speed": facts.speed}
    asked = len(backend.commands)
    slow.measure.emit("clicked")
    page.show_slow()  # opened again meanwhile: it doesn't measure twice
    pump(0.5)
    assert len(backend.commands) == asked + 1, backend.commands[asked:]
    assert backend.ran("why-slow") == ("why-slow", "--speed"), backend.commands
    assert len(slow.speed_rows) == 2 and slow.measure.get_sensitive(), slow.speed_rows
    screenshot(win, out / "why-slow-speed.png")
    backend.slow = {"active": True, "findings": [], "speed": None}
    slow.again.emit("clicked")
    pump(0.3)
    assert [row.get_title() for row in slow.rows] == [NOTHING], "an old cause is still shown"
    assert not slow.speed_rows, "an old speed is still shown"
    screenshot(win, out / "why-slow-nothing.png")
    backend.slow = None
    slow.again.emit("clicked")
    pump(0.3)
    assert not slow.rows and "Could not check" in (slow.group.get_description() or "")
    page.update({**status, "active": False, "hotspot": None, "clients": []}, None)
    assert page.widget.get_visible_child_name() == "hotspot", "still open once the hotspot is off"
    win.close()


def check_report(app: Adw.Application, out: Path) -> None:
    """The report is saved for this user alone, and the way to the issue form offered."""
    win = TwinfiWindow(app, FakeBackend(*SCENARIOS["on"]))
    win.present()
    pump(0.5)
    backend = win.backend
    assert isinstance(backend, FakeBackend)
    with tempfile.TemporaryDirectory() as folder:
        file = Gio.File.new_for_path(f"{folder}/twinfi-report.txt")
        with (
            mock.patch("twinfi_gui.window.ask_where_to_save", side_effect=lambda _parent, _name, chosen: chosen(file)),
            mock.patch("twinfi_gui.window.open_address") as opened,
        ):
            win.activate_action("win.report", None)
            pump(0.5)
            assert backend.ran("report") == ("report", "-"), backend.commands
            saved = Path(f"{folder}/twinfi-report.txt")
            assert saved.read_text() == "the report" and saved.stat().st_mode & 0o777 == 0o600
            toast = win.last_toast
            assert toast is not None and toast.get_button_label() == "New Issue", "no way to the issue form"
            screenshot(win, out / "report.png")
            win.activate_action(toast.get_action_name() or "", toast.get_action_target_value())
            assert opened.call_args[0][1].startswith("https://github.com/krotrn/twinfi/issues/new?"), opened.call_args
    win.close()


def check_about(app: Adw.Application, out: Path) -> None:
    host = TwinfiWindow(app, FakeBackend(*SCENARIOS["off"]))
    host.present()
    pump(0.5)
    compat.show_about(host, "0.0.0", "com.github.twinfi.Gtk")
    capture_dialog(host, out / "about.png")
    host.close()


def check_missing(app: Adw.Application, out: Path) -> None:
    missing = MissingTwinfiWindow(app, "/usr/bin/twinfi")
    missing.present()
    screenshot(missing, out / "missing-twinfi.png")
    missing.close()


def main() -> int:
    out: Path = ARGS.out
    out.mkdir(parents=True, exist_ok=True)
    # The app's own settings (gui.json) go to a scratch directory, not the user's.
    os.environ["XDG_CONFIG_HOME"] = tempfile.mkdtemp(prefix="twinfi-smoke-")
    app = Adw.Application(application_id="com.github.twinfi.Smoke")
    failure: List[Exception] = []

    def activate(app: Adw.Application) -> None:
        app.hold()
        try:
            run(app, out)
        except Exception as exc:  # noqa: BLE001 - report anything as a failure
            import traceback

            traceback.print_exc()
            failure.append(exc)
        finally:
            app.release()
            app.quit()

    app.connect("activate", activate)
    app.run([])
    shutil.rmtree(os.environ["XDG_CONFIG_HOME"], ignore_errors=True)
    version = ".".join(map(str, compat.ADW_VERSION))
    gtk = f"{Gtk.get_major_version()}.{Gtk.get_minor_version()}"
    if failure:
        print(f"GUI smoke test FAILED (libadwaita {version}, GTK {gtk})")
        return 1
    print(f"GUI smoke test passed (libadwaita {version}, GTK {gtk}); screenshots in {out}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
