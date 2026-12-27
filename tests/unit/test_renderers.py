"""Pure renderers/parsers for hostapd, dnsmasq, NetworkManager and subnets."""

import ipaddress
import unittest
from typing import Optional

from tests.support import FakeShell, isolate_paths
from twinfi_cli.core import paths
from twinfi_cli.core.errors import SetupError
from twinfi_cli.net import dnsmasq, hostapd, nm, subnet
from twinfi_cli.net.channels import Channel
from twinfi_cli.net.radio import BASIC, RadioMode


def conf(
    *,
    channel: Channel = Channel(6, "bg"),
    password: str = "secret123",
    country: Optional[str] = "IN",
    hidden: bool = False,
    accept_file: Optional[str] = None,
    deny_file: Optional[str] = None,
    mode: RadioMode = BASIC,
    wpa3: bool = False,
    psk_file: Optional[str] = None,
) -> hostapd.HostapdConfig:
    return hostapd.HostapdConfig(
        interface="wlo1_ap",
        channel=channel,
        country=country,
        ctrl_dir="/run/twinfi/hostapd",
        network=hostapd.Network("Café; #1", password, hidden, accept_file, deny_file, wpa3, psk_file),
        mode=mode,
    )


class HostapdTests(unittest.TestCase):
    def test_render_essentials(self) -> None:
        text = hostapd.render(conf())
        self.assertIn("ctrl_interface=/run/twinfi/hostapd\n", text)
        self.assertIn("ssid2=" + "Café; #1".encode().hex() + "\n", text)
        self.assertIn("hw_mode=g\n", text)
        self.assertIn("ieee80211n=1\n", text)
        self.assertIn("wmm_enabled=1\n", text)
        self.assertIn("country_code=IN\n", text)
        self.assertIn("wpa_passphrase=secret123\n", text)
        self.assertNotIn("ieee80211ac", text)

    def test_5ghz_enables_ac(self) -> None:
        text = hostapd.render(conf(channel=Channel(36, "a"), country=None))
        self.assertIn("hw_mode=a\n", text)
        self.assertIn("ieee80211ac=1\n", text)
        self.assertNotIn("country_code", text)

    def test_plain_mode_asks_for_nothing_extra(self) -> None:
        text = hostapd.render(conf(channel=Channel(149, "a")))
        for option in ("ht_capab", "vht_capab", "oper_chwidth", "ieee80211ax"):
            self.assertNotIn(option, text)

    def test_80mhz_wifi6(self) -> None:
        mode = RadioMode(width=80, secondary=-1, center=155, short_gi=(20, 40, 80), ax=True)
        lines = hostapd.render(conf(channel=Channel(153, "a"), mode=mode)).splitlines()
        for line in (
            "channel=153",
            "ht_capab=[HT40-][SHORT-GI-20][SHORT-GI-40]",
            "ieee80211ac=1",
            "vht_capab=[SHORT-GI-80]",
            "vht_oper_chwidth=1",
            "vht_oper_centr_freq_seg0_idx=155",
            "ieee80211ax=1",
            "he_oper_chwidth=1",
            "he_oper_centr_freq_seg0_idx=155",
        ):
            self.assertIn(line, lines)

    def test_80mhz_without_short_guard_interval_does_not_claim_it(self) -> None:
        mode = RadioMode(width=80, secondary=1, center=155, short_gi=(20, 40))
        lines = hostapd.render(conf(channel=Channel(149, "a"), mode=mode)).splitlines()
        # hostapd refuses to start when asked for a VHT capability the card lacks.
        self.assertFalse([line for line in lines if line.startswith("vht_capab")])
        self.assertIn("vht_oper_chwidth=1", lines)
        self.assertIn("vht_oper_centr_freq_seg0_idx=155", lines)

    def test_40mhz_leaves_the_80mhz_options_out(self) -> None:
        text = hostapd.render(conf(channel=Channel(149, "a"), mode=RadioMode(width=40, secondary=1)))
        self.assertIn("ht_capab=[HT40+]\n", text)
        self.assertNotIn("oper_chwidth", text)

    def test_wifi6_on_24ghz(self) -> None:
        text = hostapd.render(conf(mode=RadioMode(short_gi=(20,), ax=True)))
        self.assertIn("ht_capab=[SHORT-GI-20]\n", text)
        self.assertIn("ieee80211ax=1\n", text)
        self.assertNotIn("HT40", text)
        self.assertNotIn("ieee80211ac", text)

    def test_parse_channel(self) -> None:
        self.assertEqual(hostapd.parse_channel("state=ENABLED\nchannel=149\nsecondary_channel=1\n"), 149)
        self.assertIsNone(hostapd.parse_channel("state=ENABLED\n"))

    def test_open_broadcast_by_default(self) -> None:
        text = hostapd.render(conf())
        self.assertIn("ignore_broadcast_ssid=0\n", text)
        self.assertIn("macaddr_acl=0\n", text)
        self.assertNotIn("accept_mac_file", text)
        self.assertNotIn("deny_mac_file", text)

    def test_another_network_on_the_same_radio(self) -> None:
        channel, mode = Channel(36, "a"), RadioMode(width=80, center=42, secondary=1)
        before = conf(channel=channel, mode=mode, wpa3=True, accept_file="/a", deny_file="/d")
        wanted = conf(password="AB" * 32, channel=channel, mode=mode, hidden=True, psk_file="/p")
        changed = hostapd.with_network(hostapd.render(before), wanted.network)
        self.assertEqual(sorted(changed.splitlines()), sorted(hostapd.render(wanted).splitlines()))
        self.assertEqual(hostapd.with_network(changed, wanted.network), changed)

    def test_peoples_keys(self) -> None:
        self.assertIn("wpa_psk_file=/run/x\n", hostapd.render(conf(psk_file="/run/x")))
        self.assertNotIn("wpa_psk_file", hostapd.render(conf()))
        isolate_paths(self)
        paths.ensure_run_dir()
        hostapd.write_psks("IEEE", "x" * 8, {"Ana": "password"})  # IEEE 802.11's test vector
        key = "f42c6fc52df0ebef9ebb4b90b38a5f902e83fe1b135a70e23aed762e9710a12e"
        self.assertEqual(paths.HOSTAPD_PSKS.read_text(), f"keyid={hostapd._key_id('Ana')} 00:00:00:00:00:00 {key}\n")
        hostapd.write_psks("IEEE", "AB" * 32, {})  # reading the file again would forget a raw key
        self.assertEqual(paths.HOSTAPD_PSKS.read_text(), f"00:00:00:00:00:00 {'ab' * 32}\n")
        self.assertFalse(hostapd.takes_people())  # nothing runs

    def test_hidden_and_allowlist(self) -> None:
        text = hostapd.render(conf(hidden=True, accept_file="/run/twinfi/hostapd.accept"))
        self.assertIn("ignore_broadcast_ssid=1\n", text)
        self.assertIn("macaddr_acl=1\naccept_mac_file=/run/twinfi/hostapd.accept\n", text)
        self.assertEqual(
            hostapd.render_accept(["aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66"]), "aa:bb:cc:dd:ee:ff\n11:22:33:44:55:66\n"
        )

    def test_isolate(self) -> None:
        self.assertNotIn("ap_isolate", hostapd.render(conf()))
        cfg = conf()
        cfg.isolate = True
        self.assertIn("ap_isolate=1\n", hostapd.render(cfg))

    def test_raw_psk(self) -> None:
        psk = "AB" * 32
        self.assertIn(f"wpa_psk={psk.lower()}\n", hostapd.render(conf(password=psk)))

    def test_wpa3_transition_mode(self) -> None:
        self.assertIn("wpa_key_mgmt=WPA-PSK\n", hostapd.render(conf()))
        text = hostapd.render(conf(wpa3=True))
        self.assertIn("wpa_key_mgmt=WPA-PSK SAE\nieee80211w=1\nsae_require_mfp=1\n", text)
        # SAE needs the passphrase: with a raw key, WPA2 only.
        raw = hostapd.render(conf(wpa3=True, password="ab" * 32))
        self.assertIn("wpa_key_mgmt=WPA-PSK\n", raw)
        self.assertNotIn("ieee80211w", raw)

    def test_parse_all_sta(self) -> None:
        out = "aa:bb:cc:dd:ee:ff\nflags=[AUTH]\nAA:BB:CC:00:11:22\nrx_bytes=1\n"
        self.assertEqual(hostapd.parse_all_sta(out), ["aa:bb:cc:dd:ee:ff", "aa:bb:cc:00:11:22"])


