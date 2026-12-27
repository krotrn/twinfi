"""End-to-end: VPNs added from a file, against the simulated NetworkManager."""

from __future__ import annotations

import contextlib
import dataclasses
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
import unittest.mock as mock
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Tuple

from tests.integration import fakeworld
from tests.integration.fakeworld import SavedVpn
from tests.integration.test_vpn import VpnTestCase, watch_for
from tests.unit.test_vpnfile import LOCKED, OVPN, WG, A, B
from twinfi_cli.config import store, vpnfile
from twinfi_cli.core import lock, paths, shell
from twinfi_cli.core.errors import SetupError
from twinfi_cli.net import nmvpn, vpnlog
from twinfi_cli.schema import VPN_STEP, TunnelJson
from twinfi_cli.services import hotspot, report, vpnfiles, watch

LOGIN = OVPN + "auth-user-pass\n"
OPENSSL = shutil.which("openssl")
PASSWORD = " p,w\\ #1 "


class VpnFileTestCase(VpnTestCase):
    def setUp(self) -> None:
        super().setUp()
        quick = mock.patch.object(vpnfiles, "ANSWER_SECONDS", 0.0)
        quick.start()
        self.addCleanup(quick.stop)

    def file(self, text: str, name: str = "home.ovpn") -> str:
        path = self.root / name
        path.write_text(text)
        return str(path)

    def add(self, text: str = OVPN, name: str = "home.ovpn", *more: str) -> str:
        return self.twinfi_ok("vpn", "import", self.file(text, name), *more)

    def refused(self, *argv: str, stdin: str = "") -> str:
        code, out, err = self.twinfi(*argv, stdin=stdin)
        self.assertNotEqual(code, 0, out)
        return err

    def saved(self) -> Dict[str, SavedVpn]:
        return {each["name"]: each for each in self.world.get("saved", {}).values()}

    def listed(self) -> List[TunnelJson]:
        return self.status_json()["vpns"]

    def assert_no_trace(self) -> None:
        self.assertEqual(self.saved(), {})
        self.assertEqual(vpnfiles.imported(), [])
        for folder in (paths.VPN_DIR, paths.NM_KEYFILE_DIR):
            self.assertEqual(list(folder.iterdir()) if folder.exists() else [], [])


