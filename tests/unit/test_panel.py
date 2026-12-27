"""The desktop panel's toggles (panel/): their shared logic, run by node or gjs, and what is installed."""

import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List

from tests import documents
from twinfi_gui.backend import first_error, pkexec_failure

ROOT = Path(__file__).resolve().parents[2]
PANEL = ROOT / "panel"
if not PANEL.exists():
    # Distribution package builds (e.g. Debian's pybuild) copy only the package and tests.
    raise unittest.SkipTest("panel/ is not part of this tree")

RUNTIME: List[str] = next(([tool, *args] for tool, *args in (["node"], ["gjs", "-m"]) if shutil.which(tool)), [])
UUID = "twinfi@krotrn.github.io"
PLASMOID = "com.github.twinfi.plasma"


def js(body: str, **values: object) -> object:
    """Run ``body`` with the module as ``logic`` and ``values`` as constants; what it gives to ``out``."""
    constants = "".join(f"const {name} = {json.dumps(value)};\n" for name, value in values.items())
    source = (
        f"import * as logic from {json.dumps((PANEL / 'logic.mjs').as_uri())};\n"
        f"const out = value => (globalThis.print ?? console.log)(JSON.stringify(value));\n{constants}{body}\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "test.mjs"
        script.write_text(source, encoding="utf-8")
        proc = subprocess.run([*RUNTIME, str(script)], capture_output=True, text=True, timeout=30, check=False)
    if proc.returncode != 0:
        raise AssertionError(proc.stderr)
    result: object = json.loads(proc.stdout)
    return result


# A stand-in for the shell: `ran` has each command, finished by calling its `done`.
DESKTOP = """
const ran = [], shown = [], news = [];
const hotspot = new logic.Hotspot({
    run: (argv, done) => ran.push({argv, done}),
    show: view => shown.push(view),
    notify: (title, text) => news.push([title, text]),
});
const commands = () => ran.map(({argv}) => argv.join(' '));
"""


@unittest.skipUnless(RUNTIME, "needs node or gjs")
class ViewTests(unittest.TestCase):
    def view(self, stdout: str, busy: str = "", code: int = 0) -> object:
        return js("out(logic.view(logic.readStatus(code, stdout), busy));", stdout=stdout, busy=busy, code=code)

    def running(self, devices: int) -> str:
        clients = [documents.client(f"02:00:00:00:00:0{i}") for i in range(devices)]
        return json.dumps(documents.status(hotspot=documents.hotspot(ssid="Home"), clients=clients))

    def test_on_says_the_name_and_how_many_devices(self) -> None:
        for count, tile, devices in (
            (0, "Home", "No devices connected"),
            (1, "1 device · Home", "1 device connected"),
            (3, "3 devices · Home", "3 devices connected"),
        ):
            with self.subTest(count=count):
                self.assertEqual(
                    self.view(self.running(count)),
                    {
                        "on": True,
                        "busy": False,
                        "icon": "com.github.twinfi.Gtk-symbolic",
                        "name": "Home",
                        "tile": tile,
                        "detail": devices,
                    },
                )

    def test_off(self) -> None:
        self.assertEqual(
            self.view(json.dumps(documents.status())),
            {
                "on": False,
                "busy": False,
                "icon": "com.github.twinfi.Gtk-off-symbolic",
                "name": "Hotspot",
                "tile": "Off",
                "detail": "Off",
            },
        )

    def test_a_status_that_cannot_be_read_is_not_off(self) -> None:
        for code, stdout in ((1, ""), (0, ""), (0, "not json"), (0, "null"), (0, "[]"), (0, "{}")):
            with self.subTest(code=code, stdout=stdout):
                self.assertEqual(
                    self.view(stdout, code=code),
                    {
                        "on": False,
                        "busy": False,
                        "icon": "com.github.twinfi.Gtk-error-symbolic",
                        "name": "Hotspot",
                        "tile": "Status unavailable",
                        "detail": "Status unavailable",
                    },
                )

    def test_busy_says_what_is_happening(self) -> None:
        for stdout, busy, text in (
            (json.dumps(documents.status()), "start", "Starting…"),
            (self.running(2), "stop", "Stopping…"),
        ):
            with self.subTest(busy=busy):
                view = self.view(stdout, busy)
                assert isinstance(view, dict)
                self.assertEqual((view["busy"], view["tile"], view["detail"]), (True, text, text))


@unittest.skipUnless(RUNTIME, "needs node or gjs")
class FailureTests(unittest.TestCase):
    def failure(self, code: int, stderr: str, stdout: str = "") -> object:
        return js("out(logic.failure(code, stdout, stderr));", code=code, stdout=stdout, stderr=stderr)

    def test_the_first_error_line_as_in_the_app(self) -> None:
        for stderr in (
            "\n  ✘  This card can't run a hotspot next to Wi-Fi.\n",
            "  \x1b[31m✘\x1b[0m  Coloured\n",
            "  ⚠  Cleaning up a hotspot that stopped unexpectedly.\n  →  Starting\n  ✘  The real one.\n",
            "  ⚠  Only a warning\n",
            "plain\n",
            "x" * 300,
            "",
        ):
            with self.subTest(stderr=stderr):
                self.assertEqual(self.failure(1, stderr), first_error(stderr))

    def test_with_what_the_cli_says_about_it(self) -> None:
        """Why no method works is only there."""
        for hint in ("     → hostapd: no.", "     hostapd: no."):
            stderr = f"  ⚠  Warned\n     → of this\n  ✘  Could not start the hotspot.\n{hint}\n     → nmcli: neither.\n"
            with self.subTest(hint=hint):
                self.assertEqual(self.failure(1, stderr), "Could not start the hotspot. hostapd: no. nmcli: neither.")
        self.assertEqual(self.failure(1, "  ✘  No.\n  →  Another message\n"), "No.")
        self.assertLessEqual(len(str(self.failure(1, "  ✘  No.\n" + "     why\n" * 200))), 400)

    def test_pkexec_failures_as_in_the_app(self) -> None:
        for code, stderr in (
            (127, "Error executing command as another user: Not authorized\n"),
            (127, ""),
            (127, "Error executing command as another user: No authentication agent found.\n"),
        ):
            with self.subTest(stderr=stderr):
                self.assertEqual(self.failure(code, stderr), pkexec_failure(code, stderr))

    def test_closing_the_password_dialog_is_not_a_failure(self) -> None:
        dismissed = "Error executing command as another user: Request dismissed\n"
        self.assertEqual(self.failure(126, dismissed), "")
        self.assertEqual(self.failure(0, "  ⚠  A warning\n"), "")

    def test_an_error_only_on_stdout(self) -> None:
        self.assertEqual(self.failure(1, "", "  ✘  Said here\n"), "Said here")


@unittest.skipUnless(RUNTIME, "needs node or gjs")
class HotspotTests(unittest.TestCase):
    """What the toggle runs, and when."""

    OFF = json.dumps(documents.status())
    ON = json.dumps(documents.status(hotspot=documents.hotspot(ssid="Home")))

    def play(self, body: str) -> object:
        return js(DESKTOP + body, OFF=self.OFF, ON=self.ON)

    def test_a_click_starts_it_and_the_next_one_stops_it(self) -> None:
        got = self.play("""
            hotspot.refresh();
            ran[0].done(0, OFF, '');
            hotspot.toggle();
            ran[1].done(0, '', '');
            ran[2].done(0, ON, '');
            hotspot.toggle();
            out([commands(), shown.map(({tile}) => tile), news]);
        """)
        status = "/usr/bin/twinfi status --json"
        self.assertEqual(
            got,
            [
                [status, "pkexec /usr/bin/twinfi start", status, "pkexec /usr/bin/twinfi stop"],
                ["Off", "Starting…", "Home", "Stopping…"],
                [],
            ],
        )

    def test_clicks_while_busy_do_nothing(self) -> None:
        got = self.play("""
            hotspot.refresh();
            ran[0].done(0, OFF, '');
            hotspot.toggle();
            hotspot.toggle();
            ran[1].done(0, '', '');
            hotspot.toggle();  // the new status isn't known yet: start or stop?
            out(commands().filter(command => command.startsWith('pkexec')));
        """)
        self.assertEqual(got, ["pkexec /usr/bin/twinfi start"])

    def test_without_a_password_where_the_user_turned_that_on(self) -> None:
        got = self.play(
            """
            hotspot.refresh();
            ran[0].done(0, NO_PASSWORD, '');
            hotspot.toggle();
            out(commands().at(-1));
        """.replace("NO_PASSWORD", repr(json.dumps(documents.status(without_asking=True))))
        )
        self.assertEqual(got, "pkexec /usr/bin/twinfi-everyday start")

    def test_nothing_is_started_before_the_first_status(self) -> None:
        """A running hotspot would be started again."""
        self.assertEqual(self.play("hotspot.refresh(); hotspot.toggle(); out(commands().length);"), 1)

    def test_a_failure_is_news(self) -> None:
        got = self.play("""
            hotspot.refresh();
            ran[0].done(0, OFF, '');
            hotspot.toggle();
            ran[1].done(1, '', '  ✘  No Wi-Fi card.\\n     Plug one in.\\n');
            ran[2].done(0, OFF, '');
            out([news, shown.at(-1).tile]);
        """)
        self.assertEqual(got, [[["Couldn't start the hotspot", "No Wi-Fi card. Plug one in."]], "Off"])

    def test_a_click_without_a_status_reads_it_again(self) -> None:
        """The hotspot may run: a start would ask for a password, and fail."""
        got = self.play("""
            hotspot.refresh();
            ran[0].done(1, '', '');
            hotspot.toggle();
            ran[1].done(0, ON, '');
            hotspot.toggle();
            out(commands());
        """)
        status = "/usr/bin/twinfi status --json"
        self.assertEqual(got, [status, status, "pkexec /usr/bin/twinfi stop"])

    def test_a_change_during_a_read_is_read_after_it(self) -> None:
        """One read at a time, and the older answer isn't shown."""
        got = self.play("""
            hotspot.refresh();
            hotspot.refresh();
            hotspot.refresh();
            const before = ran.length;
            ran[0].done(0, OFF, '');
            const after = ran.length;
            ran[1].done(0, ON, '');
            out([before, after, ran.length, shown.map(({tile}) => tile)]);
        """)
        self.assertEqual(got, [1, 2, 2, ["Home"]])

    def test_a_slow_read_is_not_put_off_by_the_poll(self) -> None:
        got = self.play("""
            hotspot.poll();
            hotspot.poll();
            ran[0].done(0, OFF, '');
            out([ran.length, shown.map(({tile}) => tile)]);
        """)
        self.assertEqual(got, [1, ["Off"]])

    def test_a_status_read_while_it_starts_does_not_end_the_wait(self) -> None:
        got = self.play("""
            hotspot.refresh();
            ran[0].done(0, OFF, '');
            hotspot.toggle();
            hotspot.refresh();
            ran[2].done(0, ON, '');
            out(shown.at(-1));
        """)
        assert isinstance(got, dict)
        self.assertEqual((got["on"], got["busy"], got["tile"]), (True, True, "Starting…"))

    def test_nothing_happens_once_closed(self) -> None:
        got = self.play("""
            hotspot.refresh();
            ran[0].done(0, OFF, '');
            hotspot.toggle();
            hotspot.close();
            ran[1].done(1, '', 'error');
            hotspot.refresh();
            hotspot.toggle();
            out([ran.length, shown.length, news]);
        """)
        self.assertEqual(got, [2, 2, []])


class InstallTests(unittest.TestCase):
    def test_everything_goes_where_the_desktops_look(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run([PANEL / "install.sh", tmp], check=True)
            found = {str(path.relative_to(tmp)) for path in Path(tmp).rglob("*") if path.is_file()}
            modes = {path.stat().st_mode & 0o777 for path in Path(tmp).rglob("*") if path.is_file()}
        self.assertEqual(
            found,
            {
                f"gnome-shell/extensions/{UUID}/metadata.json",
                f"gnome-shell/extensions/{UUID}/extension.js",
                f"gnome-shell/extensions/{UUID}/logic.mjs",
                f"plasma/plasmoids/{PLASMOID}/metadata.json",
                f"plasma/plasmoids/{PLASMOID}/contents/ui/main.qml",
                f"plasma/plasmoids/{PLASMOID}/contents/ui/logic.mjs",
            },
        )
        self.assertEqual(modes, {0o644})

    def test_each_is_known_by_the_name_of_its_directory(self) -> None:
        gnome: Dict[str, object] = json.loads((PANEL / "gnome" / "metadata.json").read_text())
        plasma: Dict[str, Dict[str, object]] = json.loads((PANEL / "plasma" / "metadata.json").read_text())
        self.assertEqual((gnome["uuid"], plasma["KPlugin"]["Id"]), (UUID, PLASMOID))

    def test_the_logic_is_plain_enough_for_qml(self) -> None:
        """Newer JavaScript is a syntax error there, and the widget doesn't load."""
        self.assertNotRegex((PANEL / "logic.mjs").read_text().split("\nconst ", 1)[1], r"catch \{|\basync\b|\.#|\.\.\.")

    def test_off_until_turned_on(self) -> None:
        plasma: Dict[str, Dict[str, object]] = json.loads((PANEL / "plasma" / "metadata.json").read_text())
        self.assertNotIn("EnabledByDefault", plasma["KPlugin"])

    def test_they_run_the_twinfi_that_was_installed_with_them(self) -> None:
        """The one the polkit rule names, not the first in $PATH, which could be the user's own file."""
        for args, twinfi in (([], "/usr/bin/twinfi"), (["/usr/local/bin/twinfi"], "/usr/local/bin/twinfi")):
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmp:
                subprocess.run([PANEL / "install.sh", tmp, *args], check=True)
                copies = [path.read_text() for path in Path(tmp).rglob("logic.mjs")]
                self.assertEqual(len(copies), 2)
                for copy in copies:
                    self.assertEqual(re.findall(r"'(/.*/twinfi)'", copy), [twinfi])

    def test_the_source_install_adds_and_removes_them(self) -> None:
        script = (ROOT / "install.sh").read_text()
        self.assertIn('"$SRC/panel/install.sh" /usr/share "$BIN/twinfi"\n', script)
        uninstall = re.search(r"^uninstall\(\) \{.*?^\}$", script, re.MULTILINE | re.DOTALL)
        assert uninstall is not None, "install.sh has no uninstall function"
        for where in (f"/usr/share/gnome-shell/extensions/{UUID}", f"/usr/share/plasma/plasmoids/{PLASMOID}"):
            self.assertIn(where, uninstall.group())


if __name__ == "__main__":
    unittest.main()
