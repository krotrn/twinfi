"""The page for phones, from the side that may do things: who may ask, and for what."""

from __future__ import annotations

import json
import os
import signal
import socket
import threading
import unittest
import unittest.mock as mock
from typing import Callable, Dict, List, Mapping, Optional, Sequence, cast

from tests import documents
from tests.support import as_root, isolate_paths
from twinfi_cli.config import model, store
from twinfi_cli.core import paths, shell
from twinfi_cli.core.errors import SetupError, UsageError
from twinfi_cli.services import phone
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
        self.desk = Desk(self.run_twinfi, clock=lambda: self.now)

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


class ProblemTests(unittest.TestCase):
    def test_why_the_page_cannot_be_opened(self) -> None:
        isolate_paths(self)
        st = HotspotState(
            method="hostapd",
            base_interface="wlo1",
            ap_interface="wlo1_ap",
            ssid="Net",
            channel=6,
            band="bg",
            same_channel_required=True,
        )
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
            os.chmod(paths.PHONE_RUNNING, 0o644)
        with mock.patch("twinfi_cli.services.hotspot.current", return_value=None):
            self.assertIsNone(phone.problem())


if __name__ == "__main__":
    unittest.main()
