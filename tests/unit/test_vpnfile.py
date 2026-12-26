from __future__ import annotations

import base64
import unittest
from typing import Dict, Optional

from twinfi_cli.config import vpnfile
from twinfi_cli.core.errors import UsageError

CERT = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----"
KEY = "-----BEGIN PRIVATE KEY-----\nMIIE\n-----END PRIVATE KEY-----"
LOCKED = "-----BEGIN ENCRYPTED PRIVATE KEY-----\nMIIE\n-----END ENCRYPTED PRIVATE KEY-----"
OLD_LOCKED = "-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\n\nMIIE\n-----END RSA PRIVATE KEY-----"
STATIC = "-----BEGIN OpenVPN Static key V1-----\n00ff\n-----END OpenVPN Static key V1-----"
OVPN = f"client\ndev tun\nproto udp\nremote vpn.example.com 1194\n<ca>\n{CERT}\n</ca>\n"
A, B = (base64.b64encode(bytes([n]) * 32).decode() for n in (1, 2))
WG = f"""[Interface]
PrivateKey = {A}
Address = 10.2.0.2/32, fd00::2/128
DNS = 10.2.0.1, home.example

[Peer]
PublicKey = {B}
AllowedIPs = 0.0.0.0/0, ::/0
Endpoint = vpn.example.com:51820
"""


def beside(files: Dict[str, bytes]) -> vpnfile.Beside:
    def read(name: str) -> bytes:
        if name not in files:
            raise FileNotFoundError(name)
        return files[name]

    return read


class ReadTestCase(unittest.TestCase):
    def openvpn(self, text: str, files: Optional[Dict[str, bytes]] = None) -> vpnfile.OpenVpn:
        found = vpnfile.read(text, beside(files) if files is not None else None)
        assert isinstance(found, vpnfile.OpenVpn), found
        # What is passed on to root, or sent by the app, says the same again.
        again = vpnfile.read(found.text())
        assert isinstance(again, vpnfile.OpenVpn), again
        self.assertEqual((again.options, again.files, again.login), (found.options, found.files, found.login))
        return found

    def wireguard(self, text: str) -> vpnfile.WireGuard:
        found = vpnfile.read(text)
        assert isinstance(found, vpnfile.WireGuard), found
        self.assertEqual(vpnfile.read(found.text()), found)
        return found

    def refused(self, text: str, *words: str, files: Optional[Dict[str, bytes]] = None) -> UsageError:
        with self.assertRaises(UsageError) as caught:
            vpnfile.read(text, beside(files) if files is not None else None)
        said = " ".join([caught.exception.message, *caught.exception.hints])
        for word in words:
            self.assertIn(word, said)
        return caught.exception


class WhatItIsTests(ReadTestCase):
    def test_neither(self) -> None:
        for text in (
            "",
            "\n# only a comment\n",
            "hello there",
            '{"a": 1}',
            "<html></html>",
            "conn ike\n  keyexchange=ikev2\n",
        ):
            with self.subTest(text):
                self.refused(text, "neither an OpenVPN nor a WireGuard file")

    def test_not_text(self) -> None:
        self.refused("client\0", "isn't a text file")
        self.refused("#" * (vpnfile.LARGEST + 1), "too large")

    def test_from_bytes(self) -> None:
        self.assertEqual(vpnfile.decode("\ufeffremote é".encode()), "remote é")
        for data in (b"\xff\xfe\x00", b"PK\x03\x04\xff", b"\0"):
            with self.subTest(data), self.assertRaises(UsageError):
                vpnfile.decode(data)

    def test_windows_line_ends_and_a_byte_order_mark(self) -> None:
        self.assertEqual(self.openvpn("\ufeff" + OVPN.replace("\n", "\r\n")), self.openvpn(OVPN))
        self.assertEqual(self.wireguard("\ufeff" + WG.replace("\n", "\r\n")), self.wireguard(WG))


