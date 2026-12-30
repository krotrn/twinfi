import argparse
import io
import tempfile
import unittest
import unittest.mock as mock
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import List, Optional, Tuple

from tests.support import FakeShell, as_root, isolate_paths
from twinfi_cli import cli
from twinfi_cli.cmd import completion, detect, registry, service, usb
from twinfi_cli.cmd import schedule as schedule_cmd
from twinfi_cli.cmd.args import Args, from_namespace
from twinfi_cli.core import fsutil, paths, shell
from twinfi_cli.core.errors import SettingsLost, TwinfiError
from twinfi_cli.core.shell import Result as shell_result
from twinfi_cli.hw import capability, interfaces
from twinfi_cli.hw import usb as hw_usb
from twinfi_cli.hw.capability import HardwareCapability
from twinfi_cli.hw.interfaces import WifiInterface
from twinfi_cli.hw.usb import USB_CHIPSET_DB, UsbWifiDevice
from twinfi_cli.services import autostart, backup, guard, lifecycle
from twinfi_cli.services import detect as detect_service
from twinfi_cli.services import hotspot as hotspot_service


def run_cli(*argv: str) -> Tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(list(argv))
    return code, out.getvalue(), err.getvalue()


# A command line of each command and action -> does it change settings, or the hotspot that runs?
CHANGES = {
    "detect": False,
    "start": False,  # it has its own rules: lifecycle.make_way, refuse_without_settings
    "start --ssid Mine": False,
    "start --password-stdin": False,
    "stop": False,  # these three are the ways out
    "restore FILE": False,
    "uninstall": False,
    "restart": True,
    "run": False,
    "status": False,
    "status --disconnect Phone": True,
    "status --limit-client Phone --limit-kbps 5": True,
    "status --use-profile Home": True,
    "clients": False,
    "clients list": False,
    "clients disconnect Phone": True,
    "clients unblock Phone": True,
    "clients limit Phone 5": True,
    "clients unlimit Phone": True,
    "clients cap Phone 5MB": True,
    "clients uncap Phone": True,
    "clients guest": False,
    "clients guest Phone 3h": True,
    "clients pause Phone": True,
    "clients resume Phone": True,
    "clients downtime": False,
    "clients downtime Phone off": True,
    "clients address": False,
    "clients address Phone": True,
    "clients forward": False,
    "clients forward Phone 80": True,
    "clients unforward 80": True,
    "clients screentime": False,
    "clients screentime Phone 2h": True,
    "clients name": False,
    "clients name Phone Ana": True,
    "sites": False,
    "sites list": False,
    "sites block example.com": True,
    "sites unblock all": True,
    "sites ads": False,
    "sites ads on": True,
    "sites ads update": True,
    # phone.json is its own: phones can be kept out whatever became of the other settings.
    "phone": False,
    "phone show": False,
    "phone on Phone": False,
    "phone off": False,
    "phone add Phone": False,
    "phone remove Phone": False,
    "phone password": False,
    "phone serve": False,
    "no-password": False,
    "no-password show": False,
    "no-password on": False,
    "no-password off": False,
    "report FILE": False,
    "groups": False,
    "groups list": False,
    "groups add Kids": True,
    "groups remove Kids": True,
    "groups pause Kids": True,
    "groups resume Kids": True,
    "groups downtime Kids off": True,
    "groups screentime Kids off": True,
    "groups block Kids example.com": True,
    "groups unblock Kids all": True,
    "people": False,
    "people list": False,
    "people show Ana": False,
    "people add Ana": True,
    "people remove Ana": True,
    "guest": False,
    "guest list": False,
    "guest show": False,
    "guest on": True,
    "guest off": True,
    "vpn": False,
    "vpn list": False,
    "vpn on": True,
    "vpn off": True,
    "vpn add Phone": True,
    "vpn remove Phone": True,
    "vpn import home.ovpn": True,
    "vpn delete home": True,
    "vpn connect": False,
    "vpn disconnect": False,
    "config": False,
    "config --show-password": False,
    "config --set ssid=Mine": True,
    "config --password-stdin": True,
    "config --generate-password": True,
    "qr": False,
    "profile": False,
    "profile list": False,
    "profile show": False,
    "profile use Home": True,
    "profile create Home": True,
    "profile delete Home": True,
    "enable": False,  # these four change when it starts, which is in none of twinfi's files
    "disable": False,
    "schedule off": False,
    "update": False,
    "backup": False,
    "usage": False,
    "why-slow": False,
    "scan-usb": False,
    "recommend": False,
    "completion": False,
}


