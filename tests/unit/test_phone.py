"""The page for phones, from the side that may do things: who may ask, and for what."""

from __future__ import annotations

import errno
import io
import json
import os
import signal
import socket
import tempfile
import threading
import time
import unittest
import unittest.mock as mock
from contextlib import redirect_stderr
from datetime import date, timedelta
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence, cast

from tests import documents
from tests.support import as_root, isolate_paths
from twinfi_cli.cmd.registry import build_parser
from twinfi_cli.config import model, store
from twinfi_cli.config.everyday import is_everyday
from twinfi_cli.core import lock, paths, shell
from twinfi_cli.core.errors import SetupError, TwinfiError, UsageError
from twinfi_cli.net import phoneweb
from twinfi_cli.services import phone, phoneacts
from twinfi_cli.services.phone import Desk
from twinfi_cli.state import HotspotState

PHONE, OTHER, TV = "aa:bb:cc:dd:ee:ff", "aa:bb:cc:dd:ee:01", "aa:bb:cc:dd:ee:02"
PASSWORD = "correct horse"


class DeskTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)
        self.now = 1000.0
        self.ran: List[List[str]] = []
        self.result = shell.Result([], 0, "  ✔  Done\n", "")
        phone.save(on=True, devices=[PHONE])
        phone.set_password(PASSWORD)
        status = documents.status(
            hotspot=documents.hotspot(),
            clients=[documents.client(mac=PHONE), documents.client(mac=TV, name="TV", hostname="tv")],
        )
        patcher = mock.patch("twinfi_cli.services.hotspot.status", return_value=status)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.launched: List[List[str]] = []
        self.desk = Desk(self.run_twinfi, lambda argv: self.launched.append(list(argv)), clock=lambda: self.now)

    def run_twinfi(self, argv: Sequence[str]) -> shell.Result:
        self.ran.append(list(argv))
        return self.result

    def ask(self, op: str, mac: str = PHONE, **more: object) -> Dict[str, object]:
        return self.desk.answer({"op": op, "mac": mac, **more})

    def log_in(self, mac: str = PHONE) -> str:
        return str(self.ask("login", mac, password=PASSWORD)["token"])

    def refused(self, answer: Mapping[str, object], code: int) -> str:
        self.assertEqual(answer.get("code"), code, answer)
        self.assertNotIn("devices", answer)
        return str(answer["error"])

    def test_only_devices_you_allow(self) -> None:
        self.assertEqual(self.ask("knock"), {"ok": True})
        self.refused(self.ask("knock", OTHER), 403)
        self.refused(self.ask("login", OTHER, password=PASSWORD), 403)
        token = self.log_in()
        phone.save(on=True, devices=[OTHER])  # taken off the list: at once, not at its next login
        self.refused(self.ask("status", token=token), 403)
        phone.save(on=False, devices=[PHONE])
        self.refused(self.ask("status", token=token), 403)

    def test_only_with_the_password(self) -> None:
        self.refused(self.ask("status"), 401)
        self.refused(self.ask("status", token="x"), 401)
        self.refused(self.ask("login", password="wrong"), 401)
        for odd in (None, 5, ["x"], "x" * 5000, "\ud800"):
            self.refused(self.ask("login", password=odd), 401)
            self.now += phone.LONGEST_WAIT
        self.assertEqual(self.ran, [])
        self.assertIn("devices", self.ask("status", token=self.log_in()))

    def test_a_session_is_one_phones_and_ends(self) -> None:
        token = self.log_in()
        phone.save(on=True, devices=[PHONE, OTHER])
        self.refused(self.ask("status", OTHER, token=token), 401)
        self.now += phone.SESSION_SECONDS + 1
        self.refused(self.ask("status", token=token), 401)
        token = self.log_in()
        self.ask("logout", token=token)
        self.refused(self.ask("status", token=token), 401)
        token = self.log_in()
        phone.set_password("another password")
        self.refused(self.ask("status", token=token), 401)

    def test_old_sessions_make_room(self) -> None:
        tokens = [self.log_in() for _ in range(phone.SESSIONS_EACH + 1)]
        self.refused(self.ask("status", token=tokens[0]), 401)
        self.assertIn("devices", self.ask("status", token=tokens[-1]))

    def test_guessing_gets_slow(self) -> None:
        phone.save(on=True, devices=[PHONE, OTHER])
        for _ in range(phone.FREE_TRIES):
            self.refused(self.ask("login", password="wrong"), 401)
        with mock.patch.object(phone, "is_password") as check:
            self.assertIn("30 s", self.refused(self.ask("login", password=PASSWORD), 429))  # also the right one
        check.assert_not_called()
        self.log_in(OTHER)  # another phone isn't kept out by it
        self.now += 31
        self.refused(self.ask("login", password="wrong"), 401)
        self.assertIn("60 s", self.refused(self.ask("login", password=PASSWORD), 429))
        self.now += 61
        self.log_in()
        self.refused(self.ask("login", password="wrong"), 401)  # starts again

    def test_what_it_tells(self) -> None:
        answer = self.ask("status", token=self.log_in())
        devices = cast(List[Dict[str, object]], answer["devices"])
        self.assertEqual([(d["mac"], d["you"]) for d in devices], [(PHONE, True), (TV, False)])
        self.assertEqual(devices[1]["name"], "TV")
        self.assertNotIn("password", json.dumps(answer))

    def test_actions(self) -> None:
        token = self.log_in()
        for action, argv in (
            ("pause", ["clients", "pause", TV]),
            ("resume", ["clients", "resume", TV]),
            ("block", ["clients", "disconnect", "--block", TV]),
            ("unblock", ["clients", "unblock", TV]),
        ):
            with self.subTest(action):
                self.assertEqual(self.ask("act", token=token, action=action, device=TV), {"message": "Done"})
                self.assertEqual(self.ran[-1], argv)

    def test_a_device_is_called_by_its_name(self) -> None:
        self.result = shell.Result([], 0, f"  ✔  Paused {TV}: it has no internet until you resume it\n", "")
        answer = self.ask("act", token=self.log_in(), action="pause", device=TV)
        self.assertEqual(answer["message"], "Paused TV: it has no internet until you resume it")

    def test_nothing_else(self) -> None:
        token = self.log_in()
        for action, device in (("stop", TV), ("pause", "--help"), ("pause", "x; y"), ("pause", OTHER), (None, None)):
            with self.subTest(action=action, device=device):
                self.refused(self.ask("act", token=token, action=action, device=device), 400)
        self.assertIn("this phone", self.refused(self.ask("act", token=token, action="block", device=PHONE), 400))
        self.refused(self.ask("shutdown", token=token), 400)
        self.refused(self.desk.answer({"op": ["status"], "mac": 5}), 403)
        self.assertEqual(self.ran, [])

    def test_every_setting_reaches_a_command_that_knows_it(self) -> None:
        """And nothing as the phone wrote it."""
        token = self.log_in()
        for device, action, value, argv in (
            (TV, "name", " -x; reboot ", ["clients", "name", "--", TV, "-x; reboot"]),
            (TV, "name", "", ["clients", "name", "--", TV]),
            (TV, "limit", "8000", ["clients", "limit", TV, "8000"]),
            (TV, "limit", "", ["clients", "unlimit", TV]),
            (TV, "cap", "1500", ["clients", "cap", TV, "1500MB"]),
            (TV, "cap", "0", ["clients", "cap", TV, "off"]),
            (TV, "cap", "", ["clients", "uncap", TV]),
            (TV, "screentime", "90", ["clients", "screentime", TV, "90m"]),
            (TV, "screentime", "", ["clients", "screentime", TV, "off"]),
            (TV, "block_site", "TikTok", ["sites", "block", "--device", TV, "--", "tiktok"]),
            (TV, "unblock_site", "tiktok", ["sites", "unblock", "--device", TV, "--", "tiktok"]),
            (None, "block_site", "https://www.Example.com/x", ["sites", "block", "--", "example.com"]),
            (None, "unblock_site", "example.com", ["sites", "unblock", "--", "example.com"]),
            (None, "block_ads", None, ["sites", "ads", "on"]),
            (None, "allow_ads", None, ["sites", "ads", "off"]),
            (None, "guest_off", None, ["guest", "off"]),
            (None, "vpn_off", None, ["vpn", "off"]),
            (None, "vpn_all", None, ["vpn", "on", "--all"]),
            (None, "vpn_only", f"{TV},{PHONE},{TV}", ["vpn", "on", "--only", TV, PHONE]),
        ):
            with self.subTest(action=action, value=value):
                answer = self.ask("act", token=token, action=action, device=device, value=value)
                self.assertEqual(answer, {"message": "Done"})
                self.assertEqual(self.ran[-1], argv)
                build_parser().parse_args(argv)
                self.assertTrue(is_everyday(argv), "more than the app may do without a password")

    def test_values_that_are_none(self) -> None:
        token = self.log_in()
        for device, action, value, code in (
            (TV, "limit", "fast", 500),
            (TV, "limit", "--help", 500),
            (TV, "cap", "-5", 500),
            (TV, "screentime", "9999", 500),
            (TV, "name", "x" * 200, 500),
            (TV, "name", "a\nb", 500),
            (None, "block_site", "--device", 500),
            (None, "block_site", "all", 500),
            (None, "vpn_only", "", 400),
            (None, "vpn_only", f"{TV},--all", 400),
            (None, "vpn_only", OTHER, 400),
            (None, "pause", "", 400),
            (None, ["guest_off"], "", 400),
            (TV, "vpn_off", "", 400),
        ):
            with self.subTest(action=action, value=value):
                self.refused(self.ask("act", token=token, action=action, device=device, value=value), code)
        self.assertEqual(self.ran, [])

    def test_a_device_chosen_for_the_vpn_may_be_away(self) -> None:
        """Else the page couldn't change the others without losing it."""
        status = documents.status(hotspot=documents.hotspot(), vpn=documents.vpn(devices=[OTHER]))
        with mock.patch("twinfi_cli.services.hotspot.status", return_value=status):
            token = self.log_in()
            shown = cast(Dict[str, object], self.ask("status", token=token)["vpn"])
            self.assertEqual(shown["devices"], [{"mac": OTHER, "name": OTHER}])
            self.ask("act", token=token, action="vpn_only", value=OTHER)
        self.assertEqual(self.ran, [["vpn", "on", "--only", OTHER]])

    def test_stopping_needs_the_password_again(self) -> None:
        token = self.log_in()
        for action in ("stop", "restart"):
            self.refused(self.ask("power", token=token, action=action), 403)
            self.refused(self.ask("power", token=token, action=action, password="wrong"), 403)
        self.refused(self.ask("power", token=token, action="uninstall", password=PASSWORD), 400)
        self.refused(self.ask("power", action="stop", password=PASSWORD), 401)
        self.assertEqual(self.launched, [])
        self.assertIn("restarts", str(self.ask("power", token=token, action="restart", password=PASSWORD)["message"]))
        self.assertIn("stops", str(self.ask("power", token=token, action="stop", password=PASSWORD)["message"]))
        self.assertEqual((self.launched, self.ran), ([["restart"], ["stop"]], []))

    def test_usage(self) -> None:
        today = date.today()
        old, now = (today - timedelta(days=phoneacts.USAGE_DAYS)).isoformat(), today.isoformat()
        history = {old: {TV: 99}, now: {TV: 5, OTHER: 7}, (today - timedelta(days=1)).isoformat(): {TV: 3}}
        self.result = shell.Result([], 0, json.dumps(history), "")
        answer = self.ask("usage", token=self.log_in())
        days = cast(List[str], answer["days"])
        self.assertEqual((len(days), days[-1]), (phoneacts.USAGE_DAYS, now))
        devices = cast(List[Dict[str, object]], answer["devices"])
        self.assertEqual(
            [(d["name"], cast(List[int], d["bytes"])[-2:]) for d in devices], [("TV", [3, 5]), (OTHER, [0, 7])]
        )
        self.assertEqual(sum(cast(List[int], devices[0]["bytes"])), 8)  # not what is older
        self.result = shell.Result([], 0, "junk", "")
        self.refused(self.ask("usage", token=self.log_in()), 500)

    def test_why_it_is_slow(self) -> None:
        finding = {"cause": "band", "title": "On 2.4 GHz", "detail": "It is slower.", "fix": "Use 5 GHz."}
        document = {"active": True, "findings": [{**finding, "device": None, "settings": {"band": "a"}}], "speed": None}
        self.result = shell.Result([], 0, json.dumps(document), "")
        token = self.log_in()
        answer = self.ask("slow", token=token)
        self.assertEqual(answer["findings"], [{key: finding[key] for key in ("title", "detail", "fix")}])
        document["speed"] = {"internet_mbps": 41.5, "devices": {}, "problem": None}
        self.result = shell.Result([], 0, json.dumps(document), "")
        self.assertEqual(self.ask("slow", token=token, action="speed")["internet_mbps"], 41.5)
        self.assertEqual(self.ran, [["why-slow", "--json"], ["why-slow", "--json", "--speed"]])
        self.result = shell.Result([], 0, "{}", "")
        self.refused(self.ask("slow", token=token), 500)

    def test_a_failed_action_says_why(self) -> None:
        self.result = shell.Result([], 1, "", "  ✘  Another command is running.\n  hint\n")
        answer = self.ask("act", token=self.log_in(), action="pause", device=TV)
        self.assertEqual(self.refused(answer, 500), "Another command is running.")

    def test_guests(self) -> None:
        token = self.log_in()
        self.refused(self.ask("guest"), 401)
        with mock.patch("twinfi_cli.services.hotspot.guest_join", side_effect=UsageError("There is no guest network.")):
            self.assertIn("no guest network", self.refused(self.ask("guest", token=token), 500))
        join = {"ssid": "Visitors", "password": "guest pass", "hidden": False}
        with mock.patch("twinfi_cli.services.hotspot.guest_join", return_value=join):
            answer = self.ask("guest", token=token)
        self.assertEqual((answer["ssid"], answer["password"]), ("Visitors", "guest pass"))
        self.assertIn("qr", answer)
        self.assertNotIn("code", answer)  # that is a refusal's
        self.result = shell.Result([], 0, json.dumps({"join": join, "problem": None}), "")
        self.assertEqual(self.ask("guest_on", token=token), {"message": "The guest network is on"})
        self.assertEqual(self.ran, [["guest", "on", "--json"]])

    def test_the_hotspots_password_only_with_the_pages_again(self) -> None:
        """Whoever picks up a phone that is logged in doesn't get it."""
        token = self.log_in()
        join = {"ssid": "Home", "password": "hotspot pass", "hidden": False, "restart_needed": False}
        with mock.patch("twinfi_cli.services.hotspot.join_details", return_value=join) as read:
            self.refused(self.ask("join", password=PASSWORD), 401)  # not logged in
            for more in ({}, {"password": "wrong"}):
                self.assertEqual(self.refused(self.ask("join", token=token, **more), 403), "Wrong password.")
            read.assert_not_called()
            answer = self.ask("join", token=token, password=PASSWORD)
        self.assertEqual((answer["ssid"], answer["password"]), ("Home", "hotspot pass"))
        self.assertIn("qr", answer)
        self.assertIn("devices", self.ask("status", token=token), "a wrong password logged it out")

    def test_the_hotspots_password_cannot_be_used_to_guess_the_pages(self) -> None:
        token = self.log_in()
        for _ in range(phone.FREE_TRIES):
            self.refused(self.ask("join", token=token, password="wrong"), 403)
        self.refused(self.ask("join", token=token, password=PASSWORD), 429)
        self.refused(self.ask("login", password=PASSWORD), 429)

    def test_a_hotspot_without_a_password_yet(self) -> None:
        with mock.patch("twinfi_cli.services.hotspot.join_details", return_value=None):
            self.refused(self.ask("join", token=self.log_in(), password=PASSWORD), 500)

    def test_a_guest_network_that_does_not_come_up(self) -> None:
        join = {"ssid": "Visitors", "password": "guest pass", "hidden": False}
        why = "It starts when the hotspot is restarted."
        self.result = shell.Result([], 0, json.dumps({"join": join, "problem": why}), "")
        answer = self.ask("guest_on", token=self.log_in())
        self.assertEqual(answer, {"message": f"Guests can't join yet. {why}"})

    def test_resuming_tells_what_else_keeps_it_offline(self) -> None:
        said = f"  ✔  {TV} isn't paused any more\n  →  It still has downtime: no internet 21:00-07:00.\n"
        self.result = shell.Result([], 0, said, "")
        answer = self.ask("act", token=self.log_in(), action="resume", device=TV)
        self.assertEqual(answer["message"], "TV isn't paused any more. It still has downtime: no internet 21:00-07:00.")

    def test_only_what_is_paused_itself_can_be_resumed(self) -> None:
        """Not a device in its downtime, or in a paused group: resuming does nothing for it."""
        off = documents.client(mac=TV, paused=True)
        status = documents.status(hotspot=documents.hotspot(), clients=[off, documents.client(mac=OTHER, paused=True)])
        config = store.load()
        model.set_paused(config, OTHER, True)
        store.save(config)
        with mock.patch("twinfi_cli.services.hotspot.status", return_value=status):
            devices = cast(List[Dict[str, object]], self.ask("status", token=self.log_in())["devices"])
        self.assertEqual(
            [(d["mac"], d["paused"], d["resumable"]) for d in devices], [(TV, True, False), (OTHER, True, True)]
        )

    def test_a_bug_gives_nothing_away(self) -> None:
        token = self.log_in()
        with mock.patch("twinfi_cli.services.hotspot.status", side_effect=RuntimeError("/etc/secret")):
            self.assertNotIn("secret", self.refused(self.ask("status", token=token), 500))


class SettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)
        as_root(self)

    def test_the_password_is_not_kept(self) -> None:
        phone.set_password(PASSWORD)
        self.assertNotIn(PASSWORD, paths.PHONE_PASSWORD.read_text())
        self.assertEqual(paths.PHONE_PASSWORD.stat().st_mode & 0o777, 0o600)
        self.assertTrue(phone.is_password(PASSWORD))
        self.assertFalse(phone.is_password(PASSWORD + "x"))
        first = paths.PHONE_PASSWORD.read_text()
        phone.set_password(PASSWORD)
        self.assertNotEqual(paths.PHONE_PASSWORD.read_text(), first)  # salted

    def test_damaged_files_let_no_one_in(self) -> None:
        for text in ("", "{}", "[]", '{"salt": "zz", "hash": ""}', '{"salt": "", "hash": ""}'):
            paths.CONFIG_DIR.mkdir(exist_ok=True)
            paths.PHONE_PASSWORD.write_text(text)
            paths.PHONE_PATH.write_text(text)
            with self.subTest(text):
                self.assertFalse(phone.is_password(""))
                self.assertEqual(phone.load(), phone.Settings(False, []))
        paths.PHONE_PATH.write_text('{"on": "yes", "devices": ["AA-BB-CC-DD-EE-FF", 5, "junk"]}')
        self.assertEqual(phone.load(), phone.Settings(False, [PHONE]))

    def test_the_certificate(self) -> None:
        phone.ensure_certificate("192.168.42.1")
        first = paths.PHONE_CERTIFICATE.read_text()
        self.assertEqual(paths.PHONE_CERTIFICATE.stat().st_mode & 0o777, 0o600)
        self.assertIn("PRIVATE KEY", first)
        phone.ensure_certificate("192.168.42.1")
        self.assertEqual(paths.PHONE_CERTIFICATE.read_text(), first)  # phones remember it
        self.assertRegex(phone.fingerprint() or "", r"^([0-9A-F]{2}:){31}[0-9A-F]{2}$")
        paths.PHONE_CERTIFICATE.write_text("junk")
        phone.ensure_certificate("192.168.42.1")
        self.assertIn("PRIVATE KEY", paths.PHONE_CERTIFICATE.read_text())

    def test_without_openssl(self) -> None:
        with mock.patch.object(shell, "have", return_value=False), self.assertRaisesRegex(SetupError, "openssl"):
            phone.ensure_certificate("192.168.42.1")
        self.assertIsNone(phone.fingerprint())


