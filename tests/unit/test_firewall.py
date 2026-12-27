import json
import unittest
import unittest.mock as mock
from pathlib import Path
from typing import List

from tests.support import FakeShell, isolate_paths
from twinfi_cli.core import fsutil, paths, shell
from twinfi_cli.core.errors import SetupError
from twinfi_cli.net import firewall
from twinfi_cli.schema import FirewallRecord
from twinfi_cli.services import lifecycle

AP, NET = "wlo1_ap", "192.168.42.0/24"


class ForwardingTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)

    def test_enable_and_restore(self) -> None:
        self.assertEqual(firewall.enable_forwarding(), "0")
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "1")
        firewall.restore_forwarding("0")
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "0")

    def test_restore_noop_when_previously_on(self) -> None:
        paths.IP_FORWARD.write_text("1\n")
        firewall.enable_forwarding()
        firewall.restore_forwarding("1")
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "1")

    def test_enable_failure(self) -> None:
        paths.IP_FORWARD.unlink()
        paths.IP_FORWARD.mkdir()
        with self.assertRaises(SetupError):
            firewall.enable_forwarding()


class IptablesTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)

    def test_rules_masquerade_any_uplink(self) -> None:
        nat = firewall.IptablesBackend.rules(AP, NET)[0]
        self.assertEqual(nat[:2], ("nat", "POSTROUTING"))
        self.assertNotIn("-o", nat[2])
        self.assertIn("twinfi", nat[2])

    def test_apply_inserts_at_top_and_revert_deletes(self) -> None:
        sh = FakeShell(["iptables"]).install(self)
        record = firewall.apply(AP, NET)
        self.assertEqual(record["backend"], "iptables")
        self.assertEqual(firewall.caveats(AP, record), [])
        inserts = sh.matching("iptables", "-w", "-t")
        self.assertTrue(all(c[4] == "-I" and c[6] == "1" for c in inserts))
        firewall.revert(AP, NET, record)
        self.assertEqual(len(sh.matching("iptables")), 2 * len(firewall.IptablesBackend.rules(AP, NET, fenced=True)))
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "0")

    def test_isolate_drops_routing_between_devices_first(self) -> None:
        sh = FakeShell(["iptables"]).install(self)
        record = firewall.apply(AP, NET, isolate=True)
        forward = [c[c.index("FORWARD") + 2 :] for c in sh.matching("iptables", "-w", "-t", "filter", "-I", "FORWARD")]
        # Each rule goes in first, so the one inserted last is checked first.
        self.assertEqual(forward[-1][:4], ["-i", AP, "-o", AP])
        self.assertEqual(forward[-1][-2:], ["-j", "DROP"])
        firewall.revert(AP, NET, record)
        deleted = sh.matching("iptables", "-w", "-t", "filter", "-D", "FORWARD")
        self.assertIn(["-i", AP, "-o", AP], [c[6:10] for c in deleted])

    def test_notes_a_native_nftables_drop_policy(self) -> None:
        # Arch with nftables.service: iptables-nft is "iptables", and /etc/nftables.conf drops.
        sh = FakeShell(["iptables", "nft"]).install(self)
        sh.on(
            "nft",
            "list",
            "ruleset",
            stdout=(
                "table ip filter {\n\tchain FORWARD {\n\t\ttype filter hook forward priority filter; policy drop;\n"
                "\t}\n}\n"
                "table inet filter {\n\tchain input {\n\t\ttype filter hook input priority filter; policy drop;\n"
                "\t}\n\tchain forward {\n\t\ttype filter hook forward priority filter; policy drop;\n\t}\n}\n"
            ),
        )
        record = firewall.apply(AP, NET)
        self.assertEqual(record["backend"], "iptables")
        notes = firewall.caveats(AP, record)
        self.assertEqual(len(notes), 2)
        self.assertIn(f"allow forwarding from {AP}", notes[0])

    def test_no_note_for_iptables_own_drop_policy(self) -> None:
        # Docker and ufw set iptables' FORWARD policy to DROP; twinfi's rules come first there.
        sh = FakeShell(["iptables", "nft"]).install(self)
        sh.on(
            "nft",
            "list",
            "ruleset",
            stdout="table ip filter {\n\tchain FORWARD {\n\t\ttype filter hook forward priority filter; policy drop;\n\t}\n}\n",
        )
        self.assertEqual(firewall.caveats(AP, firewall.apply(AP, NET)), [])

    def test_partial_failure_rolls_back_rules_and_forwarding(self) -> None:
        sh = FakeShell(["iptables"]).install(self)
        sh.on("iptables", "-w", "-t", "filter", "-I", "INPUT", rc=1, stderr="no xt_comment")
        with self.assertRaises(SetupError):
            firewall.apply(AP, NET)
        self.assertEqual(len(sh.matching("iptables", "-w", "-t", "nat", "-D")), 1)
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "0")

    def test_revert_empty_record(self) -> None:
        firewall.revert(AP, NET, {})

    def test_revert_a_damaged_record_still_restores_forwarding(self) -> None:
        """A state file that names no known backend must not stop `twinfi stop` from finishing."""
        sh = FakeShell(["iptables", "nft"]).install(self)
        records: List[FirewallRecord] = [{"ip_forward_prev": "0"}, {"backend": "ufw", "ip_forward_prev": "0"}]
        for record in records:
            paths.IP_FORWARD.write_text("1\n")
            with self.subTest(record), self.assertLogs("twinfi_cli.net.firewall", "WARNING"):
                firewall.revert(AP, NET, record)
            self.assertEqual(paths.IP_FORWARD.read_text().strip(), "0")
            self.assertEqual(firewall.caveats(AP, record), [])
        self.assertEqual(sh.calls, [])