class ImportTests(VpnFileTestCase):
    def test_an_openvpn_file(self) -> None:
        said = self.add()
        self.assertIn("Added the VPN home, and connected it", said)
        self.assertIn("sudo twinfi vpn on home", said)
        self.assertEqual(self.world.get("vpns"), ["home"])
        keyfile = self.saved()["home"]["keyfile"]
        for line in ("id=home", "dev=home", "dev-type=tun", "persistent=true", "autoconnect=false", "method=auto"):
            self.assertIn(f"\n{line}\n", keyfile)
        self.assertIn(f"\nca={paths.VPN_DIR}/home/ca.pem\n", keyfile)
        self.assertEqual(
            self.listed(),
            [{"name": "home", "kind": "wireguard", "up": True, "imported": True, "wanted": True, "connecting": False}],
        )
        self.assertIn("VPNs of this computer: home", self.twinfi_ok("vpn"))

    def test_only_root_can_read_what_is_secret(self) -> None:
        self.twinfi_ok("vpn", "import", self.file(LOGIN), "--username", "me", "--password-stdin", stdin=PASSWORD + "\n")
        folder = paths.VPN_DIR / "home"
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        for path in (*folder.iterdir(), nmvpn.keyfile_path("home")):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path)
        self.assertEqual([path.name for path in folder.iterdir()], ["ca.pem"])
        public = (paths.VPN_DIR / "home.json").read_text()
        self.assertNotIn("p,w", public)

    def test_the_login_is_on_no_command_line(self) -> None:
        said = self.twinfi_ok(
            "vpn", "import", self.file(LOGIN), "--username", "me", "--password-stdin", stdin=PASSWORD + "\n"
        )
        keyfile = self.saved()["home"]["keyfile"]
        self.assertIn("\nusername=me\n", keyfile)
        self.assertIn("\npassword-flags=0\n", keyfile)
        self.assertNotIn("password-flags=1", keyfile)
        self.assertIn("[vpn-secrets]\npassword=\\sp,w\\\\ #1 \n", keyfile)
        self.assertNotIn("p,w", " ".join(self.calls()) + said)

    def test_asked_for_in_a_terminal(self) -> None:
        text = f"{LOGIN}<key>\n{LOCKED}\n</key>\n"
        with (
            mock.patch("sys.stdin.isatty", return_value=True, create=True),
            mock.patch("builtins.input", return_value=" me "),
            mock.patch("getpass.getpass", side_effect=["secret", "open"]) as asked,
        ):
            self.assertEqual(self.twinfi("vpn", "import", self.file(text))[0], 0)
        self.assertEqual(asked.call_count, 2)
        keyfile = self.saved()["home"]["keyfile"]
        for line in ("username=me", "password=secret", "cert-pass=open", "cert-pass-flags=0"):
            self.assertIn(f"\n{line}\n", keyfile)

    def test_a_login_no_one_gives(self) -> None:
        for argv, stdin in (
            ([], ""),
            (["--username", "me"], ""),
            (["--username", "me", "--password-stdin"], ""),
            (["--password-stdin"], "secret\n"),
        ):
            with self.subTest(argv):
                self.assertIn("The VPN asks for a", self.refused("vpn", "import", self.file(LOGIN), *argv, stdin=stdin))
                self.assert_no_trace()

    def test_from_the_app(self) -> None:
        text = f"{OVPN}<auth-user-pass>\nme\nsecret\n</auth-user-pass>\n"
        self.twinfi_ok("vpn", "import", "-", "--name", "work", stdin=text)
        self.assertIn("\npassword=secret\n", self.saved()["work"]["keyfile"])
        self.assertIn("can't both", self.refused("vpn", "import", "-", "--name", "b", "--password-stdin", stdin=LOGIN))

    def test_files_beside_it(self) -> None:
        Path(self.file("CERT", "my ca.crt"))
        self.add('client\nremote h\nca "my ca.crt"\n')
        self.assertEqual((paths.VPN_DIR / "home" / "ca.pem").read_text(), "CERT\n")
        self.assertIn(
            "isn't there", self.refused("vpn", "import", self.file("client\nremote h\nca no.crt\n", "b.ovpn"))
        )
        (self.root / "link.crt").symlink_to(self.root / "my ca.crt")
        self.assertIn(
            "is a link", self.refused("vpn", "import", self.file("client\nremote h\nca link.crt\n", "b.ovpn"))
        )
        (self.root / "folder").mkdir()
        self.assertIn(
            "isn't a file", self.refused("vpn", "import", self.file("client\nremote h\nca folder\n", "b.ovpn"))
        )

    def test_a_login_by_a_link_is_not_used(self) -> None:
        secret = self.root / "secret"
        secret.write_text("root\nhash\n")
        (self.root / "pass.txt").symlink_to(secret)
        self.assertIn("asks for", self.refused("vpn", "import", self.file(f"{OVPN}auth-user-pass pass.txt\n")))
        (self.root / "pass.txt").unlink()
        (self.root / "pass.txt").write_text("me\nsecret\n")
        self.add(f"{OVPN}auth-user-pass pass.txt\n")
        self.assertIn("\nusername=me\n", self.saved()["home"]["keyfile"])

    def test_dns_servers_in_the_file(self) -> None:
        self.add(f"{OVPN}dhcp-option DNS 10.0.0.53\ndhcp-option DNS fd00::53\ndhcp-option DOMAIN corp.example\n")
        keyfile = self.saved()["home"]["keyfile"]
        self.assertIn("[ipv4]\nmethod=auto\ndns=10.0.0.53;\ndns-search=corp.example;\n", keyfile)
        self.assertIn("[ipv6]\nmethod=auto\ndns=fd00::53;\ndns-search=corp.example;\n", keyfile)

    def test_files_that_cannot_be_read(self) -> None:
        self.assertIn("no such file", self.refused("vpn", "import", str(self.root / "none.ovpn")))
        self.assertIn("isn't a file", self.refused("vpn", "import", str(self.root)))
        (self.root / "zip.ovpn").write_bytes(b"PK\x03\x04\xff")
        self.assertIn("isn't a text file", self.refused("vpn", "import", str(self.root / "zip.ovpn")))
        self.assert_no_trace()

    def test_a_wireguard_file(self) -> None:
        self.add(WG, "wg0.conf")
        keyfile = self.saved()["wg0"]["keyfile"]
        for line in (
            "interface-name=wg0",
            "type=wireguard",
            "address1=10.2.0.2/32",
            "address1=fd00::2/128",
            "dns=10.2.0.1;",
            "dns-search=home.example;",
            "dns-priority=-50",
            "allowed-ips=0.0.0.0/0;::/0;",
            "endpoint=vpn.example.com:51820",
        ):
            self.assertIn(f"\n{line}\n", keyfile)

    def test_a_server_that_does_not_answer(self) -> None:
        with mock.patch.object(nmvpn, "received", return_value=0):
            self.assertIn("hasn't answered", self.add(WG, "wg0.conf"))
        self.assertTrue(vpnfiles.named("wg0").wanted)

    def test_a_server_that_answers_after_a_while(self) -> None:
        with (
            mock.patch.object(nmvpn, "received", side_effect=[None, 0, 92]),
            mock.patch.object(vpnfiles, "ANSWER_SECONDS", 60.0),
            mock.patch("time.sleep"),
            mock.patch("socket.socket") as made,
        ):
            self.assertNotIn("hasn't answered", self.add(WG, "wg0.conf"))
            self.assertEqual(made.return_value.__enter__.return_value.sendto.call_count, 2)
        self.assertEqual(nmvpn.received("wg0"), 92)
        self.assertIsNone(nmvpn.received("none"))
        with mock.patch("socket.socket", side_effect=OSError):
            vpnfiles._knock("wg0", "1.1.1.1")

    def test_where_to_knock(self) -> None:
        for allowed, address in (
            ("0.0.0.0/0, ::/0", "1.1.1.1"),
            ("0.0.0.0/1, 128.0.0.0/1", "1.1.1.1"),
            ("192.168.1.0/24", "192.168.1.1"),
            ("10.2.0.0/30", "10.2.0.1"),
            ("10.2.0.2/32, 10.9.0.7/32", "10.9.0.7"),
            ("::/0", None),
        ):
            with self.subTest(allowed):
                vpn = vpnfile.read(WG.replace("0.0.0.0/0, ::/0", allowed))
                assert isinstance(vpn, vpnfile.WireGuard)
                self.assertEqual(vpnfiles._probe(vpn), address)
        with mock.patch.object(nmvpn, "received", return_value=0):
            self.assertNotIn("answered", self.add(WG.replace("0.0.0.0/0, ::/0", "::/0"), "six.conf"))

    def test_everyone_sees_them_whatever_the_umask(self) -> None:
        before = os.umask(0o077)
        self.addCleanup(os.umask, before)
        self.add(WG, "wg0.conf")
        self.assertEqual(stat.S_IMODE(paths.VPN_DIR.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((paths.VPN_DIR / "wg0.json").stat().st_mode), 0o644)

    def test_all_a_wireguard_file_can_say(self) -> None:
        text = (
            f"[Interface]\nPrivateKey={A}\nAddress=10.0.0.2\nDNS=10.0.0.1\nMTU=1380\nTable=%s\n"
            f"[Peer]\nPublicKey={B}\nPresharedKey={A}\nPersistentKeepalive=25\nAllowedIPs=0.0.0.0/0\nEndpoint=h:5\n"
        )
        for table, has, lacks in (
            ("off", "peer-routes=false", "dns-priority"),
            ("51", "route-table=51", "peer-routes"),
        ):
            with self.subTest(table):
                self.add(text % table, "wg0.conf")
                keyfile = self.saved()["wg0"]["keyfile"]
                for line in (has, "mtu=1380", f"preshared-key={A}", "preshared-key-flags=0", "persistent-keepalive=25"):
                    self.assertIn(f"\n{line}\n", keyfile)
                self.assertNotIn(lacks, keyfile)
                self.assertIn("[ipv6]\nmethod=disabled\n", keyfile)
                self.twinfi_ok("vpn", "delete", "wg0")

    def test_what_networkmanager_makes_cannot_be_used(self) -> None:
        for reply in ("odd", "Connection 'x' (0a3517b8-7dd6-4a9d-be00-381bca6063dd) successfully added."):
            with self.subTest(reply), mock.patch.object(fakeworld, "_nm_import", return_value=reply):
                self.assertIn("NetworkManager made", self.refused("vpn", "import", self.file(OVPN)))
                self.assert_no_trace()

    def test_a_refused_login_leaves_nothing(self) -> None:
        self.update_world(vpn_fails="No valid secrets")
        said = self.refused("vpn", "import", self.file(LOGIN), "--username", "me", "--password-stdin", stdin="wrong\n")
        self.assertIn("refused the login", said)
        self.assertIn("wasn't added", said)
        self.assert_no_trace()

    def test_a_server_not_reached_now(self) -> None:
        for reason, word, offline in (
            ("The connection attempt timed out", "didn't answer", False),
            ("Could not find source connection.", "isn't online", True),
            ("Could not find source connection.", "it made itself, and it didn't make this computer's", False),
            ("Something else", "Something else", False),
            ("The VPN service failed to start", "networkmanager-openvpn", False),
        ):
            with self.subTest(word):
                self.update_world(vpn_fails=reason, offline=offline)
                said = self.add()
                self.assertIn(word, said)
                self.assertIn("isn't connected yet", said)
                self.assertNotIn("journalctl", said)
                self.assertTrue(vpnfiles.named("home").wanted)
                self.twinfi_ok("vpn", "delete", "home")
                self.assert_no_trace()

    def test_nothing_is_left_when_it_fails(self) -> None:
        for change, text, word in (
            ({"no_openvpn": True}, OVPN, "network-manager-openvpn"),
            ({}, OVPN + "cipher WRONG\n", "unsupported cipher (line 3)"),
            ({"nm_refuses": True}, OVPN, "doesn't take the VPN"),
            ({"nm_refuses": True}, WG, "doesn't take the VPN"),
        ):
            with self.subTest(word):
                self.update_world(**{"no_openvpn": False, "nm_refuses": False, **change})
                said = self.refused("vpn", "import", self.file(text))
                self.assertIn(word, said)
                self.assertNotIn(str(paths.VPN_DIR), said)
                self.assert_no_trace()

    def test_without_networkmanager(self) -> None:
        with mock.patch.object(shell, "out", return_value=""):
            self.assertIn("needs NetworkManager", self.refused("vpn", "import", self.file(OVPN)))
        self.assert_no_trace()

    def test_a_name_that_is_taken(self) -> None:
        self.add()
        self.assertIn("a VPN home already", self.refused("vpn", "import", self.file(OVPN)))
        self.assertIn("interface wlo1 already", self.refused("vpn", "import", self.file(OVPN), "--name", "wlo1"))
        self.assertIn("can't be called", self.refused("vpn", "import", self.file(OVPN), "--name", "a b"))
        self.add(OVPN, "home.ovpn", "--name", "home-2", "--no-connect")
        self.assertEqual([(vpn.name, vpn.wanted) for vpn in vpnfiles.imported()], [("home", True), ("home-2", False)])

    def test_after_one_that_was_cut_off(self) -> None:
        (paths.VPN_DIR / "home").mkdir(parents=True)
        (paths.VPN_DIR / "home" / "ca.pem").write_text("old")
        self.add()
        self.assertIn("CERTIFICATE", (paths.VPN_DIR / "home" / "ca.pem").read_text())

    def test_only_root(self) -> None:
        with mock.patch("os.geteuid", return_value=1000):
            for argv in (["import", self.file(OVPN)], ["connect"], ["disconnect"], ["delete", "x"]):
                with self.subTest(argv):
                    self.assertEqual(self.twinfi("vpn", *argv)[0], 4)

    @unittest.skipIf(OPENSSL is None, "needs openssl")
    def test_the_key(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            cert, key, locked, other = _certificate(Path(folder))
        text = f"{OVPN}<cert>\n{cert}</cert>\n<key>\n%s</key>\n"
        self.assertIn(
            "isn't the password",
            self.refused("vpn", "import", self.file(text % locked), "--password-stdin", stdin="no\n"),
        )
        self.assert_no_trace()
        self.assertIn("isn't the one of its certificate", self.refused("vpn", "import", self.file(text % other)))
        self.assert_no_trace()
        for each, stdin in ((locked, "op en\n"), (key, "")):
            argv = ["--password-stdin"] if stdin else []
            self.twinfi_ok("vpn", "import", self.file(text % each), *argv, stdin=stdin)
            self.twinfi_ok("vpn", "delete", "home")


def _certificate(folder: Path) -> Tuple[str, str, str, str]:
    """A certificate, its key, the key with the password "op en", and another key."""

    def make(*args: str) -> None:
        subprocess.run([OPENSSL or "", *args], cwd=folder, check=True, capture_output=True)

    curve = ["-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256"]
    make("genpkey", *curve, "-out", "key")
    make("genpkey", *curve, "-out", "other")
    make("req", "-x509", "-key", "key", "-out", "cert", "-subj", "/CN=x")
    make("pkcs8", "-topk8", "-in", "key", "-passout", "pass:op en", "-out", "locked")
    cert, key, locked, other = ((folder / name).read_text() for name in ("cert", "key", "locked", "other"))
    return cert, key, locked, other


class ConnectTests(VpnFileTestCase):
    def test_one_at_a_time(self) -> None:
        self.add(OVPN, "one.ovpn")
        self.add(WG, "two.conf")
        self.assertEqual(self.world.get("vpns"), ["two"])
        self.assertEqual([vpn.wanted for vpn in vpnfiles.imported()], [False, True])
        self.assertIn("Which VPN? one, two", self.refused("vpn", "connect"))
        self.twinfi_ok("vpn", "connect", "one")
        self.assertEqual(self.world.get("vpns"), ["one"])
        self.assertIn("Disconnected the VPN one", self.twinfi_ok("vpn", "disconnect"))
        self.assertEqual(self.world.get("vpns"), [])
        self.assertFalse(any(vpn.wanted for vpn in vpnfiles.imported()))
        self.assertIn("is connected", self.refused("vpn", "disconnect"))
        self.assertIn("one (down), two (down)", self.twinfi_ok("vpn"))

    def test_one_that_is_connected_already(self) -> None:
        self.add()
        self.assertIn("Connected the VPN home", self.twinfi_ok("vpn", "connect"))

    def test_one_on_its_way_is_waited_for(self) -> None:
        self.add()
        with mock.patch.object(shell, "out", side_effect=["activating", "activated"]), mock.patch("time.sleep"):
            nmvpn.up("home")
        with (
            mock.patch.object(shell, "out", return_value="activating"),
            mock.patch("time.sleep"),
            mock.patch.object(nmvpn, "CONNECT_SECONDS", -14.99),
            self.assertRaisesRegex(SetupError, "didn't answer"),
        ):
            nmvpn.up("home")

    def test_a_refused_login_brings_back_the_one_before(self) -> None:
        self.add()
        self.update_world(vpn_fails="No valid secrets")
        with mock.patch.object(nmvpn, "start", return_value=True) as again:
            self.refused(
                "vpn", "import", self.file(LOGIN, "b.ovpn"), "--username", "me", "--password-stdin", stdin="no\n"
            )
        again.assert_called_once_with("home")
        self.assertEqual([(vpn.name, vpn.wanted) for vpn in vpnfiles.imported()], [("home", True)])

    def test_a_wrong_password_for_the_vpn_a_profile_names(self) -> None:
        """As after a restore: the settings name it, but the VPN isn't part of a backup."""
        self.add()
        self.twinfi_ok("vpn", "on", "home")
        vpnfiles.delete_all()
        self.update_world(vpn_fails="No valid secrets")
        said = self.refused("vpn", "import", self.file(LOGIN), "--username", "me", "--password-stdin", stdin="no\n")
        self.assertIn("refused the login", said)
        self.assert_no_trace()
        self.update_world(vpn_fails="")
        self.add()

    def test_cut_off_while_it_connects(self) -> None:
        self.add(OVPN, "one.ovpn")
        self.add(OVPN, "two.ovpn")
        for name in ("one", "two"):  # another than the wanted one, and that one
            with (
                self.subTest(name),
                mock.patch.object(nmvpn, "up", side_effect=KeyboardInterrupt),
                self.assertRaises(KeyboardInterrupt),
            ):
                vpnfiles.connect(name)
            self.assertEqual(
                [(vpn.wanted, vpn.connecting) for vpn in vpnfiles.imported()], [(False, False), (True, False)]
            )
            self.assertEqual(self.world.get("vpns"), ["two"])

        def stopped(name: str, _still: object) -> None:
            vpnfiles.disconnect(name)
            raise KeyboardInterrupt

        with mock.patch.object(nmvpn, "up", side_effect=stopped), self.assertRaises(KeyboardInterrupt):
            vpnfiles.connect("one")
        self.assertFalse(any(vpn.wanted for vpn in vpnfiles.imported()))

    def test_cut_off_while_the_one_before_goes(self) -> None:
        self.add(OVPN, "one.ovpn")
        self.add(OVPN, "two.ovpn")
        real = nmvpn.down

        def down(name: str) -> None:
            real(name)
            if name == "two":
                raise KeyboardInterrupt

        with mock.patch.object(nmvpn, "down", side_effect=down), self.assertRaises(KeyboardInterrupt):
            vpnfiles.connect("one")
        self.assertEqual([vpn.name for vpn in vpnfiles.imported() if vpn.wanted], ["two"])
        self.assertEqual(self.world.get("vpns"), ["two"])

    def test_the_one_before_was_disconnected_too(self) -> None:
        self.add(OVPN, "one.ovpn")
        self.add(OVPN, "two.ovpn")

        def refused(_name: str, _still: object) -> None:
            vpnfiles.disconnect("two")
            raise nmvpn.LoginRefused("no")

        with mock.patch.object(nmvpn, "up", side_effect=refused), self.assertRaises(nmvpn.LoginRefused):
            vpnfiles.connect("one")
        self.assertFalse(any(vpn.wanted for vpn in vpnfiles.imported()))
        self.assertEqual(self.world.get("vpns"), [])

    def test_only_one_command_connects_it(self) -> None:
        self.add()
        with vpnfiles._at_work("home"):
            self.assertIn("Another command is connecting the VPN home", self.refused("vpn", "connect", "home"))
        self.assertNotIn("home", " ".join(path.name for path in paths.RUN_DIR.iterdir()))

    def test_a_status_says_which_one_is_being_connected(self) -> None:
        self.add()
        seen: List[bool] = []

        def up(_name: str, _still: object) -> None:
            seen.append(self.listed()[0]["connecting"])

        self.twinfi_ok("vpn", "disconnect", "home")
        with mock.patch.object(nmvpn, "up", side_effect=up):
            vpnfiles.connect("home")
        self.assertEqual((seen, self.listed()[0]["connecting"]), ([True], False))

    def test_a_command_that_was_killed_connects_nothing(self) -> None:
        self.add()
        self.twinfi_ok("vpn", "disconnect", "home")
        vpnfiles._write(dataclasses.replace(vpnfiles.named("home"), connecting=True))
        self.assertFalse(self.listed()[0]["connecting"])
        with vpnfiles._at_work("home"):
            self.assertTrue(self.listed()[0]["connecting"])
            with mock.patch.object(Path, "read_text", side_effect=PermissionError):
                self.assertFalse(lock.is_held(paths.RUN_DIR / "any"))

    def test_what_happens_is_shown_on_request(self) -> None:
        self.add()

        def up(name: str, _still: object) -> None:
            raise SetupError(f"The server of {name} didn't answer.")

        @contextlib.contextmanager
        def following(name: str, _uuid: str, tell: Optional[Callable[[str], object]]) -> Iterator[None]:
            if tell is not None:
                tell(f"{VPN_STEP}Reaching the server")
                tell(f"12:00:00 {name} says hello")
            yield

        with mock.patch.object(vpnlog, "following", following):
            shown = self.twinfi_ok("vpn", "connect", "home", "--log")
            self.assertLess(shown.index("Reaching the server"), shown.index("home says hello"))
            self.assertLess(shown.index("home says hello"), shown.index("Connected the VPN"))
            self.assertNotIn("says hello", self.twinfi_ok("vpn", "connect", "home"))
            with mock.patch.object(nmvpn, "up", side_effect=up):
                code, out, err = self.twinfi("vpn", "connect", "home", "--log")
        self.assertEqual(code, 1)
        self.assertIn("says hello", out)
        self.assertIn("didn't answer", err)

    def test_whoever_reads_the_log_may_go(self) -> None:
        self.add()
        self.twinfi_ok("vpn", "disconnect", "home")

        @contextlib.contextmanager
        def following(_name: str, _uuid: str, tell: Optional[Callable[[str], object]]) -> Iterator[None]:
            assert tell is not None
            with mock.patch("builtins.print", side_effect=BrokenPipeError):
                tell("hello")
            yield

        with mock.patch.object(vpnlog, "following", following):
            self.twinfi_ok("vpn", "connect", "home", "--log")
        self.assertTrue(self.listed()[0]["up"])

    def test_one_stopped_on_its_way_is_not_started_again(self) -> None:
        self.add()

        def arrives(name: str, _seconds: float) -> bool:
            vpnfiles.disconnect(name)
            return False

        with mock.patch.object(nmvpn, "_arrives", side_effect=arrives):
            self.assertIn("disconnected meanwhile", self.refused("vpn", "connect", "home"))
        self.assertEqual(self.world.get("vpns"), [])

    def test_refused_after_it_cut_another_off(self) -> None:
        for name in ("home", "slow", "new"):
            self.add(OVPN, f"{name}.ovpn")
        self.twinfi_ok("vpn", "connect", "home")
        real = nmvpn.up

        def slow(name: str, _still: object) -> None:
            with (
                mock.patch.object(nmvpn, "up", side_effect=nmvpn.LoginRefused("no")),
                self.assertRaises(nmvpn.LoginRefused),
            ):
                vpnfiles.connect("new")
            real(name)

        with mock.patch.object(nmvpn, "up", side_effect=slow), self.assertRaises(vpnfiles.Stopped):
            vpnfiles.connect("slow")
        self.assertEqual([vpn.name for vpn in vpnfiles.imported() if vpn.wanted], ["home"])
        self.assertEqual(self.world.get("vpns"), ["home"])

    def test_disconnected_while_it_connects(self) -> None:
        self.add()
        self.twinfi_ok("vpn", "disconnect")
        real = nmvpn.up
        for command, fails in (("disconnect", False), ("disconnect", True), ("delete", False)):

            def meanwhile(name: str, _still: object, command: str = command, fails: bool = fails) -> None:
                real(name)
                self.twinfi_ok("vpn", command, name)
                if fails:
                    raise SetupError("cut off")

            with self.subTest(command, fails=fails), mock.patch.object(nmvpn, "up", side_effect=meanwhile):
                self.assertIn("disconnected meanwhile", self.refused("vpn", "connect", "home"))
                self.assertEqual(self.world.get("vpns"), [])
                self.assertFalse(any(vpn.wanted or vpn.connecting for vpn in vpnfiles.imported()))
        self.assert_no_trace()
        with mock.patch.object(nmvpn, "up", side_effect=meanwhile):
            self.assertIn("disconnected meanwhile", self.refused("vpn", "import", self.file(OVPN)))
        self.assert_no_trace()

    def test_trouble_with_the_hotspot_does_not_hide_a_refused_login(self) -> None:
        self.add()
        self.twinfi_ok("vpn", "on", "home")
        self.twinfi_ok("start")
        self.update_world(vpn_fails="No valid secrets")
        with mock.patch.object(hotspot, "mend_vpn", side_effect=SetupError("no rules", hints=["look"])):
            said = self.refused(
                "vpn", "import", self.file(LOGIN, "b.ovpn"), "--username", "me", "--password-stdin", stdin="no\n"
            )
        self.assertIn("no rules", said)
        self.assertIn("refused the login", said)
        self.assertEqual([vpn.name for vpn in vpnfiles.imported()], ["home"])

    def test_a_networkmanager_that_manages_only_wifi(self) -> None:
        """As Ubuntu Server's: it is told to manage the VPN's interface too, and no longer once that is deleted."""
        self.update_world(nm_wifi_only=True)
        conf = paths.NM_RUNTIME_CONF_DIR / "91-twinfi-vpn.conf"
        self.add(WG, "home.conf")
        self.add(WG, "other.conf")
        self.assertEqual(self.world.get("vpns"), ["other"])
        self.twinfi_ok("vpn", "connect", "home")
        self.assertEqual(conf.read_text().count("except:interface-name:"), 2)
        self.twinfi_ok("vpn", "delete", "other")
        self.assertNotIn("other", conf.read_text())
        self.twinfi_ok("vpn", "delete", "home")
        self.assertFalse(conf.exists())

    def test_a_networkmanager_that_manages_only_wifi_after_a_restart(self) -> None:
        """What is in /run is gone then: the watcher's try writes it again."""
        self.add(WG, "home.conf")
        self.twinfi_ok("vpn", "disconnect")
        self.update_world(nm_wifi_only=True)
        self.assertTrue(nmvpn.start("home"))

    def test_what_cannot_be_connected(self) -> None:
        self.assertIn("No VPN was added", self.refused("vpn", "connect"))
        self.add()
        self.assertIn("wasn't added from a file. These were: home", self.refused("vpn", "connect", "wg7"))
        self.twinfi_ok("vpn", "disconnect")
        self.update_world(vpn_fails="No valid secrets")
        self.assertIn("refused the login", self.refused("vpn", "connect", "home"))
        self.assertFalse(vpnfiles.named("home").wanted)
        self.update_world(saved={}, vpns=[])
        self.assertIn("doesn't have the VPN home any more", self.refused("vpn", "connect", "home"))
        self.twinfi_ok("vpn", "delete", "home")
        self.assert_no_trace()

    def test_the_password_typed_after_the_command(self) -> None:
        with (
            mock.patch("sys.stdin.isatty", return_value=True, create=True),
            mock.patch("getpass.getpass", return_value="secret"),
        ):
            code = self.twinfi("vpn", "import", self.file(LOGIN), "--username", "me", "--password-stdin")[0]
        self.assertEqual(code, 0)
        self.assertIn("\npassword=secret\n", self.saved()["home"]["keyfile"])

    def test_another_ones_password_is_not_used(self) -> None:
        text = f"{OVPN}<auth-user-pass>\nme\nsecret\n</auth-user-pass>\n"
        self.assertIn("asks for a password", self.refused("vpn", "import", self.file(text), "--username", "you"))

    def test_a_damaged_record_can_be_deleted(self) -> None:
        self.add()
        (paths.VPN_DIR / "home.json").write_text("{")
        self.assertEqual(vpnfiles.named("home"), vpnfiles.Imported("home", "", [], False))
        (paths.VPN_DIR / "not a name.json").write_text("{}")
        self.assertEqual(len(vpnfiles.imported()), 1)
        self.twinfi_ok("vpn", "delete", "home")
        self.assertEqual(self.saved(), {})

    def test_one_that_devices_use_is_kept(self) -> None:
        self.add()
        self.twinfi_ok("vpn", "on", "home")
        self.assertIn("devices go through home", self.refused("vpn", "delete", "home"))
        self.twinfi_ok("vpn", "off")
        self.twinfi_ok("vpn", "delete", "home")
        self.assert_no_trace()

    def test_the_devices_follow_at_once(self) -> None:
        self.add()
        self.twinfi_ok("vpn", "on", "home")
        self.twinfi_ok("start")
        self.assertEqual(self.vpn()["interface"], "home")
        self.assertIn("no internet meanwhile", self.twinfi_ok("vpn", "disconnect"))
        self.assertIsNone(self.vpn()["interface"])
        self.twinfi_ok("vpn", "connect")
        self.assertEqual(self.vpn()["interface"], "home")
        said = self.add(WG, "other.conf")
        self.assertIn("devices go through home. To send them here: sudo twinfi vpn on other", said)

    def test_with_lost_settings(self) -> None:
        self.add()
        self.twinfi_ok("vpn", "on", "home")
        self.twinfi_ok("start")
        self.twinfi_ok("vpn", "disconnect")
        paths.CONFIG_PATH.write_text("{")
        self.twinfi_ok("vpn", "connect")
        self.assertEqual(self.world.get("vpns"), ["home"])
        self.assertIn("damaged or gone", self.refused("vpn", "delete", "home"))


class KeeperTests(VpnFileTestCase):
    def test_it_connects_and_waits_longer_each_time(self) -> None:
        keeper = vpnfiles.Keeper()
        self.assertIsNone(keeper.look(0))
        self.update_world(vpn_fails="The connection attempt timed out")
        self.add()
        tries: List[float] = []
        now = 0.0

        def tried(_name: str) -> bool:
            tries.append(now)
            return True

        with mock.patch.object(nmvpn, "start", side_effect=tried):
            while now < 3000:
                keeper.look(now)
                now += 5
        self.assertEqual(tries, [0, 15, 45, 105, 225, *range(525, 3000, 300)])

    def test_it_brings_back_one_that_drops_and_no_other(self) -> None:
        self.add()
        keeper = vpnfiles.Keeper()
        self.assertIsNone(keeper.look(0))
        nmvpn.down("home")
        self.assertEqual(keeper.look(5), "home")
        self.assertEqual(self.world.get("vpns"), ["home"])
        self.twinfi_ok("vpn", "disconnect")
        self.assertIsNone(keeper.look(10))
        self.assertEqual(self.world.get("vpns"), [])

    def test_no_longer_wait_while_nothing_can_be_sent(self) -> None:
        """Offline, NetworkManager refuses at once: when this computer is back, the VPN soon is."""
        self.add()
        nmvpn.down("home")
        keeper = vpnfiles.Keeper()
        with mock.patch.object(nmvpn, "start", return_value=False) as tried:
            with self.assertLogs("twinfi_cli.services.vpnfiles", "WARNING") as logged:
                for now in range(0, 600, 5):
                    self.assertIsNone(keeper.look(now))
            self.assertEqual((tried.call_count, len(logged.output)), (40, 1))
        self.assertEqual(keeper.look(600), "home")

    def test_one_disconnected_just_now_stays_so(self) -> None:
        self.add()
        nmvpn.down("home")
        keeper = vpnfiles.Keeper()
        with lock.command_lock("vpn"):  # the command that does so
            self.assertIsNone(keeper.look(0))
        real = vpnfiles._wanted
        looks = iter([real(), None])  # and it is done right after the first look
        with mock.patch.object(vpnfiles, "_wanted", side_effect=lambda: next(looks)):
            self.assertIsNone(keeper.look(5))
        self.assertEqual(self.world.get("vpns"), [])

    def test_after_a_command_that_was_killed(self) -> None:
        self.add(OVPN, "one.ovpn")
        self.add(WG, "two.conf")
        for back, connected, brought in (
            ("one", False, ["one"]),
            ("one", True, ["two"]),  # NetworkManager went on without the command
            ("two", False, ["two"]),
            ("gone", False, []),
            (None, False, []),
        ):
            with self.subTest(back, connected=connected):
                for vpn in vpnfiles.imported():
                    vpnfiles._stop(vpn)
                vpnfiles._write(dataclasses.replace(vpnfiles.named("two"), connecting=True, back=back))
                if connected:
                    nmvpn.up("two")
                keeper = vpnfiles.Keeper()
                with vpnfiles._at_work("two"):  # it is still at it, however long that takes
                    self.assertIsNone(keeper.look(0))
                    self.assertTrue(vpnfiles.named("two").connecting)
                for now in (5, 10):
                    keeper.look(now)
                self.assertEqual([vpn.name for vpn in vpnfiles.imported() if vpn.wanted], brought)
                self.assertEqual(self.world.get("vpns"), brought)
                self.assertFalse(vpnfiles.named("two").connecting)

    def test_a_killed_command_and_a_new_boot(self) -> None:
        self.add()
        vpnfiles._write(dataclasses.replace(vpnfiles.named("home"), wanted=False, connecting=True))
        shutil.rmtree(paths.RUN_DIR)
        self.assertEqual([vpn.name for vpn in vpnfiles._abandoned()], ["home"])

    def test_it_leaves_one_on_its_way(self) -> None:
        self.add()
        nmvpn.down("home")
        with mock.patch.object(nmvpn, "active", return_value={nmvpn.uuid_of("home")}):
            self.assertIsNone(vpnfiles.Keeper().look(0))

    def test_the_watcher_does_it(self) -> None:
        self.add()
        self.twinfi_ok("vpn", "on", "home")
        self.twinfi_ok("start")
        nmvpn.down("home")
        said = watch_for(self, 40.0)
        self.assertIn("Connecting the VPN home", said)
        self.assertEqual(self.vpn()["interface"], "home")

    def test_a_failure_does_not_stop_the_watcher(self) -> None:
        memory = watch.Memory()
        with (
            mock.patch.object(memory.vpn_keeper, "look", side_effect=OSError("odd")),
            mock.patch.object(watch, "_report_unexpected") as told,
        ):
            watch.Watcher._keep_connected(memory)
        self.assertEqual(told.call_count, 1)

    def test_one_networkmanager_lost(self) -> None:
        self.add()
        self.update_world(saved={})
        (paths.SYSFS_NET / "home" / "statistics" / "rx_bytes").unlink()
        (paths.SYSFS_NET / "home" / "statistics").rmdir()
        (paths.SYSFS_NET / "home").rmdir()
        with self.assertLogs("twinfi_cli.services.vpnfiles", "WARNING"):
            self.assertIsNone(vpnfiles.Keeper().look(0))


class OthersTests(VpnFileTestCase):
    def test_disconnecting_waits_until_it_is_gone(self) -> None:
        interface = paths.SYSFS_NET / "home"
        interface.mkdir()
        with mock.patch("time.sleep", side_effect=lambda _seconds: interface.rmdir()) as slept:
            nmvpn.down("home")
        self.assertEqual(slept.call_count, 1)
        interface.mkdir()
        with mock.patch.object(nmvpn, "GONE_SECONDS", 0.0):  # it stays: go on
            nmvpn.down("home")

    def test_uninstalling_deletes_them(self) -> None:
        self.add()
        self.assertEqual(vpnfiles.delete_all(), ["home"])
        self.assert_no_trace()

    def test_a_report_names_neither(self) -> None:
        self.add(OVPN, "alpine-cat.ovpn")
        text = report.make()
        self.assertNotIn("alpine-cat", text)
        self.assertNotIn("vpn.example.com", text)
        self.assertIn("<vpn 1>", text)

    def test_a_report_names_no_deleted_one_either(self) -> None:
        more = "remote second.example 1194\n"
        self.add(OVPN + more, "alpine-cat.ovpn")
        self.assertNotIn("second.example", report.make())
        self.twinfi_ok("vpn", "disconnect")
        self.twinfi_ok("vpn", "delete", "alpine-cat")
        self.refused("vpn", "import", str(self.root / "brown-dog.ovpn"))
        self.refused("vpn", "import", str(self.root / "grey owl.conf"))
        self.add(OVPN, "shown.ovpn")
        self.refused("vpn", "connect", "pink-emu")
        self.refused("vpn", "import", self.file(OVPN), "--name", "tailscale-newt")
        self.update_world(vpn_fails="No valid secrets")
        self.refused("vpn", "import", self.file(OVPN), "--name", "red-fox")
        self.assertIn("Deleted the VPN alpine-cat", paths.LOG_PATH.read_text())
        text = report.make()
        for name in ("alpine-cat", "brown-dog", "grey owl", "pink-emu", "tailscale-newt", "red-fox"):
            self.assertNotIn(name, text)

    def test_the_settings_do_not_change(self) -> None:
        before = store.load()
        self.add()
        self.assertEqual(store.load(), before)