class FakeProcess:
    def __init__(self) -> None:
        self.code: Optional[int] = None
        self.stopped = 0

    def poll(self) -> Optional[int]:
        return self.code

    def stop(self) -> None:
        self.stopped += 1
        self.code = 0


class KeeperTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)
        self.now = 0.0
        self.made: List[FakeProcess] = []
        self.keeper = phone.Keeper(self.spawn, clock=lambda: self.now)
        phone.save(on=True, devices=[PHONE])

    def spawn(self) -> FakeProcess:
        self.made.append(FakeProcess())
        return self.made[-1]

    def test_it_runs_while_wanted(self) -> None:
        self.keeper.follow("first")
        self.keeper.follow("first")
        self.assertEqual(len(self.made), 1)
        self.keeper.follow("second")  # another hotspot: its address may be another
        self.assertEqual((len(self.made), self.made[0].stopped), (2, 1))
        phone.save(on=False, devices=[PHONE])
        self.keeper.follow("second")
        self.assertEqual((len(self.made), self.made[1].stopped), (2, 1))
        self.keeper.stop()

    def test_one_that_fails_is_tried_again_ever_later(self) -> None:
        self.keeper.follow("first")
        starts = []
        for _ in range(100):
            self.made[-1].code = 1
            self.now += 5
            before = len(self.made)
            self.keeper.follow("first")
            if len(self.made) > before:
                starts.append(self.now)
        waits = [later - sooner for sooner, later in zip(starts[:-1], starts[1:], strict=True)]
        self.assertEqual(waits, sorted(waits))
        self.assertLess(len(starts), 12)