class KilledStartTests(unittest.TestCase):
    """What apply changed is known in /run until it's undone, so a killed start's rules can be removed."""

    def setUp(self) -> None:
        isolate_paths(self)
        self.sh = FakeShell(["iptables"]).install(self)

    def test_apply_writes_down_what_it_changes_and_revert_forgets_it(self) -> None:
        record = firewall.apply(AP, NET, isolate=True)
        self.assertEqual(paths.FIREWALL_SHARED.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(paths.FIREWALL_SHARED.read_text()), {"ap": AP, "subnet": NET, "record": record})
        firewall.revert(AP, NET, record)
        self.assertFalse(paths.FIREWALL_SHARED.exists())

    def test_clean_up_removes_the_rules_of_a_start_that_never_saved_its_state(self) -> None:
        firewall.apply(AP, NET, isolate=True)  # then the process was killed
        firewall.clean_up()
        deleted = self.sh.matching("iptables", "-w", "-t")[len(firewall.IptablesBackend.rules(AP, NET, True, True)) :]
        self.assertEqual(len(deleted), len(firewall.IptablesBackend.rules(AP, NET, True, True)))
        self.assertTrue(all(call[4] == "-D" for call in deleted))
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "0")
        self.assertFalse(paths.FIREWALL_SHARED.exists())
        calls = len(self.sh.calls)
        firewall.clean_up()  # nothing left: does nothing
        self.assertEqual(len(self.sh.calls), calls)

    def test_the_next_apply_removes_them_first_and_keeps_the_forwarding_from_before(self) -> None:
        firewall.apply(AP, NET)  # killed
        record = firewall.apply(AP, NET)
        self.assertEqual(record["ip_forward_prev"], "0")
        nat = [call[4] for call in self.sh.matching("iptables", "-w", "-t", "nat")]
        self.assertEqual(nat, ["-I", "-D", "-I"])

    def test_a_record_that_cant_be_written_before_the_change_changes_nothing(self) -> None:
        with mock.patch.object(fsutil, "atomic_write", side_effect=OSError(28, "No space left on device")):
            with self.assertRaisesRegex(SetupError, "No space left"):
                firewall.apply(AP, NET)
        self.assertFalse(self.sh.matching("iptables", "-w", "-t"))
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "0")

    def test_a_record_that_cant_be_written_after_the_change_undoes_it(self) -> None:
        real = fsutil.atomic_write
        writes: List[int] = []

        def write(path: Path, text: str, mode: int = 0o644) -> None:
            writes.append(1)
            if len(writes) == 2:  # the one with all the backend's undo data
                raise OSError(28, "No space left on device")
            real(path, text, mode)

        with mock.patch.object(fsutil, "atomic_write", side_effect=write), self.assertRaises(SetupError):
            firewall.apply(AP, NET)
        ops = [call[4] for call in self.sh.matching("iptables", "-w", "-t")]
        self.assertEqual(ops.count("-D"), ops.count("-I"))
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "0")
        self.assertFalse(paths.FIREWALL_SHARED.exists())

    def test_a_rule_command_that_raises_partway_takes_back_the_rules_added(self) -> None:
        added: List[int] = []

        def insert(argv: List[str]) -> shell.Result:
            added.append(1)
            if len(added) == 4:
                raise PermissionError("cannot run iptables")
            return shell.Result(argv, 0, "", "")

        self.sh.on("iptables", "-w", "-t", "nat", "-I", fn=insert)
        self.sh.on("iptables", "-w", "-t", "filter", "-I", fn=insert)
        with self.assertRaises(SetupError):
            firewall.apply(AP, NET)
        calls = self.sh.matching("iptables", "-w", "-t")
        inserted = [[c[5], *c[7:]] for c in calls if c[4] == "-I"][:3]  # chain and rule, past "-I CHAIN 1"
        deleted = [c[5:] for c in calls if c[4] == "-D"]
        self.assertEqual(len(inserted), 3)
        self.assertTrue(all(spec in deleted for spec in inserted))
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "0")

    def test_a_running_hotspot_with_a_damaged_state_keeps_its_rules(self) -> None:
        # The damaged state may be a hotspot that still runs: as reap_stale, don't touch it.
        firewall.apply(AP, NET)
        paths.STATE_PATH.write_text("{not json")
        firewall.clean_up()
        self.assertFalse([c for c in self.sh.matching("iptables", "-w", "-t") if c[4] == "-D"])
        self.assertTrue(paths.FIREWALL_SHARED.exists())

    def test_stop_finishes_when_the_record_cant_be_removed(self) -> None:
        record = firewall.apply(AP, NET)
        with mock.patch.object(fsutil, "remove", side_effect=PermissionError("read-only file system")):
            firewall.revert(AP, NET, record)  # no exception: stop must always finish
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "0")

    def test_firewalld_zones_are_written_down_before_masquerade_is_added(self) -> None:
        sh = FakeShell(["firewall-cmd"]).install(self)
        sh.on("ip", "-4", "route", "show", "default", stdout="default via 1.1.1.1 dev wlo1")
        sh.on("firewall-cmd", "--get-zone-of-interface=wlo1", stdout="public")
        sh.on("firewall-cmd", "--zone=public", "--query-masquerade", rc=1)

        def killed(argv: List[str]) -> shell.Result:
            raise SystemExit(-9)  # the process dies right here

        sh.on("firewall-cmd", "--zone=public", "--add-masquerade", fn=killed)
        with self.assertRaises(SystemExit):
            firewall.apply(AP, NET)
        sh.on("firewall-cmd", "--zone=public", "--add-masquerade")
        firewall.clean_up()
        self.assertTrue(sh.called("firewall-cmd", "--zone=public", "--remove-masquerade"))

    def test_firewalld_changes_the_zones_it_wrote_down(self) -> None:
        # Asked once: what is written down and what is changed can't differ.
        sh = FakeShell(["firewall-cmd"]).install(self)
        sh.on("ip", "-4", "route", "show", "default", stdout="default via 1.1.1.1 dev wlo1")
        sh.on("firewall-cmd", "--get-zone-of-interface=wlo1", stdout="public")
        sh.on("firewall-cmd", "--zone=public", "--query-masquerade", rc=1)
        record = firewall.apply(AP, NET)
        self.assertEqual(len(sh.matching("firewall-cmd", "--zone=public", "--query-masquerade")), 1)
        zones = {"masquerade_zones": ["public"]}
        self.assertEqual(record["data"], {**zones, firewall.PASSES: [AP], firewall.FENCED: [AP]})

    def test_revert_also_removes_rules_it_finds_written_down_for_another_hotspot(self) -> None:
        saved = firewall.apply(AP, NET)
        other: FirewallRecord = {"backend": "iptables", "ip_forward_prev": "0", "data": {}}
        paths.FIREWALL_SHARED.write_text(json.dumps({"ap": "wlan0_ap", "subnet": "192.168.43.0/24", "record": other}))
        firewall.revert(AP, NET, saved)
        deleted = [call[6:] for call in self.sh.matching("iptables", "-w", "-t", "nat", "-D")]
        self.assertEqual([call[1] for call in deleted], [NET, "192.168.43.0/24"])
        self.assertFalse(paths.FIREWALL_SHARED.exists())

    def test_a_failed_apply_leaves_nothing_to_clean_up(self) -> None:
        self.sh.on("iptables", "-w", "-t", "filter", "-I", "INPUT", rc=1, stderr="no xt_comment")
        with self.assertRaises(SetupError):
            firewall.apply(AP, NET)
        self.assertFalse(paths.FIREWALL_SHARED.exists())

    def test_a_damaged_record_is_ignored(self) -> None:
        for text in ("{not json", "[]", json.dumps({"ap": AP, "subnet": NET, "record": {"backend": 1}})):
            paths.FIREWALL_SHARED.parent.mkdir(parents=True, exist_ok=True)
            paths.FIREWALL_SHARED.write_text(text)
            with self.subTest(text):
                firewall.clean_up()
        self.assertEqual(self.sh.calls, [])