class NameTests(unittest.TestCase):
    def test_a_name_from_the_file(self) -> None:
        for file, name in (
            ("home.ovpn", "home"),
            ("/tmp/My VPN (1).ovpn", "My-VPN-1"),
            ("us-newyork.example-provider.com.udp.ovpn", "us-newyork.exam"),
            ("wg0.conf", "wg0"),
            ("été.conf", "t"),
            ("日本.conf", "vpn"),
            ("--x--.conf", "x"),
            ("auto.conf", "vpn-auto"),
            ("tailscale0.conf", "vpn-tailscale0"),
            (".conf", "vpn"),
            ("-", "vpn"),
            ("home_AP.ovpn", "home-AP"),
            ("home.json.conf", "home-json"),
            ("twinfi-hotspot.conf", "vpn-twinfi-hots"),
            ("abcdefghijklmn-op.ovpn", "abcdefghijklmn"),
        ):
            with self.subTest(file):
                self.assertEqual(vpnfile.name_for(file), name)
                self.assertEqual(vpnfile.valid_name(name), name)

    def test_names_that_cannot_be(self) -> None:
        for name in (
            "",
            "sixteen-letters-",
            "a b",
            "a/b",
            "..",
            ".",
            "auto",
            "OFF",
            "none",
            "lo",
            "all",
            "-x",
            "tailscale0",
            "é",
            "a\n",
            "twinfi-hotspot",
            "wlan0_ap",
            "wlan0_gu",
            "home.json",
        ):
            with self.subTest(name), self.assertRaises(UsageError):
                vpnfile.valid_name(name)


