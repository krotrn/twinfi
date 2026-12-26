"""What a problem report may not give away, however a program wrote it."""

from __future__ import annotations

import json
import unittest

from twinfi_cli.services.redact import Redactor


class RedactorTests(unittest.TestCase):
    def test_passwords_wherever_they_are(self) -> None:
        hide = Redactor(["hunter2hunter2", 'say "ä"\\ now'])
        self.assertEqual(hide("xhunter2hunter2x"), "x<password>x")
        self.assertEqual(hide(json.dumps({"a": 'say "ä"\\ now'})), '{"a": "<password>"}')
        self.assertEqual(hide(json.dumps({"a": 'say "ä"\\ now'}, ensure_ascii=False)), '{"a": "<password>"}')

    def test_passwords_it_was_not_told(self) -> None:
        hide = Redactor()
        self.assertEqual(hide("wpa_passphrase=some thing"), "wpa_passphrase=<password>")
        self.assertEqual(hide('  "psk": "some thing", "band": "a"'), '  "psk": "<password>", "band": "a"')
        self.assertEqual(hide("psk=" + "ab" * 32), "psk=<password>")
        self.assertEqual(hide("PMK " + "ab" * 32), "PMK <key>")
        self.assertEqual(hide("Set the password: sudo twinfi config"), "Set the password: sudo twinfi config")

    def test_names_keep_their_number(self) -> None:
        hide = Redactor()
        hide.add("network", "Café 📶", "Home")
        hide.add("name", "Mia's phone", "Jo")
        text = "Home, then Café 📶; HOME again, not Homestead. Mia's phone and Jo, not jo or Joan"
        self.assertEqual(
            hide(text),
            "<network 2>, then <network 1>; <network 2> again, not Homestead. <name 1> and <name 2>, not jo or Joan",
        )
        self.assertEqual(hide(json.dumps("Café 📶")), '"<network 1>"')
        self.assertEqual(hide(r"ssid Caf\xc3\xa9 \xf0\x9f\x93\xb6"), "ssid <network 1>")

    def test_a_longer_name_goes_first(self) -> None:
        hide = Redactor()
        hide.add("name", "Mia", "Mia's phone")
        self.assertEqual(hide("Mia's phone, Mia"), "<name 2>, <name 1>")

    def test_words_that_tell_nothing_stay(self) -> None:
        hide = Redactor()
        hide.add("network", "twinfi-hotspot", "", "  ")
        hide.add("name", "default", "7", "Ubuntu")
        text = "twinfi-hotspot default 7 Ubuntu"
        self.assertEqual(hide(text), text)

    def test_mac_addresses(self) -> None:
        hide = Redactor()
        self.assertEqual(
            hide("aa:bb:cc:dd:ee:ff AA-BB-CC-DD-EE-FF 02:00:00:00:00:01 ff:ff:ff:ff:ff:ff 00:00:00:00:00:00"),
            "<mac 1> <mac 1> <mac 2> ff:ff:ff:ff:ff:ff 00:00:00:00:00:00",
        )
        # A USB adapter's name is made of its address; the hotspot's interface has the start of it.
        self.assertEqual(hide("wlx00c0ca123456 wlx00c0ca123_ap wlan0_ap"), "wlx<adapter 1> wlx<adapter 1>_ap wlan0_ap")

        self.assertEqual(hide("Paused aa:bb:cc:dd:ee:ff: it has none"), "Paused <mac 1>: it has none")
        self.assertEqual(hide("client-id 01:aa:bb:cc:dd:ee:ff, 12:34:56"), "client-id <mac 1>, 12:34:56")

    def test_after_an_escape_in_json(self) -> None:
        hide = Redactor()
        hide.add("network", "Home")
        text = json.dumps("failed:\nHome is gone\naa:bb:cc:dd:ee:ff left “Home”")
        self.assertEqual(hide(text), r'"failed:\n<network 1> is gone\n<mac 1> left \u201c<network 1>\u201d"')

    def test_internet_addresses(self) -> None:
        hide = Redactor()
        self.assertEqual(
            hide("8.8.4.4 dev wlan0 src 192.168.1.7 via 203.0.114.9, 8.8.4.4."),
            "<address 1> dev wlan0 src 192.168.1.7 via <address 2>, <address 1>.",
        )
        same = "0.0.0.0/0 10.42.0.1/24 100.64.0.1 127.0.0.1 224.0.0.251 255.255.255.0 Linux 6.18.44 v1.2.3.4.5"
        self.assertEqual(hide(same), same)
        self.assertEqual(
            hide("inet6 2001:db9::1/64 fe80::c0:caff:fe12:3456%wlan0 fd12:3456::1 ::ffff:8.8.8.8"),
            "inet6 <address 3>/64 <address 4>%wlan0 <address 5> <address 6>",
        )
        same = "fe80::/64 ::1 ::/0 ff02::fb 12:34:56 std::string a::b::c"
        self.assertEqual(hide(same), same)

    def test_other_ways_to_tell_who_it_is(self) -> None:
        hide = Redactor()
        self.assertEqual(hide("/home/karan/x 123e4567-e89b-12d3-a456-426614174000"), "/home/<user>/x <uuid>")

    def test_it_learns_names_from_the_logs(self) -> None:
        hide = Redactor()
        text = "\n".join(
            [
                "\t\tssid My Net",
                "wlan0: Trying to associate with SSID 'Office'",
                "SME: Trying to authenticate (SSID='Neighbour' freq=2412 MHz)",
                "Activation: (wifi) connection 'Work' has security; ssid=\"Lab\"",
                'audit: op="connection-delete" name="Old Net" pid=1',
                "DHCPACK(wlan0_ap) 192.168.42.7 aa:bb:cc:dd:ee:ff Mias-iPhone",
                "client provides name: Bobs-Laptop",
                "SME: Trying to authenticate (SSID='The O'Brien House' freq=2412 MHz)",
                "Activation: (wifi) connection 'Zoë's' has security",
                r"""wlan0: ssid="Say \"Cheese\"" bssid=""",
                "Config: added 'ssid' value 'Netgear42'",
                'Activation: (wifi) Stage 2 of 5. Connected to wireless network "Upstairs"',
                'Stage 2 of 5 (Device Configure) successful. Started Wi-Fi Hotspot "Attic"',
                "AP-STA-CONNECTED aa:bb:cc:dd:ee:ff keyid=dea210f058b407db",
                "aa:bb:cc:dd:ee:ff is now called Grandma's tablet",
                "Set ssid = Basement for profile 'cellar'",
                "Hotspot 'Garage' up on wlan0_ap (channel 6)",
                "Guest network 'Garden', when the hotspot runs",
                "embarrassing.example is blocked for aa:bb:cc:dd:ee:ff",
                "embarrassed.example isn't blocked any more",
                "Olga has a password of their own",
                "Pavel's password doesn't work any more",
                "Made the group Teens",
                "2 devices in Toddlers",
                "Deleted the group Cousins: its limits don't hold any more",
                "Your WiFi connection to 'Library' will drop while the hotspot runs.",
                json.dumps({"connected_ssid": 'My "Café"', "hostname": "tablet"}),
            ]
        )
        hide.learn(text)
        hidden = hide(text)
        for name in (
            "My Net",
            "Office",
            "Neighbour",
            "Work",
            "Lab",
            "Old Net",
            "Mias-iPhone",
            "Bobs-Laptop",
            "Caf",
            "tablet",
            "Brien",
            "Zo",
            "Cheese",
            "Netgear42",
            "Upstairs",
            "Attic",
            "dea210",
            "Grandma",
            "Basement",
            "cellar",
            "Garage",
            "Garden",
            "embarrass",
            "Olga",
            "Pavel",
            "Teens",
            "Toddlers",
            "Cousins",
            "Library",
        ):
            self.assertNotIn(name, hidden)
        self.assertRegex(hidden, r"192\.168\.42\.7 <mac 1> <name \d>\n")

    def test_vpns_in_what_twinfi_and_openvpn_say(self) -> None:
        for text, *names in (
            ("pink wasn't added from a file. These were: red-fox, blue-cat", "pink", "red-fox", "blue-cat"),
            ("Which VPN? red-fox, blue-cat", "red-fox", "blue-cat"),
            ("Several VPNs are up (red-fox, blue-cat).", "red-fox", "blue-cat"),
            ("The VPN red-fox isn't up.", "red-fox"),
            ("This computer has a network interface red-fox already.", "red-fox"),
            (json.dumps({"message": "A VPN can't be called \"Anna's VPN\"."}), "Anna"),
            ("A VPN can't be called 'red fox'.", "red fox"),
            ("[nl-01.example.net] Peer Connection Initiated with [AF_INET]9.9.9.9:1194", "nl-01"),
            ("VERIFY ERROR: depth=0, error=x: CN=anna-home.example.net, serial=1", "anna-home"),
        ):
            with self.subTest(text):
                hide = Redactor()
                hide.learn(text)
                for name in names:
                    self.assertNotIn(name, hide(text))
        hide = Redactor()
        hide.learn("This computer has a network interface wlan0 already.")
        self.assertEqual(hide("wlan0"), "wlan0")

    def test_vpns_in_networkmanagers_messages(self) -> None:
        for text in (
            'vpn[0x5581,0a3517b8-7dd6-4a9d-be00-381bca6063dd,"red-fox"]: starting openvpn',
            'vpn-connection[0x5581,0a3517b8-7dd6-4a9d-be00-381bca6063dd,"red-fox",0]: Saw the service appear',
        ):
            with self.subTest(text):
                hide = Redactor()
                hide.learn(text)
                self.assertNotIn("red-fox", hide(text))