class LineTests(unittest.TestCase):
    """The web side ends by itself when the root side is gone, however that ended."""

    def ends(self, web_side: Callable[[socket.socket], object]) -> None:
        ours, theirs = socket.socketpair()
        pid = os.fork()
        if pid == 0:
            ours.close()
            try:
                web_side(theirs)
            finally:
                os._exit(7)
        theirs.close()
        ours.close()  # as when it is killed
        for _ in range(100):
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                self.assertEqual(os.waitstatus_to_exitcode(status), 0)
                return
            threading.Event().wait(0.05)
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        self.fail("it stays, and keeps the port")

    def test_without_a_request(self) -> None:
        def web_side(end: socket.socket) -> None:
            phone._Line(end)
            threading.Event().wait(30)

        self.ends(web_side)

    def test_with_one(self) -> None:
        def web_side(end: socket.socket) -> None:
            with mock.patch.object(phone, "_end_with"):
                line = phone._Line(end)
            threading.Event().wait(0.3)
            line.ask({"op": "knock"})

        self.ends(web_side)

    def answered(self, answer: bytes) -> Dict[str, object]:
        """What the web side makes of the root side's ``answer``."""
        ours, theirs = socket.socketpair()
        with ours, theirs:
            theirs.sendall(answer)
            with mock.patch.object(phone, "_end_with"):
                found = phone._Line(ours).ask({"op": "knock"})
            self.assertEqual(json.loads(theirs.recv(1024)), {"op": "knock"})
        return found

    def test_an_answer_that_is_none(self) -> None:
        self.assertEqual(self.answered(b'{"ok": true}\n'), {"ok": True})
        self.assertEqual(self.answered(b"[]\n")["code"], 500)