class OpenVpnTests(ReadTestCase):
    def test_a_whole_one(self) -> None:
        found = self.openvpn(OVPN)
        self.assertEqual(found.server, "vpn.example.com")
        self.assertEqual(found.files, {"ca": CERT.encode() + b"\n"})
        self.assertFalse(found.asks_login or found.locked)
        self.assertEqual(found.notes, [])
        self.assertFalse(found.tap)
        self.assertTrue(self.openvpn(OVPN.replace("dev tun", "dev tap0")).tap)
        self.assertTrue(self.openvpn(OVPN.replace("dev tun", "dev x\ndev-type tap")).tap)

    def test_as_networkmanager_gets_it(self) -> None:
        found = self.openvpn(f'key-direction 1\n{OVPN}<tls-auth>\n{STATIC}\n</tls-auth>\ntls-cipher "A B"\n')
        text = found.placed("home", {"ca": "/etc/x y/ca", "tls-auth": "/etc/x/ta"})
        self.assertIn("dev home\ndev-type tun\n", text)
        self.assertIn('ca "/etc/x y/ca"\n', text)
        self.assertIn("tls-auth /etc/x/ta 1\n", text)
        self.assertIn('tls-cipher "A B"\n', text)
        self.assertNotIn("dev tun", text)
        self.assertNotIn("<", text)

    def test_the_direction_beside_the_file(self) -> None:
        found = self.openvpn(OVPN + "tls-auth ta.key 1\n", {"ta.key": STATIC.encode()})
        self.assertIn("tls-auth /ta 1", found.placed("x", {"ca": "/c", "tls-auth": "/ta"}))

    def test_the_direction_of_a_key_inside(self) -> None:
        found = self.openvpn(f"{OVPN}tls-auth [inline] 1\n<tls-auth>\n{STATIC}\n</tls-auth>\n")
        self.assertIn("tls-auth /ta 1", found.placed("x", {"ca": "/c", "tls-auth": "/ta"}))

    def test_dns_servers(self) -> None:
        found = self.openvpn(
            f"{OVPN}dhcp-option DNS 10.0.0.53\ndhcp-option dns6 fd00::53\ndhcp-option DOMAIN corp.example\n"
            "dhcp-option DNS bad\ndhcp-option DOMAIN a;b\ndhcp-option WINS 10.0.0.9\ndhcp-option\n"
        )
        again = vpnfile.read(found.text())
        assert isinstance(again, vpnfile.OpenVpn)
        for each in (found, again):
            self.assertEqual((each.dns, each.search), (["10.0.0.53", "fd00::53"], ["corp.example"]))
        self.assertNotIn("dhcp-option", found.placed("x", {"ca": "/c"}))

    def test_files_beside_it(self) -> None:
        text = 'client\nremote h\nca "my ca.crt"\ncert c.crt # mine\nkey k.key\n'
        files = {"my ca.crt": CERT.encode(), "c.crt": CERT.encode(), "k.key": KEY.encode()}
        self.assertEqual(set(self.openvpn(text, files).files), {"ca", "cert", "key"})
        self.refused(text, "k.key", "isn't there", files={k: v for k, v in files.items() if k != "k.key"})
        self.refused(text, "my ca.crt", "are in files of their own")
        self.refused(text, "k.key", "empty", files={**files, "k.key": b""})
        self.refused(text, "k.key", "too large", files={**files, "k.key": b"x" * (vpnfile.LARGEST + 1)})

    def test_a_pkcs12_file(self) -> None:
        found = self.openvpn("client\nremote h\npkcs12 me.p12\n", {"me.p12": b"0\x82\xff"})
        self.assertEqual(found.files, {"pkcs12": b"0\x82\xff"})
        self.assertTrue(found.may_be_locked and not found.locked)
        self.refused("client\nremote h\n<pkcs12>\n!!!\n</pkcs12>\n", "pkcs12")

    def test_a_login(self) -> None:
        asks = self.openvpn(OVPN + "auth-user-pass\n")
        self.assertTrue(asks.asks_login)
        self.assertEqual(asks.login, vpnfile.Login())
        inline = self.openvpn(f"{OVPN}<auth-user-pass>\nme\n p,w \n</auth-user-pass>\n")
        self.assertEqual(inline.login, vpnfile.Login("me", " p,w "))
        there = self.openvpn(OVPN + "auth-user-pass pass.txt\n", {"pass.txt": b"me\r\nsecret\r\n"})
        self.assertEqual(there.login, vpnfile.Login("me", "secret"))
        for files in ({}, {"pass.txt": b""}, {"pass.txt": b"\xff"}, None):
            with self.subTest(files):  # asked for instead
                self.assertEqual(self.openvpn(OVPN + "auth-user-pass pass.txt\n", files).login, vpnfile.Login())
        only_name = self.openvpn(OVPN + "auth-user-pass pass.txt\n", {"pass.txt": b"me\n"})
        self.assertEqual(only_name.login, vpnfile.Login("me", ""))

    def test_a_login_from_a_file_that_is_not_for_it(self) -> None:
        """Its lines go to the VPN's server, and root reads it: evil.ovpn may name /etc/shadow."""
        for name, holds in (
            ("/etc/shadow", b"root:x\nbin:x\n"),
            ("../pass.txt", b"me\nsecret\n"),
            ("sub/pass.txt", b"me\nsecret\n"),
            (".netrc", b"machine x\npassword y\n"),
            ("id_rsa", b"-----BEGIN\nMIIE\n-----END\n"),
        ):
            with self.subTest(name):
                text = f"{OVPN}auth-user-pass {name}\naskpass {name}\n"
                self.assertEqual(self.openvpn(text, {name: holds}).login, vpnfile.Login())
                self.refused(f"{OVPN}http-proxy h 8080 {name} basic\n", "proxy", files={name: holds})
        self.refused(f"{OVPN}http-proxy h 8080\nhttp-proxy-user-pass x\n", "proxy")
        self.assertIn("http-proxy h 8080\n", self.openvpn(f"{OVPN}http-proxy h 8080\n").text())

    def test_the_login_given(self) -> None:
        found = self.openvpn(OVPN + "auth-user-pass\n").with_login(vpnfile.Login("me", "x", "k"))
        again = vpnfile.read(found.text())
        assert isinstance(again, vpnfile.OpenVpn)
        self.assertEqual(again.login, vpnfile.Login("me", "x", "k"))
        with self.assertRaises(UsageError):
            found.with_login(vpnfile.Login("me", "a\nb"))

    def test_no_password_reaches_the_file_networkmanager_reads(self) -> None:
        found = self.openvpn(f"{OVPN}<auth-user-pass>\nme\nsecret\n</auth-user-pass>\n")
        text = found.placed("x", {"ca": "/c"})
        self.assertNotIn("secret", text)
        self.assertIn("auth-user-pass\n", text)
        self.assertNotIn("secret", repr(found))

    def test_a_locked_key(self) -> None:
        for key in (LOCKED, OLD_LOCKED):
            self.assertTrue(self.openvpn(f"{OVPN}<key>\n{key}\n</key>\n").locked)
        found = self.openvpn(f"{OVPN}askpass k.txt\n<key>\n{LOCKED}\n</key>\n", {"k.txt": b"open\n"})
        self.assertEqual(found.login.passphrase, "open")
        self.assertFalse(self.openvpn(f"{OVPN}<key>\n{KEY}\n</key>\n").locked)

    def test_commands_are_refused(self) -> None:
        for line in (
            "up /tmp/x.sh",
            "--up /tmp/x.sh",
            "down 'rm -rf /'",
            "route-up x",
            "route-pre-down x",
            "ipchange x",
            "tls-verify x",
            "auth-user-pass-verify x via-env",
            "client-connect x",
            "learn-address x",
            "plugin /x.so",
            "iproute /x",
            "up /home/me/update-resolv-conf-not",
        ):
            with self.subTest(line):
                self.refused(f"{OVPN}{line}\n", "runs a command", "line 10", line.lstrip("-").split()[0])

    def test_the_usual_dns_scripts_are_left_out(self) -> None:
        found = self.openvpn(
            f"{OVPN}script-security 2\nup /etc/openvpn/update-resolv-conf\ndown /etc/openvpn/update-resolv-conf\n"
            "up '/usr/bin/update-systemd-resolved'\ndown-pre\nup-restart\n"
        )
        self.assertNotIn("update-", found.text())
        self.assertNotIn("script-security", found.text())
        self.assertEqual(len(found.notes), 1)
        self.assertIn("DNS", found.notes[0])

    def test_what_twinfi_cannot_do(self) -> None:
        for line, word in (
            ("static-challenge 'Code' 1", "changes each time"),
            ("pkcs11-id x", "smart card"),
            ("cryptoapicert x", "smart card"),
            ("config other.ovpn", "another file"),
            ("server 10.8.0.0 255.255.255.0", "server"),
            ("mode server", "server"),
        ):
            with self.subTest(line):
                self.refused(f"{OVPN}{line}\n", word)
        self.refused("client\ndev tun\nca x\n", "names no server", files={"x": b"x"})

    def test_what_networkmanager_leaves_out_is_said(self) -> None:
        found = self.openvpn(f"{OVPN}pull-filter ignore x\nroute-nopull\nverb 3\nsetenv opt block-outside-dns\n")
        self.assertEqual(len(found.notes), 1)
        self.assertIn("pull-filter, route-nopull", found.notes[0])

    def test_ipv6_that_is_not_blocked_is_said(self) -> None:
        self.assertIn("can't block IPv6", self.openvpn(f"{OVPN}block-ipv6\n").notes[0])

    def test_connection_blocks(self) -> None:
        found = self.openvpn(
            "client\n<connection>\nremote a.example 443\nproto tcp\n</connection>\n"
            "<connection>\nremote b.example\nport 53\n</connection>\nca c\n",
            {"c": CERT.encode()},
        )
        self.assertIn("remote a.example 443 tcp\n", found.text())
        self.assertIn("remote b.example 53\n", found.text())
        self.assertEqual(found.server, "a.example")
        block = "<connection>\nremote a.example\nproto tcp\n</connection>\n"
        for text, port in (
            (f"port 443\n{block}", 443),
            (f"{block}rport 443\n", 443),
            (block, 1194),
            (f"port 443\n{block.replace('proto', 'rport 53' + chr(10) + 'proto')}", 53),
        ):
            with self.subTest(text):
                found = self.openvpn(f"client\n{text}ca c\n", {"c": CERT.encode()})
                self.assertIn(f"remote a.example {port} tcp\n", found.text())
        self.refused("client\n<connection>\nup x\nremote a\n</connection>\n", "runs a command")

    def test_broken_ones(self) -> None:
        self.refused(f"{OVPN}<key>\n{KEY}\n", "<key>", "no end")
        self.refused(f"{OVPN}<strange>\nx\n</strange>\n", "<strange>")
        self.refused(f'{OVPN}cipher "AES\n', "line 10", "quote")
        self.refused(f"{OVPN}<key>\n</key>\n", "key", "empty")

    def test_quotes_and_comments(self) -> None:
        self.assertEqual(vpnfile.words('a \'b \\c\' "d\\"e" f\\ g # no'), ["a", "b \\c", 'd"e', "f g"])
        self.assertEqual(vpnfile.words("; no"), [])
        self.assertEqual(vpnfile.words("a b#c"), ["a", "b#c"])
        for word in ("a", "a b", 'q"\\', "", "#x", "it's"):
            self.assertEqual(vpnfile.words(vpnfile.quoted(word)), [word])


