"""What NetworkManager and OpenVPN say while a VPN is being connected."""

from __future__ import annotations

import io
import json
import subprocess
import unittest
import unittest.mock as mock
from typing import List, Optional

from tests.support import FakeShell
from twinfi_cli.core import shell
from twinfi_cli.net import vpnlog
from twinfi_cli.schema import VPN_STEP

UUID = "c6b73ab6-2d0b-5fd5-b58a-89fbe869640c"


def entry(who: str, message: object, cursor: str = "s=1;i=1") -> str:
    return json.dumps({"SYSLOG_IDENTIFIER": who, "MESSAGE": message, "__CURSOR": cursor}) + "\n"


class LineTests(unittest.TestCase):
    def read(self, line: str) -> Optional[str]:
        return vpnlog.message(line, "home", UUID)

    def test_what_openvpn_says(self) -> None:
        self.assertEqual(
            self.read(entry("nm-openvpn", "TLS Error: TLS handshake failed")), "TLS Error: TLS handshake failed"
        )

    def test_of_networkmanager_only_what_is_about_this_vpn(self) -> None:
        mine = f'<info>  [1766844000.1234] vpn[0x55d,{UUID},"home"]: starting openvpn'
        self.assertEqual(self.read(entry("NetworkManager", mine)), f'vpn[0x55d,{UUID},"home"]: starting openvpn')
        self.assertEqual(
            self.read(entry("NetworkManager", "<warn>  [1.2] device (home): Activation: failed")),
            "device (home): Activation: failed",
        )
        self.assertIsNone(self.read(entry("NetworkManager", "<info>  [1.2] device (wlo1): state change")))
        self.assertIsNone(self.read(entry("NetworkManager", "<info>  [1.2] device (homely): state change")))

    def test_nothing_a_server_sends_reaches_the_terminal_as_a_command(self) -> None:
        said = self.read(entry("nm-openvpn", "AUTH_FAILED,\x1b]0;pwned\x07\x1b[2J\r\nsorry" + "x" * 1000))
        assert said is not None
        self.assertTrue(said.isprintable())
        self.assertLessEqual(len(said), vpnlog.LONGEST)

    def test_what_isnt_an_entry(self) -> None:
        for line in (
            "",
            "not json\n",
            "[1]\n",
            entry("nm-openvpn", [27, 91]),
            entry("nm-openvpn", None),
            entry("nm-openvpn", " "),
        ):
            with self.subTest(line):
                self.assertIsNone(self.read(line))


class StepTests(unittest.TestCase):
    def setUp(self) -> None:
        self.told: List[str] = []
        self.steps = vpnlog.Steps(self.told.append)

    def test_each_step_once(self) -> None:
        for state in (
            "",
            "1 - VPN connecting (prepare)",
            "3 - VPN connecting",
            "3 - VPN connecting",
            "4 - VPN connecting (getting IP configuration)",
        ):
            self.steps.state(state)
        self.assertEqual(
            self.told, [VPN_STEP + step for step in ("Getting ready", "Reaching the server", "Getting an address")]
        )

    def test_openvpn_says_when_the_server_answers(self) -> None:
        self.steps.heard("UDPv4 link remote: [AF_INET]198.51.100.2:1194")  # a quick one: before the state is read
        self.steps.heard("TLS: Initial packet from [AF_INET]198.51.100.2:1194, sid=1 2")
        self.steps.state("3 - VPN connecting")
        self.assertEqual(self.told, [VPN_STEP + "Reaching the server", VPN_STEP + "The server answered, signing in"])

    def test_what_isnt_a_step(self) -> None:
        self.steps.state("7 - VPN disconnected")
        self.steps.state("--")
        self.assertEqual(self.told, [])