def a_hotspot() -> HotspotState:
    return HotspotState(
        method="hostapd",
        base_interface="wlo1",
        ap_interface="wlo1_ap",
        ssid="Net",
        channel=6,
        band="bg",
        same_channel_required=True,
    )


class RootSideTests(unittest.TestCase):
    """The side that may do things: what comes from the other one is anything a phone's owner can think of."""

    def setUp(self) -> None:
        isolate_paths(self)
        phone.save(on=True, devices=[PHONE])
        self.st = a_hotspot()
        self.web, self.root = socket.socketpair()
        read, self.watcher = os.pipe()
        self.stdin = open(read)  # noqa: SIM115 - closed below
        for end in (self.web, self.root, self.stdin):
            self.addCleanup(end.close)
        self.asked: List[Mapping[str, object]] = []
        self.current: Optional[HotspotState] = self.st
        self.web.settimeout(5)
        for patch in (
            mock.patch("sys.stdin", self.stdin),
            mock.patch.object(phone, "CHECK_SECONDS", 0.05),
            mock.patch("twinfi_cli.services.hotspot.current", side_effect=lambda: self.current),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def answer(self, asked: Mapping[str, object]) -> Dict[str, object]:
        self.asked.append(asked)
        return {"n": len(self.asked)}

    def runs(self) -> threading.Thread:
        desk = mock.Mock(answer=self.answer)
        side = threading.Thread(target=phone._answer_until_done, args=(self.root, desk, self.st), daemon=True)
        side.start()
        return side

    def ended(self, side: threading.Thread) -> None:
        side.join(5)
        self.assertFalse(side.is_alive(), "it goes on")

    def test_requests_however_they_come(self) -> None:
        side = self.runs()
        self.web.sendall(b'{"op": "kno')
        threading.Event().wait(0.1)
        self.assertEqual(self.asked, [])
        self.web.sendall(b'ck"}\n{"op": "status"}\n')
        answers = b""
        while answers.count(b"\n") < 2:
            answers += self.web.recv(1024)
        self.assertEqual(answers, b'{"n": 1}\n{"n": 2}\n')
        self.assertEqual(self.asked, [{"op": "knock"}, {"op": "status"}])
        os.close(self.watcher)
        self.ended(side)

    def test_what_is_no_request(self) -> None:
        for line in (b"", b"no JSON", b"[1]", b'"text"', b"\xff\xfe", b"[" * 60000):
            with self.subTest(line[:10]):
                self.assertEqual(phone._asked(line), {})
        self.assertEqual(phone._asked(b'{"op": "knock"}'), {"op": "knock"})

    def test_a_line_that_never_ends(self) -> None:
        sender = threading.Thread(target=self.web.sendall, args=(b"x" * (phone._MAX_LINE + 1),), daemon=True)
        sender.start()
        with self.assertRaisesRegex(SetupError, "ended"):
            phone._answer_until_done(self.root, mock.Mock(), self.st)
        sender.join(5)

    def test_the_other_side_is_gone(self) -> None:
        self.web.close()
        with self.assertRaisesRegex(SetupError, "ended"):
            phone._answer_until_done(self.root, mock.Mock(), self.st)

    def test_it_ends_when_it_is_not_wanted(self) -> None:
        def turned_off() -> None:
            phone.save(on=False, devices=[PHONE])

        def stopped() -> None:
            self.current = None

        def started_again() -> None:
            self.current = a_hotspot()
            self.current.started_at = "later"

        for change in (turned_off, stopped, started_again):
            with self.subTest(change.__name__):
                phone.save(on=True, devices=[PHONE])
                self.current = self.st
                side = self.runs()
                threading.Event().wait(0.15)
                self.assertTrue(side.is_alive())
                change()
                self.ended(side)
        os.close(self.watcher)


class ServeTests(unittest.TestCase):
    """A page that can't come up says why, there and in ``twinfi phone``."""

    def setUp(self) -> None:
        isolate_paths(self)
        self.st = a_hotspot()
        phone.save(on=True, devices=[PHONE])
        phone.set_password(PASSWORD)
        for patch in (
            mock.patch("twinfi_cli.services.hotspot.current", side_effect=lambda: self.st),
            mock.patch("signal.signal"),
            mock.patch.object(phone, "ensure_certificate"),
            mock.patch.object(phone, "tls_context"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def problem(self) -> str:
        with redirect_stderr(io.StringIO()) as said:
            self.assertEqual(phone.serve("twinfi"), 1)
        found = phone.problem() or ""
        self.assertIn(found, said.getvalue())
        return found

    def test_without_a_hotspot(self) -> None:
        with (
            mock.patch("twinfi_cli.services.hotspot.current", return_value=None),
            self.assertRaisesRegex(TwinfiError, "not running"),
        ):
            phone.serve("twinfi")

    def test_without_a_password(self) -> None:
        paths.PHONE_PASSWORD.unlink()
        self.assertIn("no password", self.problem())

    def test_without_an_address(self) -> None:
        with mock.patch.object(phone, "ip_of", return_value=None):
            self.assertIn("no address yet", self.problem())

    def test_a_port_that_is_taken(self) -> None:
        with mock.patch.object(phone, "ip_of", return_value="192.168.42.1"):
            for number, word in ((errno.EADDRINUSE, "Another program uses port"), (errno.EACCES, "denied")):
                with (
                    self.subTest(word),
                    mock.patch.object(phoneweb, "listen", side_effect=OSError(number, os.strerror(number))),
                ):
                    self.assertIn(word, self.problem())

    def test_a_page_another_watcher_keeps(self) -> None:
        """A second watcher's page leaves the port, and what the first one said, alone."""
        phone.note_running(self.st, None)
        held = lock.try_hold(paths.PHONE_LOCK)
        assert held is not None
        self.addCleanup(held.close)
        with (
            mock.patch.object(phoneweb, "listen") as listen,
            redirect_stderr(io.StringIO()) as said,
        ):
            self.assertEqual(phone.serve("twinfi"), 0)
        listen.assert_not_called()
        self.assertEqual(said.getvalue(), "")
        self.assertIsNone(phone.problem())


class ChildTests(unittest.TestCase):
    """The watcher's end of ``twinfi phone serve``."""

    def child(self, does: str) -> phone.Child:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        program = Path(folder.name, "twinfi")
        program.write_text(f"#!/bin/sh\n{does}\n")
        program.chmod(0o755)
        return phone.Child(str(program))

    def test_it_ends_when_its_input_does(self) -> None:
        child = self.child('[ "$*" = "phone serve" ] || exit 3; read _; exit 0')
        self.assertIsNone(child.poll())
        child.stop()
        self.assertEqual(child.poll(), 0)

    def test_one_that_stays_is_ended(self) -> None:
        child = self.child("exec sleep 60")
        with mock.patch.object(phone, "CHECK_SECONDS", 0.1):
            child.stop()
        self.assertEqual(child.poll(), -signal.SIGTERM)


class LaunchTests(unittest.TestCase):
    """The page is part of what a stop takes down: what it starts must not be."""

    def test_with_systemd(self) -> None:
        done = shell.Result([], 0, "", "")
        with (
            mock.patch("twinfi_cli.services.guard.available", return_value=True),
            mock.patch.object(shell, "run", return_value=done) as run,
        ):
            phone._launch(["/usr/bin/twinfi", "restart"])
            self.assertEqual(run.call_args.args[0][0], "systemd-run")
            self.assertEqual(run.call_args.args[0][-2:], ["/usr/bin/twinfi", "restart"])
            run.return_value = shell.Result([], 1, "", "Unit twinfi-asked.service already exists")
            with self.assertRaisesRegex(TwinfiError, "already"):
                phone._launch(["/usr/bin/twinfi", "restart"])

    def test_without_systemd_it_has_a_session_of_its_own(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            told = Path(folder, "session")
            with mock.patch("twinfi_cli.services.guard.available", return_value=False):
                phone._launch(["sh", "-c", f"cut -d' ' -f6 /proc/$$/stat > {told}.new; mv {told}.new {told}"])
            self.assertFalse(told.exists(), "it began before the phone had its answer")
            for _ in range(100):
                if told.exists():
                    break
                time.sleep(0.05)
            self.assertNotEqual(int(told.read_text()), os.getsid(0))


class OverviewTests(unittest.TestCase):
    def test_blocked_devices_are_listed_once(self) -> None:
        """Those of the settings and of the hotspot, and not one that is connected still."""
        isolate_paths(self)
        config = store.load()
        model.set_field(config, "blocked_macs", f"{OTHER},{TV}")
        store.save(config)
        status = documents.status(
            hotspot=documents.hotspot(blocked=[OTHER, "aa:bb:cc:dd:ee:03", PHONE]),
            clients=[documents.client(mac=PHONE)],
        )
        status["config"]["device_names"] = {OTHER: "Console"}
        with mock.patch("twinfi_cli.services.hotspot.status", return_value=status):
            found = cast(List[Dict[str, object]], phoneacts.overview(PHONE)["devices"])
        listed = [(device["name"], device["you"], device["blocked"]) for device in found]
        blocked = [("Console", False, True), (TV, False, True), ("aa:bb:cc:dd:ee:03", False, True)]
        self.assertEqual(listed, [(PHONE, True, False), *blocked])

    def test_a_guest_network_without_an_answer(self) -> None:
        for printed in ("", "no JSON", "[]", '{"problem": null}'):
            self.assertEqual(phone._guest_message(printed), "The guest network is on")


class ProblemTests(unittest.TestCase):
    def test_why_the_page_cannot_be_opened(self) -> None:
        isolate_paths(self)
        st = a_hotspot()
        with mock.patch("twinfi_cli.services.hotspot.current", return_value=st):
            self.assertIsNone(phone.problem())  # off
            phone.save(on=True, devices=[PHONE])
            self.assertIn("password", phone.problem() or "")
            phone.set_password(PASSWORD)
            self.assertIn("twinfi enable", phone.problem() or "")
            phone.note_running(st, "The port is in use.")
            self.assertEqual(phone.problem(), "The port is in use.")
            phone.note_running(st, None)
            self.assertIsNone(phone.problem())
        with mock.patch("twinfi_cli.services.hotspot.current", return_value=None):
            self.assertIsNone(phone.problem())


if __name__ == "__main__":
    unittest.main()