class DnsmasqTests(unittest.TestCase):
    def test_search_domains(self) -> None:
        text = "# generated\nnameserver 127.0.0.53\nsearch Corp.Example. lan corp.example  # comment\n"
        self.assertEqual(dnsmasq.search_domains(text), ["corp.example", "lan"])
        self.assertEqual(dnsmasq.search_domains("domain old.example\nsearch new.example\n"), ["new.example"])
        self.assertEqual(dnsmasq.search_domains("search .\n"), [])
        # Nothing that could smuggle another option into dnsmasq.conf.
        self.assertEqual(dnsmasq.search_domains("search ok.example a,b x=y bad..name\n"), ["ok.example"])
        self.assertEqual(len(dnsmasq.search_domains("search " + " ".join(f"d{i}.x" for i in range(9)))), 6)

    def test_render_uses_host_resolvers(self) -> None:
        text = dnsmasq.render(dnsmasq.DnsmasqConfig("ap", "10.0.0.1", "10.0.0.10", "10.0.0.200", "/run/l"))
        self.assertNotIn("domain-search", text)
        with_domains = dnsmasq.render(
            dnsmasq.DnsmasqConfig("ap", "10.0.0.1", "10.0.0.10", "10.0.0.200", "/run/l", ["corp.example", "lan"])
        )
        self.assertIn("dhcp-option=option:domain-name,corp.example\n", with_domains)
        self.assertIn("dhcp-option=option:domain-search,corp.example,lan\n", with_domains)
        self.assertIn("listen-address=10.0.0.1\n", text)
        self.assertIn("dhcp-range=10.0.0.10,10.0.0.200,255.255.255.0,12h\n", text)
        self.assertNotIn("8.8.8.8", text)
        self.assertNotIn("no-resolv", text)
        self.assertNotIn("ANDROID_METERED", text)

    def test_render_metered(self) -> None:
        text = dnsmasq.render(
            dnsmasq.DnsmasqConfig("ap", "10.0.0.1", "10.0.0.10", "10.0.0.200", "/run/l", metered=True)
        )
        self.assertIn("dhcp-option-force=43,ANDROID_METERED\n", text)

    def test_render_fixed_addresses(self) -> None:
        cfg = dnsmasq.DnsmasqConfig("ap", "10.0.0.1", "10.0.0.10", "10.0.0.200", "/run/l")
        cfg.fixed = subnet.fixed("10.0.0.0/24", {"aa:bb:cc:dd:ee:ff": 50})
        self.assertIn("dhcp-host=aa:bb:cc:dd:ee:ff,10.0.0.50\n", dnsmasq.render(cfg))

    def test_render_ipv6(self) -> None:
        cfg = dnsmasq.DnsmasqConfig("ap", "10.0.0.1", "10.0.0.10", "10.0.0.200", "/run/l", ["corp.example"])
        self.assertNotIn("enable-ra", dnsmasq.render(cfg))
        cfg.ipv6_prefix, cfg.ipv6_gateway = "fd12:3456:789a:42::/64", "fd12:3456:789a:42::1"
        text = dnsmasq.render(cfg)
        self.assertIn("listen-address=fd12:3456:789a:42::1\n", text)  # DNS for devices that ask over IPv6
        self.assertIn("enable-ra\n", text)
        self.assertIn("dhcp-range=fd12:3456:789a:42::,ra-stateless,64,12h\n", text)  # SLAAC, and DNS by DHCPv6
        self.assertIn("dhcp-option=option6:dns-server,[::]\n", text)
        self.assertIn("dhcp-option=option6:domain-search,corp.example\n", text)

    def test_parse_leases(self) -> None:
        leases = dnsmasq.parse_leases("1 AA:BB:CC:DD:EE:FF 10.0.0.20 phone *\n2 11:22:33:44:55:66 10.0.0.21 * *\nbad\n")
        self.assertEqual(leases[0], {"mac": "aa:bb:cc:dd:ee:ff", "ip": "10.0.0.20", "hostname": "phone"})
        self.assertEqual(leases[1]["hostname"], "")
        self.assertEqual(len(leases), 2)