class FenceTests(unittest.TestCase):
    """Turning forwarding on for the hotspot doesn't make this computer route its other networks."""

    IPTABLES = ["!", "-i", AP, "!", "-o", AP, "-m", "comment", "--comment", firewall.COMMENT, "-j", "DROP"]
    FIREWALLD = ["ipv4", "filter", "FORWARD", "2", "!", "-i", AP, "!", "-o", AP, "-j", "DROP"]
    NFT = f'iifname != {{ "{AP}", "wlo1_gu" }} oifname != {{ "{AP}", "wlo1_gu" }} drop'

    def setUp(self) -> None:
        isolate_paths(self)

    def fences(self, sh: FakeShell) -> List[str]:
        """What was done with the iptables fence, in order: "-I" or "-D"."""
        return [
            c[4] for c in sh.matching("iptables", "-w", "-t", "filter") if c[-len(self.IPTABLES) :] == self.IPTABLES
        ]

    def test_iptables(self) -> None:
        sh = FakeShell(["iptables"]).install(self)
        record = firewall.apply(AP, NET)
        self.assertEqual(record.get("data"), {firewall.FENCED: [AP]})
        self.assertIn(["iptables", "-w", "-t", "filter", "-I", "FORWARD", "1", *self.IPTABLES], sh.calls)
        firewall.revert(AP, NET, record)
        self.assertIn(["iptables", "-w", "-t", "filter", "-D", "FORWARD", *self.IPTABLES], sh.calls)
        self.assertEqual(self.fences(sh), ["-I", "-D"])

    def test_nftables(self) -> None:
        sh = FakeShell(["nft"]).install(self)
        record = firewall.apply(AP, NET)
        self.assertIn(self.NFT, sh.inputs[sh.calls.index(["nft", "-f", "-"])] or "")
        self.assertEqual(firewall.caveats(AP, record), [])
        firewall.revert(AP, NET, record)
        self.assertTrue(sh.called("nft", "delete", "table", "ip", "twinfi"))

    def test_firewalld(self) -> None:
        sh = FakeShell(["firewall-cmd"]).install(self)
        record = firewall.apply(AP, NET)
        self.assertIn(["firewall-cmd", "--direct", "--add-rule", *self.FIREWALLD], sh.calls)
        self.assertEqual(firewall.caveats(AP, record), [])
        firewall.revert(AP, NET, record)
        self.assertIn(["firewall-cmd", "--direct", "--remove-rule", *self.FIREWALLD], sh.calls)

    def test_nothing_fenced_when_it_routed_already(self) -> None:
        for tool in ("iptables", "nft", "firewall-cmd"):
            for before in ("1", "2"):  # any value but 0 is on
                with self.subTest(tool=tool, before=before):
                    paths.IP_FORWARD.write_text(before + "\n")
                    sh = FakeShell([tool]).install(self)
                    record = firewall.apply(AP, NET)
                    self.assertNotIn(firewall.FENCED, record.get("data", {}))
                    self.assertEqual(firewall.caveats(AP, record), [])
                    firewall.revert(AP, NET, record)
                    self.assertFalse([c for c in sh.calls if c[-2:] == ["-j", "DROP"]])
                    self.assertFalse([text for text in sh.inputs if text and "drop" in text])
                    self.assertEqual(paths.IP_FORWARD.read_text().strip(), before)

    def test_a_failed_start_takes_it_back(self) -> None:
        sh = FakeShell(["iptables"]).install(self)
        sh.on("iptables", "-w", "-t", "filter", "-I", "INPUT", rc=1, stderr="no xt_comment")
        with self.assertRaises(SetupError):
            firewall.apply(AP, NET)
        self.assertEqual(self.fences(sh), ["-I", "-D"])

    def test_a_failed_start_takes_it_back_with_firewalld(self) -> None:
        sh = FakeShell(["firewall-cmd"]).install(self)
        sh.on("firewall-cmd", "--get-default-zone", stdout="public")
        sh.on("ip", "-4", "route", "show", "default", stdout="default via 1.1.1.1 dev wlo1")
        sh.on("firewall-cmd", "--zone=public", "--query-masquerade", rc=1)
        sh.on("firewall-cmd", "--zone=public", "--add-masquerade", rc=1, stderr="denied")
        with self.assertRaises(SetupError):
            firewall.apply(AP, NET)
        self.assertIn(["firewall-cmd", "--direct", "--remove-rule", *self.FIREWALLD], sh.calls)

    def test_firewalld_without_direct_rules_starts_and_says_so(self) -> None:
        # firewalld runs direct rules through iptables, which may not be installed.
        sh = FakeShell(["firewall-cmd"]).install(self)
        sh.on("firewall-cmd", "--direct", "--add-rule", rc=1, stderr="COMMAND_FAILED")
        with self.assertLogs("twinfi_cli.net.firewall", "WARNING"):
            record = firewall.apply(AP, NET)
        self.assertNotIn(firewall.FENCED, record.get("data", {}))
        [note] = firewall.caveats(AP, record)
        self.assertIn("other networks", note)

    def test_isolate_still_fails_without_direct_rules(self) -> None:
        sh = FakeShell(["firewall-cmd"]).install(self)
        sh.on("firewall-cmd", "--direct", "--add-rule", rc=1, stderr="COMMAND_FAILED")
        with self.assertRaises(SetupError):
            firewall.apply(AP, NET, isolate=True)
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "0")

    def test_the_start_after_a_killed_one_fences_again(self) -> None:
        # Forwarding is on when it starts, but only because of the killed start.
        sh = FakeShell(["iptables"]).install(self)
        firewall.apply(AP, NET)  # killed
        record = firewall.apply(AP, NET)
        self.assertEqual(self.fences(sh), ["-I", "-D", "-I"])
        firewall.revert(AP, NET, record)
        self.assertEqual(self.fences(sh), ["-I", "-D", "-I", "-D"])
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "0")

    def test_a_start_over_a_damaged_state_replaces_it(self) -> None:
        # The start takes the damaged hotspot's place, so its record is the only one left to undo.
        sh = FakeShell(["iptables"]).install(self)
        firewall.apply(AP, NET)
        paths.STATE_PATH.write_text("{not json")
        record = firewall.apply(AP, "10.42.42.0/24")
        self.assertEqual(record.get("ip_forward_prev"), "0")
        self.assertEqual(self.fences(sh), ["-I", "-D", "-I"])
        self.assertEqual([c[4] for c in sh.matching("iptables", "-w", "-t", "nat")], ["-I", "-D", "-I"])

    def test_a_state_from_an_older_version_stops_cleanly(self) -> None:
        paths.IP_FORWARD.write_text("1\n")
        sh = FakeShell(["iptables"]).install(self)
        firewall.revert(AP, NET, {"backend": "iptables", "ip_forward_prev": "0", "data": {}})
        self.assertEqual(self.fences(sh), [])  # it added none
        self.assertEqual(len(sh.matching("iptables")), len(firewall.IptablesBackend.rules(AP, NET)))
        self.assertEqual(paths.IP_FORWARD.read_text().strip(), "0")