class WireGuardTests(ReadTestCase):
    def test_a_whole_one(self) -> None:
        found = self.wireguard(WG)
        self.assertEqual(found.server, "vpn.example.com")
        self.assertEqual(found.addresses, ["10.2.0.2/32", "fd00::2/128"])
        self.assertEqual((found.dns, found.search), (["10.2.0.1"], ["home.example"]))
        self.assertEqual(found.peers[0].allowed, ["0.0.0.0/0", "::/0"])
        self.assertEqual(found.notes, [])
        self.assertNotIn(A, repr(found))

    def test_a_comment_after_the_section(self) -> None:
        self.assertEqual(vpnfile.read(WG.replace("[Interface]", "[Interface] # my laptop")).kind, "wireguard")

    def test_everything_it_can_say(self) -> None:
        found = self.wireguard(
            f"[interface]\nprivatekey={A} # mine\naddress=10.0.0.2\nAddress=10.0.0.3/24\nMTU=1380\nListenPort=5\n"
            f"FwMark=0x10\nTable=off\nSaveConfig=true\n[Peer]\npublickey={B}\nPresharedKey={A}\nPersistentKeepalive=25\n"
            f"AllowedIPs=10.0.0.1/8\nAllowedIPs=\nEndpoint=[2001:db8::1]:51820\n[Peer]\nPublicKey={A}\n"
        )
        self.assertEqual(found.addresses, ["10.0.0.2/32", "10.0.0.3/24"])
        self.assertEqual((found.mtu, found.port, found.mark, found.table), (1380, 5, 16, "off"))
        self.assertEqual(found.peers[0].allowed, ["10.0.0.0/8"])
        self.assertEqual((found.peers[0].keepalive, found.peers[0].shared), (25, A))
        self.assertEqual(found.server, "2001:db8::1")
        self.assertEqual(len(found.peers), 2)

    def test_commands_are_refused(self) -> None:
        for key in ("PreUp", "PostUp", "PreDown", "postdown"):
            with self.subTest(key):
                self.refused(WG.replace("DNS", f"{key} = iptables -A x\nDNS"), "runs a command", key, "line 4")

    def test_broken_ones(self) -> None:
        for old, new, word in (
            (f"PrivateKey = {A}\n", "", "PrivateKey"),
            (A, "short", "PrivateKey"),
            (B, B[:-4], "PublicKey"),
            (f"PublicKey = {B}\n", "", "PublicKey"),
            ("Address = 10.2.0.2/32, fd00::2/128\n", "", "Address"),
            ("10.2.0.2/32", "10.2.0.300", "Address"),
            ("0.0.0.0/0", "nowhere", "AllowedIPs"),
            (":51820", "", "Endpoint"),
            (":51820", ":99999", "Endpoint"),
            ("vpn.example.com", "a b", "Endpoint"),
            ("Endpoint = vpn.example.com:51820\n", "", "names no server"),
            ("DNS = 10.2.0.1", "DNS 10.2.0.1", "line 4"),
            ("DNS", "MTU = x\nDNS", "MTU"),
            ("DNS", "Jc = 4\nDNS", "AmneziaWG"),
            ("DNS", "Strange = 4\nDNS", "Strange"),
            ("[Peer]", "[Pear]", "[Pear]"),
        ):
            with self.subTest(new or f"no {word}"):
                self.assertIn(old, WG)
                self.refused(WG.replace(old, new), word)
        self.refused(WG.partition("[Peer]")[0], "[Peer]")
        self.refused(WG + "[Peer]" + WG.partition("[Peer]")[2], "twice")
        self.refused("PrivateKey = x\n" + WG, "line 1")

    def test_what_the_hotspot_lacks_is_said(self) -> None:
        for old, new, word in (
            ("10.2.0.2/32, ", "", "IPv4"),
            ("0.0.0.0/0, ::/0", "10.0.0.0/8", "only some addresses"),
            (", fd00::2/128", "", "own IPv6 connections go past"),
            (", ::/0", "", "own IPv6 connections go past"),
        ):
            with self.subTest(word):
                self.assertIn(word, " ".join(self.wireguard(WG.replace(old, new)).notes))
        halves = self.wireguard(WG.replace("0.0.0.0/0", "0.0.0.0/1, 128.0.0.0/1"))
        self.assertEqual(halves.notes, [])


if __name__ == "__main__":
    unittest.main()