class KeyfileTests(unittest.TestCase):
    def test_render(self) -> None:
        text = nm.render_keyfile(
            interface="wlo1_ap",
            ssid="Hi;",
            password=" pa\\ss word",
            channel=Channel(36, "a"),
            cloned_mac="02:00:00:00:00:01",
            connection_uuid="u-1",
        )
        self.assertIn("id=twinfi-hotspot\n", text)
        self.assertIn("uuid=u-1\n", text)
        self.assertIn("interface-name=wlo1_ap\n", text)
        self.assertIn("ssid=72;105;59;\n", text)
        self.assertIn("band=a\nchannel=36\n", text)
        self.assertIn("cloned-mac-address=02:00:00:00:00:01\n", text)
        self.assertIn("psk=\\spa\\\\ss word\n", text)
        self.assertIn("[ipv4]\nmethod=shared", text)

    def test_render_without_mac(self) -> None:
        text = nm.render_keyfile(interface="wlo1", ssid="a", password="12345678", channel=Channel(1, "bg"))
        self.assertNotIn("cloned-mac-address", text)
        self.assertNotIn("hidden=", text)

    def test_render_channel_width(self) -> None:
        def keyfile(width: int = 20) -> str:
            return nm.render_keyfile(
                interface="wlo1", ssid="a", password="12345678", channel=Channel(149, "a"), width=width
            )

        self.assertIn("channel=149\nchannel-width=80\n", keyfile(width=80))
        self.assertNotIn("channel-width", keyfile())

    def test_render_hidden(self) -> None:
        text = nm.render_keyfile(interface="wlo1", ssid="a", password="12345678", channel=Channel(1, "bg"), hidden=True)
        self.assertIn("hidden=true\n", text)

    def test_render_metered(self) -> None:
        def keyfile(metered: bool) -> str:
            return nm.render_keyfile(
                interface="wlo1", ssid="a", password="12345678", channel=Channel(1, "bg"), metered=metered
            )

        self.assertIn("[connection]\n", keyfile(True))
        self.assertIn("metered=1\n", keyfile(True))
        self.assertIn("metered=2\n", keyfile(False))

    def test_render_isolate(self) -> None:
        def keyfile(isolate: bool) -> str:
            return nm.render_keyfile(
                interface="wlo1", ssid="a", password="12345678", channel=Channel(1, "bg"), isolate=isolate
            )

        self.assertIn("[wifi]\n", keyfile(True))
        self.assertIn("ap-isolation=1\n", keyfile(True))
        self.assertNotIn("ap-isolation", keyfile(False))