class OneLookTests(unittest.TestCase):
    """`firewall-cmd --state` takes a third of a second: a change asks once, whatever it does to the firewall."""

    def setUp(self) -> None:
        isolate_paths(self)
        self.sh = FakeShell(["firewall-cmd", "iptables"]).install(self)

    def asked(self) -> int:
        return len(self.sh.matching("firewall-cmd", "--state"))

    def test_a_change_asks_once(self) -> None:
        with firewall.one_look(), firewall.one_look():
            for _ in range(3):
                self.assertEqual(firewall.detect().name, "firewalld")
        self.assertEqual(self.asked(), 1)

    def test_the_answer_isnt_kept_for_the_next_change(self) -> None:
        with firewall.one_look():
            firewall.detect()
        self.sh.on("firewall-cmd", "--state", rc=252)
        with firewall.one_look():
            self.assertEqual(firewall.detect().name, "iptables")
        self.assertEqual(firewall.detect().name, "iptables")
        self.assertEqual(self.asked(), 3)

    def test_changing_the_hotspot_looks_once(self) -> None:
        with mock.patch.object(lifecycle, "require_settings"), lifecycle.changing("vpn"):
            firewall.detect()
            firewall.detect()
        self.assertEqual(self.asked(), 1)


class FirewalldTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)

    def test_selected_when_running_and_only_adds_missing_masquerade(self) -> None:
        paths.IP_FORWARD.write_text("1\n")  # it routed already: no fence
        sh = FakeShell(["firewall-cmd", "iptables"]).install(self)
        sh.on(
            "ip", "-4", "route", "show", "default", stdout="default via 1.1.1.1 dev wlo1\ndefault via 2.2.2.2 dev tun0"
        )
        sh.on("firewall-cmd", "--get-zone-of-interface=wlo1", stdout="public")
        sh.on("firewall-cmd", "--get-zone-of-interface=tun0", rc=2)
        sh.on("firewall-cmd", "--get-default-zone", stdout="home")
        sh.on("firewall-cmd", "--zone=home", "--query-masquerade", rc=0)
        sh.on("firewall-cmd", "--zone=public", "--query-masquerade", rc=1)
        record = firewall.apply(AP, NET)
        self.assertEqual(record["backend"], "firewalld")
        self.assertEqual(record["data"], {"masquerade_zones": ["public"], firewall.PASSES: [AP]})
        firewall.revert(AP, NET, record)
        self.assertTrue(sh.called("firewall-cmd", "--zone=public", "--remove-masquerade"))
        self.assertFalse(sh.called("firewall-cmd", "--zone=home", "--remove-masquerade"))
        self.assertTrue(sh.called("firewall-cmd", "--zone=trusted", f"--remove-interface={AP}"))

    def test_devices_get_past_what_docker_drops(self) -> None:
        """Docker sets iptables' FORWARD policy to DROP, which firewalld's own rules can't override."""
        sh = FakeShell(["firewall-cmd"]).install(self)
        record = firewall.apply(AP, NET, isolate=True)
        rules = [
            ["0", "-i", AP, "-o", AP, "-j", "DROP"],  # by priority: before the accepts
            ["1", "-i", AP, "-j", "ACCEPT"],
            ["1", "-o", AP, "-m", "conntrack", "--ctstate", "RELATED,ESTABLISHED,DNAT", "-j", "ACCEPT"],
            ["2", "!", "-i", AP, "!", "-o", AP, "-j", "DROP"],
        ]
        firewall.revert(AP, NET, record)
        for action in ("add", "remove"):
            told = [call[6:] for call in sh.matching("firewall-cmd", "--direct", f"--{action}-rule", "ipv4")]
            self.assertEqual(sorted(told), sorted(rules))

    def test_without_iptables_nothing_is_dropped_there(self) -> None:
        paths.IP_FORWARD.write_text("1\n")
        sh = FakeShell(["firewall-cmd"]).install(self)
        sh.on("firewall-cmd", "--direct", "--add-rule", rc=1, stderr="COMMAND_FAILED")
        record = firewall.apply(AP, NET)
        self.assertEqual(firewall.caveats(AP, record), [])
        firewall.revert(AP, NET, record)  # one of the two may have been added
        self.assertEqual(len(sh.matching("firewall-cmd", "--direct", "--remove-rule")), 2)

    def test_failure_reverts(self) -> None:
        sh = FakeShell(["firewall-cmd"]).install(self)
        sh.on("ip", "-4", "route", "show", "default", stdout="default via 1.1.1.1 dev wlo1")
        sh.on("firewall-cmd", "--get-zone-of-interface=wlo1", stdout="public")
        sh.on("firewall-cmd", "--zone=public", "--query-masquerade", rc=1)
        sh.on("firewall-cmd", "--zone=public", "--add-masquerade", rc=1, stderr="denied")
        with self.assertRaises(SetupError):
            firewall.apply(AP, NET)
        self.assertTrue(sh.called("firewall-cmd", "--zone=trusted", f"--remove-interface={AP}"))

    def test_isolate(self) -> None:
        sh = FakeShell(["firewall-cmd"]).install(self)
        record = firewall.apply(AP, NET, isolate=True)
        rule = ["ipv4", "filter", "FORWARD", "0", "-i", AP, "-o", AP, "-j", "DROP"]
        self.assertTrue(sh.called("firewall-cmd", "--direct", "--add-rule", *rule))
        firewall.revert(AP, NET, record)
        self.assertTrue(sh.called("firewall-cmd", "--direct", "--remove-rule", *rule))


class NftablesTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_paths(self)

    def test_used_without_iptables_and_notes_drop_policy(self) -> None:
        paths.IP_FORWARD.write_text("1\n")  # it routed already: no fence
        sh = FakeShell(["nft"]).install(self)
        sh.on(
            "nft",
            "list",
            "ruleset",
            stdout="table inet filter {\n chain forward {\n  type filter hook forward priority 0; policy drop;\n }\n}",
        )
        record = firewall.apply(AP, NET)
        self.assertEqual(record["backend"], "nftables")
        [caveat] = firewall.caveats(AP, record)
        self.assertIn(f"allow forwarding from {AP}", caveat)
        loaded = sh.inputs[sh.calls.index(["nft", "-f", "-"])]
        assert loaded is not None
        self.assertIn(f"ip saddr {NET}", loaded)
        # A table left by a crash is replaced, not added to.
        self.assertLess(loaded.index("delete table ip twinfi"), loaded.index("chain postrouting"))
        self.assertNotIn(" drop", loaded)
        isolated = firewall.NftablesBackend.ruleset(AP, NET, isolate=True)
        hairpin = f'iifname "{AP}" oifname "{AP}" drop'
        self.assertLess(isolated.index(hairpin), isolated.index(f'iifname "{AP}" accept'))
        firewall.revert(AP, NET, record)
        self.assertTrue(sh.called("nft", "delete", "table", "ip", "twinfi"))

    def test_notes_input_drop_policy(self) -> None:
        sh = FakeShell(["nft"]).install(self)
        sh.on(
            "nft",
            "list",
            "ruleset",
            stdout="table inet filter {\n chain input {\n  type filter hook input priority 0; policy drop;\n }\n}",
        )
        [caveat] = firewall.caveats(AP, firewall.apply(AP, NET))
        self.assertIn(f"UDP 67 and UDP/TCP 53 on {AP}", caveat)

    def test_ipv6_tables_only_matter_with_ipv6(self) -> None:
        sh = FakeShell(["nft"]).install(self)
        ruleset = "table ip6 filter {\n chain input {\n  type filter hook input priority 0; policy drop;\n }\n}"
        sh.on("nft", "list", "ruleset", stdout=ruleset)
        record = firewall.apply(AP, NET)
        self.assertEqual(firewall.caveats(AP, record), [])
        [caveat] = firewall.caveats(AP, record, ipv6=True)
        self.assertIn(f"UDP 67 and UDP/TCP 53, ICMPv6 and UDP 547 on {AP}", caveat)

    def test_no_note_when_forwarding_is_allowed(self) -> None:
        FakeShell(["nft"]).install(self).on("nft", "list", "ruleset", stdout="table ip twinfi {\n}")
        self.assertEqual(firewall.caveats(AP, firewall.apply(AP, NET)), [])

    def test_no_backend(self) -> None:
        FakeShell([]).install(self)
        with self.assertRaises(SetupError):
            firewall.detect()

    def test_whether_other_rules_drop_what_is_sent_here(self) -> None:
        def dropped(rules: str, *ports: int) -> bool:
            sh = FakeShell(["nft"]).install(self)
            head = "type filter hook input priority filter; policy drop;"
            sh.on("nft", "list", "ruleset", stdout=f"table inet own {{\n\tchain in {{\n\t\t{head}\n{rules}\t}}\n}}\n")
            return firewall.input_dropped(AP, ports)

        self.assertTrue(dropped("", 10153))
        for let_in in (
            "udp dport 10153 accept",
            f'iifname "{AP}" udp dport 10153 counter packets 3 bytes 180 accept',
            "udp dport { 53, 10053-10200 } accept",
            "meta l4proto { tcp, udp } th dport { 10053, 10153 } accept",
        ):
            with self.subTest(let_in):
                self.assertFalse(dropped(f"\t\t{let_in}\n", 10153))
                self.assertTrue(dropped(f"\t\t{let_in}\n", 10153, 20000))
        for other in ("udp dport 53 accept", 'iifname "eth0" udp dport 10153 accept', "udp dport 10153 drop"):
            with self.subTest(other):
                self.assertTrue(dropped(f"\t\t{other}\n", 10153))


if __name__ == "__main__":
    unittest.main()