class CommandRegistryTests(unittest.TestCase):
    def test_each_command_runs_its_function(self) -> None:
        for command in registry.COMMANDS:
            module, _, function = command.handler.partition(":")
            target = f"twinfi_cli.cmd.{module}.{function}"
            with self.subTest(command.name), mock.patch(target, return_value=None) as run:
                self.assertEqual(registry.load_handler(command)(Args(command=command.name)), 0)
            run.assert_called_once()

    def test_names_are_unique_and_parsed(self) -> None:
        names = [name for c in registry.COMMANDS for name in (c.name, *c.aliases)]
        self.assertEqual(len(names), len(set(names)))
        parser = registry.build_parser()
        for name in names:
            self.assertEqual(
                parser.parse_args([name] + (["list"] if name in ("clients", "profile") else [])).command, name
            )

    def test_who_changes_settings_or_what_runs_is_known(self) -> None:
        """Each command and action is here, as whoever changes something needs the settings to be there."""
        parser = registry.build_parser()
        for line, changes in CHANGES.items():
            args = from_namespace(parser.parse_args(line.split()))
            with self.subTest(line):
                self.assertIs(registry.BY_NAME[args.command].changes(args), changes)
        known = {" ".join(line.split()[:2]) for line in CHANGES} | {line.split()[0] for line in CHANGES}
        for command in registry.COMMANDS:
            self.assertIn(command.name, known)
            p = argparse.ArgumentParser()
            if command.arguments is not None:
                command.arguments(p)
            for subparsers in p._actions:
                if isinstance(subparsers, argparse._SubParsersAction):
                    for action in subparsers.choices:
                        self.assertIn(f"{command.name} {action}", known)

    def test_an_unknown_action_counts_as_a_change(self) -> None:
        for name in ("clients", "sites", "groups", "people", "guest", "vpn", "profile"):
            with self.subTest(name):
                self.assertTrue(registry.BY_NAME[name].changes(Args(command=name, action="new")))

    def test_a_command_without_the_settings_it_needs_does_not_run(self) -> None:
        for line in ("people add Ana", "status"):
            with (
                self.subTest(line),
                mock.patch.object(lifecycle, "require_settings", side_effect=SettingsLost()),
                mock.patch.object(cli, "load_handler", return_value=lambda args: 0) as handler,
            ):
                code, _, err = run_cli(*line.split())
                self.assertEqual((code, handler.called), (0, True) if line == "status" else (1, False), err)

    def test_every_shell_offered_has_a_script(self) -> None:
        from twinfi_cli.cmd.completion import GENERATORS
        from twinfi_cli.config import validate

        self.assertEqual(tuple(GENERATORS), validate.SHELLS)

    def test_a_wrong_entry_fails(self) -> None:
        with self.assertRaises(AttributeError):
            registry.load_handler(registry.Command("x", "", "status:nope", changes=lambda args: False))
        with self.assertRaises(TypeError):
            registry.load_handler(registry.Command("x", "", "status:output", changes=lambda args: False))  # a module


class ArgsTests(unittest.TestCase):
    """Every option the parser has is a typed field of Args, with the parser's type."""

    def test_each_command_line_converts(self) -> None:
        parser = registry.build_parser()
        for argv in (
            ["detect", "--json"],
            ["start", "--method", "p2p", "--allow-disconnect", "--wait-sta", "5", "--interface", "wlo1", "--ssid", "S"],
            ["start", "--password-stdin", "--json", "--resume"],
            ["stop", "--for-resume"],
            ["run", "--wait-sta", "30"],
            ["status", "--json", "--clients", "--check", "--disconnect", "a", "--limit-client", "b"],
            ["status", "--limit-kbps", "5", "--use-profile", "p"],
            ["clients", "--json", "disconnect", "aa", "--block"],
            ["clients", "limit", "aa", "500"],
            ["config", "--set", "a=1", "--set", "b=2", "--generate-password", "--show-password", "--json"],
            ["qr"],
            ["profile", "create", "x", "--from", "default"],
            ["profile", "show"],
            ["enable"],
            ["update"],
            ["uninstall", "--keep-config", "-y"],
            ["completion", "bash", "--profile-names"],
        ):
            with self.subTest(argv=argv):
                args = from_namespace(parser.parse_args(argv))
                self.assertEqual(args.command, argv[0])
        start = from_namespace(parser.parse_args(["start", "--wait-sta", "5", "--method", "p2p"]))
        self.assertEqual((start.wait_sta, start.method), (5.0, "p2p"))
        config = from_namespace(parser.parse_args(["config", "--set", "a=1", "--set", "b=2"]))
        self.assertEqual(config.assignments, ["a=1", "b=2"])
        limit = from_namespace(parser.parse_args(["clients", "limit", "aa", "500"]))
        self.assertEqual((limit.action, limit.client, limit.kbps), ("limit", "aa", 500))

    def test_parser_and_args_must_agree(self) -> None:
        with self.assertRaises(TypeError):
            from_namespace(argparse.Namespace(command="x", unknown_option=True))
        with self.assertRaises(TypeError):
            from_namespace(argparse.Namespace(command="x", kbps="500"))