class OutputTests(unittest.TestCase):
    def test_a_program_is_read_while_it_runs(self) -> None:
        with shell.follow(["sh", "-c", "echo hello; exec sleep 60"]) as running:
            assert running.stdout is not None
            self.assertEqual(running.stdout.readline(), "hello\n")
            self.assertIsNone(running.poll())
            running.terminate()
        with self.assertRaises(FileNotFoundError):
            shell.follow(["twinfi-no-such-program"])


class FollowTests(unittest.TestCase):
    """While in the block, both are told as they arrive; nothing is left running after it."""

    def setUp(self) -> None:
        self.sh = FakeShell(["nmcli", "journalctl"]).install(self)
        self.sh.on("nmcli", stdout="connection.id:home\nGENERAL.STATE:activating\nVPN.VPN-STATE:3 - VPN connecting\n")
        self.told: List[str] = []
        self.journal = mock.Mock(spec=subprocess.Popen, stdout=io.StringIO(entry("nm-openvpn", "Hello")))

    def follow(self, fails: Optional[OSError] = None) -> None:
        with mock.patch.object(shell, "follow", return_value=self.journal, side_effect=fails) as started:
            with vpnlog.following("home", UUID, self.told.append):
                pass
        self.started = started

    def test_both(self) -> None:
        self.follow()
        self.assertIn(VPN_STEP + "Reaching the server", self.told)
        self.assertTrue(any(line.endswith("Hello") for line in self.told), self.told)
        self.journal.terminate.assert_called_once()
        self.journal.wait.assert_called()
        argv = self.started.call_args[0][0]
        self.assertIn("--no-tail", argv)
        self.assertTrue(any(word.startswith("--since=@") for word in argv), "it would show what was said before")

    def rest(self) -> List[str]:
        """The command that read what the follower hadn't by the end."""
        self.assertTrue(self.sh.called("journalctl", "--sync"), "some of it may be on its way to the journal")
        return self.sh.matching("journalctl")[-1]

    def test_one_that_connects_before_the_journal_is_open(self) -> None:
        self.journal.stdout = io.StringIO("")
        self.sh.on("journalctl", stdout=entry("nm-openvpn", "Hello") + entry("nm-openvpn", "Bye"))
        self.follow()
        said = [line.partition(" ")[2] for line in self.told if not line.startswith(VPN_STEP)]
        self.assertEqual(said, ["Hello", "Bye"])
        since = next(word for word in self.started.call_args[0][0] if word.startswith("--since=@"))
        self.assertIn(since, self.rest())

    def test_what_was_shown_already_isnt_again(self) -> None:
        self.journal.stdout = io.StringIO(entry("nm-openvpn", "Hello") + entry("NetworkManager", "other", "s=1;i=7"))
        self.follow()
        self.assertIn("--after-cursor=s=1;i=7", self.rest())
        self.assertFalse(any(word.startswith("--since") for word in self.rest()), "journalctl takes only one of them")

    def test_an_entry_cut_off_at_the_end_is_read_again(self) -> None:
        cut = '{"__CURSOR":"s=1;i=9","SYSLOG_IDENTIFIER":"nm-openvpn","MESS'
        self.journal.stdout = io.StringIO(entry("nm-openvpn", "Hello", "s=1;i=8") + cut)
        self.follow()
        self.assertIn("--after-cursor=s=1;i=8", self.rest())

    def test_a_system_without_a_journal(self) -> None:
        self.sh.tools.discard("journalctl")
        self.follow()
        self.assertIn(VPN_STEP + "Reaching the server", self.told)
        self.assertTrue(any("no journal" in line for line in self.told), self.told)
        self.started.assert_not_called()

    def test_a_journal_that_doesnt_start(self) -> None:
        self.follow(OSError("no memory"))
        self.assertIn(VPN_STEP + "Reaching the server", self.told)

    def test_not_asked_for(self) -> None:
        with mock.patch.object(shell, "follow") as started, vpnlog.following("home", UUID, None):
            pass
        started.assert_not_called()
        self.assertEqual(self.sh.calls, [])


if __name__ == "__main__":
    unittest.main()
