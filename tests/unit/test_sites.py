from __future__ import annotations

import http.client
import os
import unittest
import unittest.mock as mock
import urllib.error
from datetime import datetime, timezone

from tests.support import FakeShell, isolate_paths, start_patch
from twinfi_cli.config import model, sites, validate
from twinfi_cli.core import paths
from twinfi_cli.core.errors import SetupError, UsageError
from twinfi_cli.net import adlist, sitefilter, supervisor

AP = "wlo1_ap"
A, B, C = "aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66", "12:34:56:78:9a:bc"


class NamesTests(unittest.TestCase):
    def test_what_people_type(self) -> None:
        for typed, site in {
            "example.com": "example.com",
            " https://www.Example.com/page?q=1 ": "example.com",
            "http://user@example.com:8080#top": "example.com",
            "m.example.co.uk.": "m.example.co.uk",
            "www.com": "www.com",  # that one is its name
            "TikTok": "tiktok",
            "münchen.de": "xn--mnchen-3ya.de",
            "https://www.gov.uk/": "www.gov.uk",  # not every site under gov.uk
            "www.bbc.co.uk": "bbc.co.uk",
        }.items():
            self.assertEqual(sites.site(typed), site, typed)

    def test_what_is_no_site(self) -> None:
        # The last could add an option to dnsmasq's configuration.
        # "faß.de" would be blocked as fass.de, another site.
        for typed in (
            "",
            "com",
            "faß.de",
            "192.168.1.1",
            "a b.com",
            "-a.com",
            "a..com",
            "é" * 80 + ".com",
            "a.com\nport=1",
        ):
            with self.assertRaises(UsageError, msg=typed):
                sites.site(typed)

    def test_names(self) -> None:
        self.assertEqual(sites.names(["b.com", "a.b.com", "x.a.b.com", "ab.com"]), ["ab.com", "b.com"])
        self.assertIn("youtu.be", sites.names(["youtube"]))
        for key, service in sites.SERVICES.items():
            self.assertTrue(all(sites.is_name(name) for name in service.sites), key)
            self.assertEqual(sites.site(service.title), key)
        self.assertEqual((sites.title("tiktok"), sites.title("a.com")), ("TikTok", "a.com"))


class SettingsTests(unittest.TestCase):
    def test_values(self) -> None:
        self.assertEqual(validate.profile_value("blocked_sites", "TikTok, a.com a.com"), ["tiktok", "a.com"])
        self.assertIsNone(validate.profile_value("blocked_sites", ""))
        self.assertEqual(
            validate.profile_value("client_blocked_sites", f"{A.upper()}=tiktok+a.com, {B}=b.com"),
            {A: ["tiktok", "a.com"], B: ["b.com"]},
        )
        for bad in (f"{A}", f"{A}=nothing", "x=a.com"):
            with self.assertRaises(UsageError, msg=bad):
                validate.profile_value("client_blocked_sites", bad)

    def test_stored(self) -> None:
        config = model.normalize(
            {
                "block_ads": True,
                "blocked_sites": ["tiktok", "a service of a later version", "a.com", "a.com", 5],
                "client_blocked_sites": {A: ["a.com", ""], "bad": ["a.com"], B: [], C: "b.com"},
            }
        )
        self.assertTrue(config["block_ads"])
        self.assertEqual(config["blocked_sites"], ["tiktok", "a.com"])
        self.assertEqual(config["client_blocked_sites"], {A: ["a.com"], C: ["b.com"]})
        self.assertEqual(
            model.normalize({"client_blocked_sites": f"{A}=a.com"})["client_blocked_sites"], {A: ["a.com"]}
        )
        self.assertIsNone(model.normalize({"client_blocked_sites": "x"})["client_blocked_sites"])
        self.assertIsNone(model.normalize({"blocked_sites": 5})["blocked_sites"])

    def test_blocking(self) -> None:
        config = model.normalize({})
        self.assertTrue(model.set_site_blocked(config, "a.com", True))
        self.assertFalse(model.set_site_blocked(config, "a.com", True))
        self.assertTrue(model.set_site_blocked(config, "a.com", True, A))  # of its own: stays when everyone's goes
        self.assertTrue(model.set_site_blocked(config, "a.com", False))
        self.assertEqual((config["blocked_sites"], config["client_blocked_sites"]), (None, {A: ["a.com"]}))
        self.assertTrue(model.set_site_blocked(config, "a.com", False, A))
        self.assertIsNone(config["client_blocked_sites"])
        self.assertTrue(model.set_block_ads(config, True))
        self.assertFalse(model.set_block_ads(config, True))


class AdListTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)

    def hosts(self, count: int = 2000) -> bytes:
        return "\n".join(["127.0.0.1 localhost", *(f"0.0.0.0 ads{n}.example.com" for n in range(count))]).encode()

    def test_only_names_get_through(self) -> None:
        text = """# a comment
127.0.0.1 localhost localhost.localdomain
0.0.0.0 0.0.0.0
0.0.0.0 Ads.example.com   # and why
0.0.0.0 under.ads.example.com
0.0.0.0 evil/addn-hosts=/etc/shadow
::1 ip6.example.com
0.0.0.0
"""
        self.assertEqual(adlist.parse(text), ["ads.example.com"])

    def test_update(self) -> None:
        self.assertEqual((adlist.info(), adlist.load()), (None, []))
        with mock.patch.object(adlist, "_download", return_value=self.hosts()):
            self.assertEqual(adlist.update(), 2000)
        os.utime(paths.AD_LIST, (0, 0))
        epoch = datetime.fromtimestamp(0, timezone.utc).isoformat()
        self.assertEqual(adlist.info(), {"names": 2000, "updated_at": epoch})
        self.assertEqual(len(adlist.load()), 2000)
        # A sign-in page instead of the list: the old one stays.
        with (
            mock.patch.object(adlist, "_download", return_value=b"<html>Sign in</html>"),
            self.assertRaisesRegex(SetupError, "isn't the ad list"),
        ):
            adlist.update()
        self.assertEqual(len(adlist.load()), 2000)

    def test_download(self) -> None:
        with mock.patch("urllib.request.urlopen") as urlopen:
            response = urlopen.return_value.__enter__.return_value
            for length, limits, problem in (
                ("4", {"MAX_BYTES": 4}, None),
                (None, {"MAX_BYTES": 4}, None),
                ("9", {"MAX_BYTES": 4}, "cut off"),
                ("4", {"MAX_BYTES": 1}, "larger"),
                ("4", {"DEADLINE": -1.0}, "too long"),
            ):
                response.headers = {"Content-Length": length} if length else {}
                response.read.side_effect = [b"ab", b"cd", b""]
                with self.subTest(problem), mock.patch.multiple(adlist, **limits):
                    if problem is None:
                        self.assertEqual(adlist._download(), b"abcd")
                    else:
                        with self.assertRaisesRegex(SetupError, problem):
                            adlist._download()
            urlopen.side_effect = http.client.BadStatusLine("?")
            with self.assertRaises(SetupError):
                adlist._download()
            urlopen.side_effect = urllib.error.URLError("offline")
            with self.assertRaisesRegex(SetupError, "offline"):
                adlist._download()

    def test_it_cannot_be_saved(self) -> None:
        with (
            mock.patch.object(adlist, "_download", return_value=self.hosts()),
            mock.patch("twinfi_cli.core.fsutil.atomic_write", side_effect=OSError("disk full")),
            self.assertRaisesRegex(SetupError, "disk full"),
        ):
            adlist.update()

    def test_a_damaged_list(self) -> None:
        paths.DATA_DIR.mkdir()
        paths.AD_LIST.write_text("a.com\nport=1\n")
        self.assertIsNone(adlist.info())
        self.assertEqual(adlist.load(), ["a.com"])