class CliTests(unittest.TestCase):
    def test_no_command_prints_help(self) -> None:
        code, out, _ = run_cli()
        self.assertEqual(code, 0)
        self.assertIn("usage: twinfi", out)

    def test_missing_tools(self) -> None:
        FakeShell([]).install(self)
        code, _, err = run_cli("detect")
        self.assertEqual(code, 1)
        self.assertIn("Missing required tools: iw", err)

    def test_keyboard_interrupt(self) -> None:
        with mock.patch.object(cli, "load_handler", return_value=mock.Mock(side_effect=KeyboardInterrupt)):
            self.assertEqual(run_cli("stop")[0], 130)

    def test_run_entry_exits(self) -> None:
        with mock.patch.object(cli, "main", return_value=3), self.assertRaises(SystemExit) as ctx:
            cli.run()
        self.assertEqual(ctx.exception.code, 3)

    def test_force_is_alias_for_allow_disconnect(self) -> None:
        args = registry.build_parser().parse_args(["start", "--force"])
        self.assertTrue(args.allow_disconnect)


class CompletionTests(unittest.TestCase):
    def test_spec_covers_every_command_and_nested_action(self) -> None:
        spec = completion.spec(registry.build_parser())
        self.assertIn("clients", spec)
        self.assertEqual(spec["profile"][2], ["list", "show", "use", "create", "delete"])
        self.assertEqual(spec["completion"][2], ["bash", "zsh", "fish"])
        self.assertIn("--allow-disconnect", spec["start"][1])
        self.assertNotIn("--disconnect", spec["status"][1])  # hidden deprecated flag

    def test_generators(self) -> None:
        for shell_name in ("bash", "zsh", "fish"):
            code, out, _ = run_cli("completion", shell_name)
            self.assertEqual(code, 0)
            self.assertIn("recommend", out)
        self.assertIn("complete -F _twinfi twinfi", run_cli("completion", "bash")[1])
        self.assertIn("#compdef twinfi", run_cli("completion", "zsh")[1])

    def test_profile_names_for_the_scripts(self) -> None:
        isolate_paths(self)
        paths.CONFIG_DIR.mkdir(parents=True)
        paths.CONFIG_PATH.write_text('{"active_profile": "home", "profiles": {"work": {}, "home": {}}}')
        self.assertEqual(run_cli("completion", "--profile-names")[:2], (0, "home\nwork\n"))
        for shell_name in ("bash", "zsh", "fish"):
            self.assertIn("twinfi completion --profile-names", run_cli("completion", shell_name)[1])

    def test_profile_actions_exist(self) -> None:
        spec = completion.spec(registry.build_parser())
        self.assertLessEqual(set(completion.PROFILE_ACTIONS), set(spec["profile"][2]))

    def test_shell_required(self) -> None:
        code, _, err = run_cli("completion")
        self.assertEqual(code, 2)
        self.assertIn("Choose a shell", err)