class NmVersionTests(unittest.TestCase):
    def test_ap_isolation_needs_1_28(self) -> None:
        for printed, version, expected in (
            ("nmcli tool, version 1.46.0\n", (1, 46), True),
            ("nmcli tool, version 1.28.0\n", (1, 28), True),
            ("nmcli tool, version 1.26.4\n", (1, 26), False),
            ("", None, False),
        ):
            with self.subTest(printed=printed):
                FakeShell().on("nmcli", "--version", stdout=printed).install(self)
                self.assertEqual(nm.version(), version)
                self.assertEqual(nm.has_ap_isolation(), expected)


class MeteredTests(unittest.TestCase):
    def test_announce_follows_the_setting(self) -> None:
        shell = FakeShell().on("nmcli", "-g", "METERED", stdout="no\n").install(self)
        self.assertTrue(nm.announce_metered("yes"))
        self.assertFalse(nm.announce_metered("no"))
        self.assertEqual(shell.calls, [])  # only "auto" asks NetworkManager

    def test_auto_follows_the_computer(self) -> None:
        for printed, expected in (
            ("yes", True),
            ("yes (guessed)", True),
            ("no", False),
            ("no (guessed)", False),
            ("unknown", False),
        ):
            with self.subTest(printed=printed):
                FakeShell().on("nmcli", "-g", "METERED", "general", stdout=printed + "\n").install(self)
                self.assertEqual(nm.announce_metered("auto"), expected)

    def test_auto_without_networkmanager(self) -> None:
        FakeShell().on("nmcli", rc=127, stdout="yes").install(self)
        self.assertFalse(nm.announce_metered("auto"))


class UnmanagedConfTests(unittest.TestCase):
    def test_appends_instead_of_replacing_user_settings(self) -> None:
        text = nm.render_unmanaged_conf("wlo1_ap")
        self.assertIn("[keyfile]\nunmanaged-devices+=interface-name:wlo1_ap\n", text)

    def test_holds_against_an_exception_in_the_users_settings(self) -> None:
        text = nm.render_unmanaged_conf("wlo1_ap", "wlo1_gu")
        self.assertIn("[device-twinfi]\nmatch-device=interface-name:wlo1_ap,interface-name:wlo1_gu\nmanaged=0\n", text)


class SubnetTests(unittest.TestCase):
    def test_first_candidate_when_free(self) -> None:
        self.assertEqual(str(subnet.pick([])), "192.168.42.0/24")

    def test_skips_overlapping(self) -> None:
        used = [ipaddress.IPv4Network("192.168.42.0/24"), ipaddress.IPv4Network("10.0.0.0/8")]
        self.assertEqual(str(subnet.pick(used)), "172.30.42.0/24")

    def test_all_taken(self) -> None:
        with self.assertRaises(SetupError):
            subnet.pick([ipaddress.IPv4Network("0.0.0.0/1"), ipaddress.IPv4Network("128.0.0.0/1")])

    def test_parse_networks_ignores_default_routes(self) -> None:
        text = "2: wlo1    inet 192.168.1.5/24 brd 192.168.1.255\ndefault via 192.168.1.1 dev wlo1\n0.0.0.0/0 dev x\n"
        self.assertEqual([str(n) for n in subnet.parse_networks(text)], ["192.168.1.0/24"])

    def test_parse_networks_skips_what_only_looks_like_a_network(self) -> None:
        text = "inet 300.1.2.3/24 scope global\nunreachable 10.9.0.0/33\ninet 192.168.1.5/24 brd 192.168.1.255\n"
        self.assertEqual([str(n) for n in subnet.parse_networks(text)], ["192.168.1.0/24"])

    def test_addresses(self) -> None:
        self.assertEqual(
            subnet.addresses(ipaddress.IPv4Network("10.42.42.0/24")), ("10.42.42.1", "10.42.42.10", "10.42.42.200")
        )


if __name__ == "__main__":
    unittest.main()