class AnswersTests(unittest.TestCase):
    def test_waits_for_the_port(self) -> None:
        with mock.patch("twinfi_cli.net.ports.in_use", side_effect=[False, True]):
            self.assertTrue(sitefilter._answers(10053))
        with (
            mock.patch("twinfi_cli.net.ports.in_use", return_value=False),
            mock.patch.object(sitefilter, "ANSWER_SECONDS", 0.0),
        ):
            self.assertFalse(sitefilter._answers(10053))


class FilterTests(unittest.TestCase):
    """The rules themselves were tried on real iptables, nftables and dnsmasq; here, that they come and go."""

    def setUp(self) -> None:
        isolate_paths(self)
        self.answers = mock.Mock(return_value=True)
        start_patch(self, mock.patch.object(sitefilter, "_answers", self.answers))

    def test_what_works_is_left_alone(self) -> None:
        sh = FakeShell(["iptables", "dnsmasq"]).install(self)
        self.apply(sh)
        added = [call for call in sh.calls if "-I" in call]
        for table in ("nat", "filter"):  # what iptables-save makes of them
            rules = [f"-A {call[5]} {' '.join(call[7:])}" for call in added if call[3] == table]
            sh.on("iptables-save", "-t", table, stdout="\n".join(rules))
        with mock.patch.object(supervisor.PidfileSupervisor, "running", return_value=True):
            self.apply(sh)
            self.assertEqual([call for call in sh.calls if "-I" in call], added)
            self.assertTrue(sitefilter.stands("pidfile", None))
            self.assertFalse(sitefilter.stands("pidfile", {"port": 10153, "macs": None}))
            sh.on("iptables-save", "-t", "nat", stdout="")  # another program emptied the firewall
            self.assertFalse(sitefilter.stands("pidfile", None))
            self.apply(sh)
            self.assertEqual(sum("-I" in call for call in sh.calls), 2 * len(added))
            self.apply(sh, everyone=False)
        calls = len(sh.calls)
        self.apply(sh, everyone=False)  # a dnsmasq that died is started again
        self.assertGreater(len(sh.calls), calls)
        self.assertFalse(sitefilter.stands("pidfile", None))

    def test_a_failed_change_keeps_what_was_blocked(self) -> None:
        sh = FakeShell(["iptables", "dnsmasq"]).install(self)
        self.apply(sh)
        self.answers.side_effect = [False, True, True]
        with self.assertRaisesRegex(SetupError, "didn't start"):  # or its devices would have no DNS at all
            sitefilter.apply(AP, "10.0.0.1", True, {A: ["b.com"]}, False, "pidfile")
        record = sitefilter._remembered()
        self.assertEqual(record and [r["macs"] for r in record["resolvers"]], [[B], [C, A]])
        self.answers.side_effect = None
        self.answers.return_value = False
        with self.assertRaises(SetupError):
            sitefilter.apply(AP, "10.0.0.1", True, {A: ["b.com"]}, False, "pidfile")
        self.assertIsNone(sitefilter._remembered())

    def test_drops_outside_twinfis_rules(self) -> None:
        sh = FakeShell(["nft", "dnsmasq"]).install(self)
        ruleset = "table inet filter {\n chain input {\n type filter hook input priority 0; policy drop;\n"
        sh.on("nft", "list", "ruleset", stdout=ruleset)
        self.assertEqual(sitefilter.caveats(AP, False), [])
        self.apply(sh)
        self.assertIn(f"allow UDP/TCP 10053, 10054 on {AP}", sitefilter.caveats(AP, False)[0])

    def apply(self, sh: FakeShell, everyone: bool = True, ipv6: bool = False) -> None:
        devices = {A: ["tiktok"], B: ["a.com"], C: ["tiktok"]}
        sitefilter.apply(AP, "10.0.0.1", everyone, devices, ipv6, "pidfile")

    def test_lines(self) -> None:
        self.assertEqual(sitefilter.lines([]), [])
        found = sitefilter.lines(["a.com"])
        self.assertEqual(found[0], "local=/a.com/")
        self.assertIn("local=/use-application-dns.net/", found)  # Firefox then asks us, not a DNS server on the web

    def test_devices_with_the_same_list_share_a_resolver(self) -> None:
        sh = FakeShell(["iptables", "dnsmasq"]).install(self)
        paths.PROC_NET.mkdir()
        (paths.PROC_NET / "udp").write_text("head\n0: 00000000:2745 00000000:0000 07\n")  # 10053 is taken
        self.apply(sh)
        self.assertEqual(len(sh.matching("dnsmasq")), 2)
        conf = (paths.RUN_DIR / "dnsmasq-sites1.conf").read_text()  # A and C, after B
        self.assertIn("local=/tiktok.com/", conf + (paths.RUN_DIR / "dnsmasq-sites0.conf").read_text())
        self.assertIn("server=10.0.0.1\n", conf)
        self.assertIn("port=10055\n", conf)
        self.assertNotIn("dhcp-range", conf)

    def test_iptables_undoes_what_it_did(self) -> None:
        sh = FakeShell(["iptables", "ip6tables", "dnsmasq"]).install(self)
        self.apply(sh, ipv6=True)
        for tool in ("iptables", "ip6tables"):
            added = sh.matching(tool)
            # Each goes to the front: the devices' own rules have to come last, before everyone's.
            sent = [a[a.index("--to-ports") + 1] for a in added if "REDIRECT" in a]
            self.assertEqual(sent[:2], ["53", "53"])
            self.assertNotIn("53", sent[2:])
            self.assertEqual(sum("853" in a for a in added), 8)
        before = len(sh.calls)
        sitefilter.clean_up()
        removed = [a for a in sh.calls[before:] if a[0] == "iptables"]
        self.assertEqual([a[5:6] + a[7:] for a in sh.matching("iptables") if "-I" in a], [a[5:] for a in removed])
        self.assertEqual(sorted(paths.RUN_DIR.iterdir()), [])
        sitefilter.clean_up()  # nothing left to undo

    def test_nftables(self) -> None:
        sh = FakeShell(["nft", "dnsmasq"]).install(self)
        self.apply(sh, ipv6=True)
        loaded = sh.inputs[sh.calls.index(["nft", "-f", "-"])] or ""
        own = loaded.index(f'iifname "{AP}" ether saddr {A} udp dport 53 redirect to :')
        self.assertLess(own, loaded.index(f'iifname "{AP}" udp dport 53 redirect to :53'))
        self.assertIn(f"table ip6 {sitefilter.TABLE}", loaded)
        with mock.patch.object(supervisor.PidfileSupervisor, "running", return_value=True):
            for text, stands in ((loaded, True), (loaded.replace("redirect to", "accept"), False), ("", False)):
                sh.on("nft", "list", "table", stdout=text)
                self.assertEqual(sitefilter.stands("pidfile", None), stands)
        sitefilter.clean_up()
        for family in ("ip", "ip6"):
            self.assertTrue(sh.called("nft", "delete", "table", family, sitefilter.TABLE))

    def test_only_some_devices(self) -> None:
        sh = FakeShell(["iptables", "dnsmasq"]).install(self)
        self.apply(sh, everyone=False)
        self.assertTrue(all("--mac-source" in a for a in sh.matching("iptables") if "PREROUTING" in a))

    def test_nothing_to_block(self) -> None:
        sh = FakeShell(["iptables"]).install(self)
        sitefilter.apply(AP, "10.0.0.1", False, {}, False, "pidfile")
        self.assertEqual(sh.calls, [])

    def test_a_failure_leaves_nothing(self) -> None:
        sh = FakeShell(["iptables", "dnsmasq"]).install(self)
        sh.on("iptables", "-w", "-t", "filter", rc=1, stderr="No chain")
        with self.assertRaises(SetupError):
            self.apply(sh)
        self.assertEqual(sorted(paths.RUN_DIR.iterdir()), [])
        with (
            mock.patch("twinfi_cli.core.fsutil.atomic_write", side_effect=OSError("disk full")),
            self.assertRaisesRegex(SetupError, "disk full"),
        ):
            self.apply(sh)


if __name__ == "__main__":
    unittest.main()