class DetectVerdictTests(unittest.TestCase):
    def cap(self, ap: bool, ap_sta: bool) -> HardwareCapability:
        return HardwareCapability(
            "wlo1", "phy0", ap, True, ap_sta, True, 1, ["managed"], ["#{ managed } <= 1"], "iwlwifi", "Intel"
        )

    def test_verdict_warns_when_wifi_channel_cannot_host(self) -> None:
        cap = self.cap(True, True)
        cap.ap_frequencies = [2437, 5745]
        result = detect_service.verdict(cap, sta_freq=5220)
        self.assertEqual(result["level"], "warn")
        self.assertIn("channel 44", " ".join(result["warnings"]))
        self.assertEqual(detect_service.verdict(cap, sta_freq=2437)["level"], "ok")

    def test_verdict_agrees_with_start_on_6ghz_and_radar_channels(self) -> None:
        cap = self.cap(True, True)
        cap.ap_frequencies = [2437, 5745, 5955]  # the driver doesn't mark 6 GHz as off limits
        six = detect_service.verdict(cap, sta_freq=5955)
        self.assertEqual(six["level"], "warn")
        self.assertIn("6 GHz", " ".join(six["warnings"]))
        cap.ap_frequencies = []  # no frequency list: radar channels still can't host
        dfs = detect_service.verdict(cap, sta_freq=5500)
        self.assertEqual(dfs["level"], "warn")
        self.assertIn("radar", " ".join(dfs["warnings"]))
        self.assertEqual(detect_service.verdict(cap, sta_freq=5180)["level"], "ok")

    def test_verdicts(self) -> None:
        self.assertEqual(detect_service.verdict(self.cap(True, True))["mode"], "ap+sta")
        self.assertEqual(detect_service.verdict(self.cap(True, False))["mode"], "single")
        self.assertEqual(detect_service.verdict(self.cap(False, False))["mode"], "unsupported")

    def test_text_output_for_single_radio_with_usb_adapter(self) -> None:
        iface = WifiInterface("wlo1", "aa", "phy0", "managed", "UP", None)
        dongle = UsbWifiDevice("0e8d", "7961", "MediaTek", "wlx1", "mt7921u", USB_CHIPSET_DB[0])
        FakeShell([]).install(self)
        with (
            mock.patch.object(interfaces, "client_interfaces", return_value=[iface]),
            mock.patch.object(capability, "probe", return_value=self.cap(True, False)),
            mock.patch.object(hw_usb, "scan_usb_wifi", return_value=[dongle]),
            mock.patch.object(shell, "have", return_value=False),
        ):
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                code = detect.cmd_detect(Args(json=False))
        self.assertIn("compatible USB adapter", out.getvalue())
        self.assertEqual(code, 0)

    def test_text_output_variants(self) -> None:
        iface = WifiInterface("wlo1", "aa", "phy0", "managed", "UP", "Home")
        no_dongles: List[UsbWifiDevice] = []
        for cap, scan in ((self.cap(True, False), no_dongles), (self.cap(False, False), no_dongles)):
            with (
                mock.patch.object(interfaces, "client_interfaces", return_value=[iface]),
                mock.patch.object(capability, "probe", return_value=cap),
                mock.patch.object(hw_usb, "scan_usb_wifi", return_value=scan),
                redirect_stdout(io.StringIO()) as out,
                redirect_stderr(io.StringIO()),
            ):
                detect.cmd_detect(Args(json=False))
            self.assertIn("Verdict", out.getvalue())

    def test_wifi_direct_without_dnsmasq_names_what_it_needs(self) -> None:
        FakeShell(["hostapd", "nmcli"]).install(self)
        cap = self.cap(True, True)
        cap.p2p_go_own_channel = cap.two_stations = True
        with mock.patch("twinfi_cli.net.wpa.connect") as connect:
            found = detect_service.methods(cap)
        self.assertEqual(found, {"hostapd": "needs dnsmasq", "nmcli": "ready", "p2p": "needs dnsmasq"})
        connect.assert_not_called()  # the first thing missing is named, without probing wpa_supplicant

    def detect_text(self, cap: HardwareCapability, sta_freq: Optional[int] = None) -> Tuple[str, str]:
        """What `twinfi detect` prints (stdout, stderr) for this card, its WiFi on ``sta_freq``."""
        iface = WifiInterface("wlo1", "aa", "phy0", "managed", "UP", "Home")
        found = detect_service.Report([iface], iface, cap, {"hostapd": "ready"}, detect_service.verdict(cap, sta_freq))
        with (
            mock.patch.object(detect_service, "report", return_value=found),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            self.assertEqual(detect.cmd_detect(Args(json=False)), 0)
        return out.getvalue(), err.getvalue()

    def test_text_output_warns_when_wifi_channel_cannot_host(self) -> None:
        cap = self.cap(True, True)
        cap.ap_frequencies = [2437, 5745]
        out, err = self.detect_text(cap, sta_freq=5220)
        # The same warnings as `detect --json`, so the user knows why `start` will refuse.
        self.assertIn("channel 44, where this card can't host", err)
        self.assertIn("Switch that network to 2.4 GHz", err)
        self.assertIn("after switching to 2.4 GHz", out)

    def test_text_output_for_a_card_that_hosts_on_its_own_channel(self) -> None:
        cap = self.cap(True, True)
        cap.same_channel_required = False
        cap.combinations = []
        out, _ = self.detect_text(cap)
        self.assertRegex(out, r"AP on a different channel than STA\s+yes")
        self.assertNotIn("Wi-Fi Direct", out)  # only asked of cards tied to the WiFi's channel
        self.assertNotIn("Interface combinations", out)  # no empty heading

    def test_no_interfaces(self) -> None:
        with mock.patch.object(interfaces, "client_interfaces", return_value=[]):
            from twinfi_cli.core.errors import HardwareError

            with self.assertRaises(HardwareError):
                detect.cmd_detect(Args(json=False))


class CapabilitySysfsTests(unittest.TestCase):
    def test_driver_and_pci_chipset(self) -> None:
        root = isolate_paths(self)
        pci = root / "devices" / "0000:02:00.0"
        (pci / "driver_target" / "iwlwifi").mkdir(parents=True)
        (pci / "vendor").write_text("0x8086")
        (pci / "class").write_text("0x028000")
        net = paths.SYSFS_NET / "wlo1"
        net.mkdir(parents=True)
        (net / "device").symlink_to(pci)
        (pci / "driver").symlink_to(pci / "driver_target" / "iwlwifi")
        FakeShell().on("lspci", "-s", "0000:02:00.0", stdout="02:00.0 Network controller: Intel Wi-Fi 6 AX200").install(
            self
        )
        self.assertEqual(capability._driver("wlo1"), "iwlwifi")
        self.assertEqual(capability._chipset("wlo1"), "Intel Wi-Fi 6 AX200")

    def test_usb_chipset(self) -> None:
        root = isolate_paths(self)
        dev = root / "devices" / "1-2"
        (dev / "1-2:1.0").mkdir(parents=True)
        (dev / "idVendor").write_text("0e8d\n")
        (dev / "idProduct").write_text("7961\n")
        net = paths.SYSFS_NET / "wlx1"
        net.mkdir(parents=True)
        (net / "device").symlink_to(dev / "1-2:1.0")
        FakeShell().on(
            "lsusb", "-d", "0e8d:7961", stdout="Bus 001 Device 004: ID 0e8d:7961 MediaTek Wireless_Device"
        ).install(self)
        self.assertEqual(capability._chipset("wlx1"), "MediaTek Wireless_Device")


class UsbCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.out = io.StringIO()
        for p in (redirect_stdout(self.out), redirect_stderr(io.StringIO())):
            p.__enter__()
            self.addCleanup(p.__exit__, None, None, None)

    def test_scan_variants(self) -> None:
        known = UsbWifiDevice("0e8d", "7961", "MediaTek", "wlx1", "mt7921u", USB_CHIPSET_DB[0])
        no_iface = UsbWifiDevice("0e8d", "7961", "MediaTek", None, None, USB_CHIPSET_DB[0])
        unknown = UsbWifiDevice("abcd", "0001", "Some WLAN", None, None, None)
        with (
            mock.patch.object(usb, "scan_usb_wifi", return_value=[known, no_iface, unknown]),
            mock.patch.object(usb, "_kernel_version", return_value="5.4"),
        ):
            usb.cmd_scan_usb(Args())
        text = self.out.getvalue()
        self.assertIn("mt7921au", text)
        self.assertIn("Unknown chipset", text)
        self.assertIn("upgrade your kernel", text)

    def test_scan_explains_an_adapter_in_driver_cd_mode(self) -> None:
        cd = UsbWifiDevice("0bda", "1a2b", "Realtek DISK", None, None, None, driver_cd=True)
        with mock.patch.object(usb, "scan_usb_wifi", return_value=[cd]):
            usb.cmd_scan_usb(Args())
        text = self.out.getvalue()
        self.assertIn("driver-CD mode", text)
        self.assertIn("usb_modeswitch", text)
        self.assertNotIn("Unknown chipset", text)

    def test_scan_none(self) -> None:
        with mock.patch.object(usb, "scan_usb_wifi", return_value=[]):
            usb.cmd_scan_usb(Args())
        self.assertIn("No USB WiFi adapters", self.out.getvalue())

    def test_recommend_variants(self) -> None:
        iface = WifiInterface("wlo1", "aa", "phy0", "managed", "UP", None)
        good = mock.Mock(ap_sta=True)
        bad = mock.Mock(ap_sta=False)
        with mock.patch.object(interfaces, "client_interfaces", return_value=[iface]):
            with mock.patch.object(capability, "probe", return_value=good):
                usb.cmd_recommend(Args())
            self.assertIn("already supports", self.out.getvalue())
            known = UsbWifiDevice("0e8d", "7961", "MediaTek", None, None, USB_CHIPSET_DB[0])
            with (
                mock.patch.object(capability, "probe", return_value=bad),
                mock.patch.object(hw_usb, "scan_usb_wifi", return_value=[known]),
            ):
                usb.cmd_recommend(Args())
            self.assertIn("already have a compatible", self.out.getvalue())
            with (
                mock.patch.object(capability, "probe", return_value=bad),
                mock.patch.object(hw_usb, "scan_usb_wifi", return_value=[]),
            ):
                usb.cmd_recommend(Args())
            self.assertIn("Recommended USB Adapters", self.out.getvalue())

    def test_scan_sysfs(self) -> None:
        root = isolate_paths(self)
        from twinfi_cli.hw import usb as hwusb

        dev = root / "usb" / "1-2"
        (dev / "1-2:1.0" / "net" / "wlx00").mkdir(parents=True)
        (dev / "1-2:1.0" / "driver_t").mkdir()
        (dev / "1-2:1.0" / "driver").symlink_to(dev / "1-2:1.0" / "driver_t")
        for name, value in (("idVendor", "0e8d"), ("idProduct", "7961"), ("busnum", "1"), ("devnum", "4")):
            (dev / name).write_text(value)

        def device(port: str, vid_pid: str, devnum: str, interface_class: str, net: Optional[str] = None) -> None:
            path = root / "usb" / port
            (path / f"{port}:1.0").mkdir(parents=True)
            (path / f"{port}:1.0" / "bInterfaceClass").write_text(interface_class + "\n")
            if net:
                (path / f"{port}:1.0" / "net" / net).mkdir(parents=True)
                (paths.SYSFS_NET / net / "phy80211").mkdir(parents=True)
            vid, pid = vid_pid.split(":")
            for name, value in (("idVendor", vid), ("idProduct", pid), ("busnum", "1"), ("devnum", devnum)):
                (path / name).write_text(value)

        device("1-3", "046d:c52b", "5", "03")  # a "Wireless" mouse receiver: HID
        device("1-4", "0bda:b85b", "6", "e0")  # a Bluetooth dongle
        device("1-5", "1234:5678", "7", "ff")  # unknown chipset, Wi-Fi by name
        device("1-6", "abcd:ef01", "8", "ff", net="wlx01")  # unknown name, but the kernel made it a Wi-Fi card
        FakeShell().on(
            "lsusb",
            stdout="Bus 001 Device 004: ID 0e8d:7961 MediaTek Wireless\n"
            "Bus 001 Device 005: ID 046d:c52b Logitech, Inc. Wireless Receiver\n"
            "Bus 001 Device 006: ID 0bda:b85b Realtek Wireless Bluetooth Adapter\n"
            "Bus 001 Device 007: ID 1234:5678 Acme 802.11ac WLAN Adapter\n"
            "Bus 001 Device 008: ID abcd:ef01 Acme Gadget\n",
        ).install(self)
        with mock.patch.object(
            hwusb, "Path", side_effect=lambda p: root / "usb" if p == "/sys/bus/usb/devices" else Path(p)
        ):
            devices = hwusb.scan_usb_wifi()
        self.assertEqual(
            [(d.vid, d.interface) for d in devices], [("0e8d", "wlx00"), ("1234", None), ("abcd", "wlx01")]
        )
        self.assertEqual(devices[0].driver, "driver_t")

    def scan(self, root: Path, lsusb: str = "") -> List[UsbWifiDevice]:
        FakeShell().on("lsusb", stdout=lsusb).install(self)
        with mock.patch.object(hw_usb, "Path", side_effect=lambda _: root):
            return hw_usb.scan_usb_wifi()

    def plug_in(self, root: Path, port: str, vid: str, pid: str, **attributes: str) -> Path:
        """A device directory as in sysfs, with no interfaces yet."""
        (root / port).mkdir(parents=True)
        for name, value in {"idVendor": vid, "idProduct": pid, **attributes}.items():
            (root / port / name).write_text(value + "\n")
        return root / port

    def test_scan_sysfs_without_what_is_usually_there(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "devices"
            self.assertEqual(self.scan(root), [])  # no USB at all
            (root / "1-0:1.0").mkdir(parents=True)  # a hub's interface: no idVendor
            self.plug_in(root, "1-1", "0E8D", "7961")  # no busnum: known by its chipset, without a name
            named = self.plug_in(root, "1-2", "1234", "5678", busnum="1", devnum="7")  # no interfaces: go by the name
            (self.plug_in(root, "1-3", "0e8d", "7612") / "1-3:1.0" / "net").mkdir(parents=True)  # no driver has it yet
            lsusb = "junk\nBus 001 Device 007: ID 1234:5678 Acme WLAN Adapter\n"
            devices = self.scan(root, lsusb)
            self.assertEqual(
                [(d.vid, d.name) for d in devices], [("0e8d", ""), ("1234", "Acme WLAN Adapter"), ("0e8d", "")]
            )
            self.assertEqual({(d.interface, d.driver) for d in devices}, {(None, None)})
            (named / "1-2:1.0" / "net" / "wlx9").mkdir(parents=True)  # an interface, but no driver link
            self.assertEqual([(d.interface, d.driver) for d in self.scan(root, lsusb)][1], ("wlx9", None))


class ServiceCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        root = isolate_paths(self)
        as_root(self)
        self.root = root
        for name in (
            "SYSTEMD_PACKAGED_UNIT",
            "SYSTEMD_LOCAL_UNIT",
            "SLEEP_HOOK",
            "PM_SLEEP_HOOK",
            "OPENRC_SCRIPT",
            "RUNIT_DIR",
        ):
            p = mock.patch.object(service, name, root / "svc" / name.lower())
            p.start()
            self.addCleanup(p.stop)
        dirs = mock.patch.object(service, "RUNIT_SERVICE_DIRS", (root / "runsvdir",))
        dirs.start()
        self.addCleanup(dirs.stop)
        quiet = ExitStack()
        quiet.enter_context(redirect_stdout(io.StringIO()))
        quiet.enter_context(redirect_stderr(io.StringIO()))
        self.addCleanup(quiet.close)
        self.sh = FakeShell().install(self)

    def enable(self, init: str) -> int:
        with (
            mock.patch.object(service, "detect_init", return_value=init),
            mock.patch.object(service, "twinfi_binary", return_value="/opt/twinfi/bin/twinfi"),
        ):
            return service.cmd_enable(Args())

    def disable(self, init: str) -> int:
        with mock.patch.object(service, "detect_init", return_value=init):
            return service.cmd_disable(Args())

    def test_systemd_local_install(self) -> None:
        self.assertEqual(self.enable("systemd"), 0)
        unit = service.SYSTEMD_LOCAL_UNIT.read_text()
        self.assertIn("ExecStart=/opt/twinfi/bin/twinfi run --wait-sta 30", unit)
        self.assertTrue(self.sh.called("systemctl", "enable", "--now", "twinfi.service"))
        self.assertIn("/opt/twinfi/bin/twinfi", service.SLEEP_HOOK.read_text())
        self.disable("systemd")
        self.assertFalse(service.SYSTEMD_LOCAL_UNIT.exists())

    def keeping(self, init: str, running: bool = True) -> Tuple[List[bool], mock.MagicMock]:
        """Disable with a hotspot up; returns whether the marker was there while the service stopped."""
        seen: List[bool] = []
        stop = {"systemd": ("systemctl", "disable"), "openrc": ("rc-service",), "runit": ("sv",)}[init]

        def stopping(argv: List[str]) -> shell_result:
            seen.append(paths.KEEP_MARKER.exists())
            return shell_result(argv, 0, "", "")

        self.sh.on(*stop, fn=stopping)
        with (
            mock.patch.object(paths, "KEEP_MARKER", self.root / "run" / "keep-hotspot"),
            mock.patch.object(hotspot_service, "current", return_value=object() if running else None),
            mock.patch.object(guard, "active", return_value=False),
            mock.patch.object(guard, "launch", return_value=True) as launch,
            mock.patch.object(service, "twinfi_binary", return_value="/usr/bin/twinfi"),
        ):
            self.disable(init)
            self.assertFalse(paths.KEEP_MARKER.exists())
        return seen, launch

    def test_disable_keeps_the_running_hotspot(self) -> None:
        seen, launch = self.keeping("systemd")
        self.assertEqual(seen, [True])
        launch.assert_called_once()  # the watcher `twinfi start` uses takes over

    def test_disable_without_a_hotspot_just_stops_the_service(self) -> None:
        seen, launch = self.keeping("systemd", running=False)
        self.assertEqual(seen, [False])
        launch.assert_not_called()

    def test_disable_keeps_the_hotspot_on_openrc_and_runit(self) -> None:
        self.assertEqual(self.keeping("openrc")[0], [True])
        (self.root / "runsvdir").mkdir()
        self.enable("runit")
        self.assertEqual(self.keeping("runit")[0], [True])

    def test_systemd_packaged_unit_is_not_shadowed(self) -> None:
        service.SYSTEMD_PACKAGED_UNIT.parent.mkdir(parents=True, exist_ok=True)
        service.SYSTEMD_PACKAGED_UNIT.write_text("x")
        with (
            mock.patch.object(service, "detect_init", return_value="systemd"),
            mock.patch.object(service, "twinfi_binary", return_value=service.PACKAGED_BINARY),
        ):
            service.cmd_enable(Args())
        self.assertFalse(service.SYSTEMD_LOCAL_UNIT.exists())

    def nix(self, in_profile: str = "") -> str:
        """Run twinfi from the Nix store; ``in_profile``: that version is in root's default profile."""
        run_from = paths.NIX_STORE / "a-twinfi/bin/twinfi"
        for version in ("a-twinfi", "b-twinfi"):
            (paths.NIX_STORE / version / "bin").mkdir(parents=True)
            (paths.NIX_STORE / version / "bin/twinfi").touch()
        if in_profile:
            paths.NIX_PROFILE.parent.mkdir(parents=True)
            paths.NIX_PROFILE.symlink_to(paths.NIX_STORE / in_profile)
        binary = mock.patch.object(service, "twinfi_binary", return_value=str(run_from))
        binary.start()
        self.addCleanup(binary.stop)
        return str(paths.NIX_PROFILE / "bin/twinfi")

    def test_a_file_that_stays_names_the_nix_profile(self) -> None:
        """The path in the store is of one version: gone after an update and a clean-up."""
        stable = self.nix(in_profile="a-twinfi")
        with (
            mock.patch.object(fsutil, "only_root_can_replace", return_value=True) as checked,
            mock.patch.object(service, "detect_init", return_value="systemd"),
        ):
            service.cmd_enable(Args())
        checked.assert_called_once_with(Path(stable))
        for file in (service.SYSTEMD_LOCAL_UNIT, service.SLEEP_HOOK):
            self.assertIn(stable, file.read_text())
            self.assertNotIn(str(paths.NIX_STORE), file.read_text())

    def test_nothing_stays_without_a_nix_profile_of_roots(self) -> None:
        self.nix()
        self.refused_from_nix(only_root=True)

    def test_another_twinfi_in_the_nix_profile(self) -> None:
        self.nix(in_profile="b-twinfi")
        self.refused_from_nix(only_root=True)

    def test_a_nix_profile_a_user_can_change(self) -> None:
        """Root would run whatever that user puts there."""
        self.nix(in_profile="a-twinfi")
        self.refused_from_nix(only_root=False)

    def refused_from_nix(self, only_root: bool) -> None:
        with (
            mock.patch.object(fsutil, "only_root_can_replace", return_value=only_root),
            mock.patch.object(service, "detect_init", return_value="systemd"),
            self.assertRaises(TwinfiError) as raised,
        ):
            service.cmd_enable(Args())
        self.assertIn(f"--profile {paths.NIX_PROFILE}", " ".join(raised.exception.hints))
        self.assertFalse(service.SYSTEMD_LOCAL_UNIT.exists() or service.SLEEP_HOOK.exists())
        self.assertEqual(self.sh.calls, [])

    def test_schedule_and_restore_need_a_path_that_stays_too(self) -> None:
        self.nix()
        with (
            mock.patch("twinfi_cli.cmd.schedule.detect_init", return_value="systemd"),
            self.assertRaises(TwinfiError),
        ):
            schedule_cmd.cmd_schedule(Args(window="08:00-23:00", days="daily"))
        with mock.patch.object(backup, "detect_init", return_value="systemd"):
            notes = backup.restore_schedule({"on": "08:00", "off": "23:00", "days": "daily"}, service.lasting_binary)
        self.assertIn("Nix store", " ".join(notes))
        self.assertFalse(paths.SYSTEMD_UNIT_DIR.exists())

    def test_nixos_says_where_its_timers_go(self) -> None:
        """There twinfi is always in the store, and no profile would help."""
        self.nix()
        paths.NIXOS.touch()
        with (
            mock.patch("twinfi_cli.cmd.schedule.detect_init", return_value="systemd"),
            mock.patch.object(backup, "detect_init", return_value="systemd"),
        ):
            with self.assertRaisesRegex(TwinfiError, "system's configuration"):
                schedule_cmd.cmd_schedule(Args(window="08:00-23:00", days="daily"))
            notes = backup.restore_schedule({"on": "08:00", "off": "23:00", "days": "daily"}, service.lasting_binary)
        self.assertIn("system's configuration", " ".join(notes))

    def test_nixos_decides_in_its_configuration(self) -> None:
        """/etc/systemd/system is part of the system there: read-only, and replaced as a whole."""
        paths.NIXOS.touch()
        unit = service.SYSTEMD_LOCAL_UNIT
        unit.parent.mkdir(parents=True)
        unit.write_text("NixOS's")
        for wanted, change in (("true", self.enable), ("false", self.disable)):
            with self.assertRaises(TwinfiError) as raised:
                change("systemd")
            self.assertIn(f"programs.twinfi.startAtBoot = {wanted};", " ".join(raised.exception.hints))
        self.assertEqual(self.sh.calls, [])
        service.disable_boot_service()  # `twinfi uninstall`: it must not start the hotspot again
        self.assertTrue(self.sh.called("systemctl", "stop", "twinfi.service"))
        self.assertFalse(self.sh.called("systemctl", "disable"))
        self.assertEqual(unit.read_text(), "NixOS's")

    def test_openrc(self) -> None:
        service.PM_SLEEP_HOOK.parent.mkdir(parents=True, exist_ok=True)
        paths.ensure_run_dir()
        paths.STOP_REQUEST.write_text("")
        self.enable("openrc")
        self.assertFalse(paths.STOP_REQUEST.exists())  # a watcher that waits after a stop goes on
        self.assertIn('command="/opt/twinfi/bin/twinfi"', service.OPENRC_SCRIPT.read_text())
        # Gentoo's and Alpine's names for it: `need` with one that isn't there would refuse the start.
        self.assertRegex(service.OPENRC_SCRIPT.read_text(), r"(?m)^    want NetworkManager networkmanager$")
        self.assertTrue(self.sh.called("rc-update", "add", "twinfi", "default"))
        self.assertTrue(service.PM_SLEEP_HOOK.exists())
        self.disable("openrc")
        self.assertFalse(service.OPENRC_SCRIPT.exists())
        self.assertFalse(service.PM_SLEEP_HOOK.exists())

    def test_runit(self) -> None:
        (self.root / "runsvdir").mkdir()
        self.enable("runit")
        self.assertTrue((self.root / "runsvdir" / "twinfi").is_symlink())
        self.disable("runit")
        self.assertFalse((self.root / "runsvdir" / "twinfi").exists())

    def test_runit_turned_on_again_at_once(self) -> None:
        """runsvdir looks every 5 seconds: before that the old runsv is still there, and was told to stay down."""
        sh = FakeShell(["sv"]).install(self)
        (service.RUNIT_SERVICE_DIRS[0]).mkdir(exist_ok=True)
        self.enable("runit")
        self.disable("runit")
        self.enable("runit")
        told = [call[-2] for call in sh.matching("sv")]
        self.assertEqual(told, ["up", "down", "up"])

    def test_runit_without_service_dir(self) -> None:
        from twinfi_cli.core.errors import TwinfiError

        with self.assertRaises(TwinfiError):
            self.enable("runit")

    def test_unknown_init(self) -> None:
        from twinfi_cli.core.errors import TwinfiError

        with self.assertRaises(TwinfiError):
            self.enable("unknown")
        self.assertEqual(self.disable("unknown"), 0)

    def test_helpers(self) -> None:
        self.assertIn(autostart.detect_init(), ("systemd", "openrc", "runit", "unknown"))
        self.assertIn("[Service]", service.data_file("twinfi.service"))
        with mock.patch("sys.argv", ["/x/y/twinfi"]), mock.patch("os.access", return_value=True):
            self.assertEqual(service.twinfi_binary(), "/x/y/twinfi")
        with mock.patch("sys.argv", ["python -m"]):
            self.assertEqual(service.twinfi_binary(), service.PACKAGED_BINARY)

    def test_usr_sbin_is_usr_bin(self) -> None:
        """Fedora 42 and later: the packaged service is still the one to enable."""
        with (
            mock.patch("sys.argv", ["/usr/sbin/twinfi"]),
            mock.patch("os.path.realpath", return_value=service.PACKAGED_BINARY),
        ):
            self.assertEqual(service.twinfi_binary(), service.PACKAGED_BINARY)


if __name__ == "__main__":
    unittest.main()
