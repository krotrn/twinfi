import unittest

from twinfi_cli.core.errors import HardwareError
from twinfi_cli.net import channels
from twinfi_cli.net.channels import Channel


class FrequencyTests(unittest.TestCase):
    def test_24ghz(self) -> None:
        self.assertEqual(channels.from_freq(2412), Channel(1, "bg"))
        self.assertEqual(channels.from_freq(2437), Channel(6, "bg"))
        self.assertEqual(channels.from_freq(2484), Channel(14, "bg"))

    def test_5ghz(self) -> None:
        self.assertEqual(channels.from_freq(5180), Channel(36, "a"))
        self.assertEqual(channels.from_freq(5825), Channel(165, "a"))
        self.assertEqual(channels.from_freq(5885), Channel(177, "a"))

    def test_freq_round_trips(self) -> None:
        for freq in (2412, 2437, 2484, 5180, 5640, 5825, 5955):
            channel = channels.from_freq(freq)
            self.assertEqual(channel.freq if channel else None, freq)

    def test_6ghz(self) -> None:
        self.assertEqual(channels.from_freq(5955), Channel(1, "6g"))
        self.assertEqual(channels.from_freq(6115), Channel(33, "6g"))

    def test_unknown(self) -> None:
        self.assertIsNone(channels.from_freq(7000 + 300))
        self.assertIsNone(channels.from_freq(2413))

    def test_the_ends_of_each_band(self) -> None:
        for first, last, band in ((1, 13, "bg"), (32, 177, "a"), (1, 233, "6g")):
            for number in (first, last):
                channel = Channel(number, band)
                self.assertEqual(channels.from_freq(channel.freq), channel)
        self.assertIsNone(channels.from_freq(Channel(31, "a").freq))
        for number in (0, 15):
            self.assertFalse(channels.valid_for_band(number, "bg"))
        self.assertTrue(channels.valid_for_band(1, "bg") and channels.valid_for_band(14, "bg"))

    def test_the_channels_a_free_choice_uses_exist_and_need_no_radar_detection(self) -> None:
        for number in channels.SAFE_5G:
            self.assertTrue(channels.valid_for_band(number, "a"), number)
            self.assertFalse(Channel(number, "a").is_dfs, number)
            self.assertEqual((number - (149 if number >= 149 else 36)) % 4, 0, number)  # 20 MHz apart

    def test_dfs(self) -> None:
        radar = [number for number in range(32, 178) if Channel(number, "a").is_dfs]
        self.assertEqual(radar, [52, 56, 60, 64, 100, 104, 108, 112, 116, 120, 124, 128, 132, 136, 140, 144])
        self.assertFalse(Channel(36, "a").is_dfs)
        self.assertFalse(Channel(149, "a").is_dfs)
        self.assertFalse(Channel(100, "6g").is_dfs)

    def test_labels(self) -> None:
        self.assertEqual(Channel(1, "bg").label, "2.4 GHz")
        self.assertEqual(Channel(36, "a").label, "5 GHz")
        self.assertEqual(Channel(5, "6g").label, "6 GHz")


class PlanTests(unittest.TestCase):
    def test_same_channel_follows_sta(self) -> None:
        plan = channels.plan(Channel(44, "a"), True, "bg", "6")
        self.assertEqual(plan.channel, Channel(44, "a"))

    def test_same_channel_rejects_dfs(self) -> None:
        with self.assertRaises(HardwareError) as ctx:
            channels.plan(Channel(100, "a"), True, "bg", "6")
        self.assertIn("DFS", ctx.exception.message)

    def test_same_channel_rejects_6ghz(self) -> None:
        with self.assertRaises(HardwareError):
            channels.plan(Channel(37, "6g"), True, "bg", "6")

    def test_multichannel_ignores_sta_and_picks_quiet_channel(self) -> None:
        plan = channels.plan(Channel(100, "a"), False, "bg", "auto", [(1, 90), (6, 80), (11, 10)])
        self.assertEqual(plan.channel, Channel(11, "bg"))
        self.assertEqual(plan.reason, "the least crowded nearby")

    def test_channel_setting_beats_the_scan(self) -> None:
        plan = channels.plan(None, False, "bg", "6", [(1, 10), (6, 90), (11, 90)])
        self.assertEqual((plan.channel, plan.reason, plan.notes), (Channel(6, "bg"), "your channel setting", ()))

    def test_channel_setting_that_cant_be_used_is_explained(self) -> None:
        wrong_band = channels.plan(None, False, "a", "11")
        self.assertEqual(wrong_band.channel, Channel(36, "a"))
        self.assertIn("isn't a 5 GHz channel", wrong_band.notes[0])
        allowed = channels.allowed_channels([2437, 5745, 5765])
        blocked = channels.plan(None, False, "a", "44", allowed=allowed)
        self.assertEqual(blocked.channel, Channel(149, "a"))
        self.assertIn("isn't allowed to start a network on channel 44", blocked.notes[0])

    def test_no_scan_uses_configured(self) -> None:
        self.assertEqual(channels.plan(None, True, "a", "40").channel, Channel(40, "a"))

    def test_bad_configured_channel_uses_default(self) -> None:
        self.assertEqual(channels.plan(None, True, "bg", "x").channel, Channel(6, "bg"))
        self.assertEqual(channels.plan(None, True, "a", None).channel, Channel(36, "a"))

    def test_least_congested_ties_pick_lowest(self) -> None:
        self.assertEqual(channels.least_congested("bg", [(1, 50), (6, 50), (11, 50)]), 1)
        self.assertIsNone(channels.least_congested("bg", []))

    def test_overlapping_24ghz_neighbours_count(self) -> None:
        # Channel 3 spills into 1 and 6, channel 9 into 6 and 11: only 1 or 11 are clear-ish,
        # and 6 (the old default for "nobody on 1/6/11") is the worst.
        self.assertEqual(channels.least_congested("bg", [(3, 50)]), 11)
        self.assertEqual(channels.least_congested("bg", [(3, 50), (9, 50)]), 1)
        self.assertNotEqual(channels.plan(None, False, "bg", "auto", [(4, 80), (8, 80)]).channel.number, 6)

    def test_5ghz_compares_both_groups_but_only_usable_channels(self) -> None:
        busy_low = [(36, 90), (40, 90), (44, 90), (48, 90), (149, 5)]
        self.assertEqual(channels.least_congested("a", busy_low), 153)  # 149 has a neighbour, 153 none
        self.assertEqual(channels.least_congested("a", busy_low, frozenset({149})), 149)
        self.assertIsNone(channels.least_congested("a", busy_low, frozenset({100})))

    def test_sta_on_no_ir_channel_is_refused_with_workaround(self) -> None:
        allowed = channels.allowed_channels([2437, 5745])
        with self.assertRaises(HardwareError) as ctx:
            channels.plan(Channel(44, "a"), True, "bg", "6", allowed=allowed)
        self.assertIn("5 GHz channel 44", ctx.exception.message)
        self.assertTrue(any("2.4 GHz" in hint for hint in ctx.exception.hints))
        self.assertTrue(any("--allow-disconnect" in hint for hint in ctx.exception.hints))

    def test_hosting_problem(self) -> None:
        allowed = channels.allowed_channels([2437, 5745])
        self.assertIsNone(channels.hosting_problem(None, allowed))  # no WiFi connection to share with
        self.assertIsNone(channels.hosting_problem(Channel(6, "bg"), allowed))
        problem = channels.hosting_problem(Channel(44, "a"), allowed)
        self.assertIn("5 GHz channel 44", problem.message if problem else "")

    def test_a_stronger_neighbour_weighs_more(self) -> None:
        self.assertEqual(channels.least_congested("bg", [(1, 90), (6, 80), (11, 60)]), 11)
        self.assertEqual(channels.least_congested("bg", [(1, 90), (6, 80), (11, 60), (11, 60)]), 6)  # two add up

    def test_a_card_with_none_of_the_usual_channels_uses_one_it_has(self) -> None:
        allowed = channels.allowed_channels([2422, 2452])
        self.assertEqual(channels.plan(None, True, "bg", "auto", allowed=allowed).channel, Channel(3, "bg"))

    def test_free_choice_uses_only_allowed_channels(self) -> None:
        allowed = channels.allowed_channels([2412, 2437, 2462, 5745, 5765])
        self.assertEqual(channels.plan(None, True, "a", "36", allowed=allowed).channel, Channel(149, "a"))
        scan = [(1, 10), (6, 90), (11, 90), (36, 1)]
        self.assertEqual(channels.plan(None, True, "bg", "auto", scan, allowed).channel, Channel(1, "bg"))
        # 36 is blocked on this card: the empty-looking 36 must not win over 149.
        self.assertEqual(channels.plan(None, True, "a", "auto", [(149, 20)], allowed).channel, Channel(153, "a"))

    def test_band_without_allowed_channels_falls_back_to_24ghz(self) -> None:
        allowed = channels.allowed_channels([2412, 2437, 2462])
        self.assertEqual(channels.plan(None, False, "a", "36", allowed=allowed).channel.band, "bg")
        self.assertIsNone(channels.allowed_channels([]))

    def test_empty_band_is_not_called_a_missing_scan(self) -> None:
        plan = channels.plan(None, False, "a", "auto", [(1, 80), (6, 30)])
        self.assertEqual((plan.channel, plan.reason), (Channel(36, "a"), "no network nearby uses it"))
        self.assertIn("no scan", channels.plan(None, False, "a", "auto").reason)

    def test_auto_band_prefers_5ghz_where_the_card_may_host(self) -> None:
        allowed = channels.allowed_channels([2412, 2437, 2462, 5745, 5765])
        plan = channels.plan(None, True, "auto", "auto", [(1, 10), (149, 60)], allowed)
        self.assertEqual(plan.channel, Channel(153, "a"))
        self.assertIn("Devices without 5 GHz can't see it", plan.notes[0])
        self.assertIn("set band to bg", plan.notes[0])

    def test_auto_band_uses_24ghz_quietly_otherwise(self) -> None:
        only_24 = channels.allowed_channels([2412, 2437, 2462])
        radar_only = channels.allowed_channels([2412, 2437, 2462, 5500])
        for allowed in (only_24, radar_only, None):  # None: the card's channels are unknown
            plan = channels.plan(None, True, "auto", "auto", (), allowed)
            self.assertEqual((plan.channel, plan.notes), (Channel(6, "bg"), ()))

    def test_auto_band_follows_a_fixed_channel(self) -> None:
        allowed = channels.allowed_channels([2412, 2437, 2462, 5745, 5765])
        for number, band in (("11", "bg"), ("149", "a")):
            plan = channels.plan(None, True, "auto", number, (), allowed)
            self.assertEqual((plan.channel, plan.notes), (Channel(int(number), band), ()))

    def test_parse_nmcli_scan(self) -> None:
        text = "2412 MHz:80\n2437 MHz:\nfoo:1\n2462 MHz:30\n5745 MHz:55\n"
        self.assertEqual(list(channels.parse_nmcli_scan(text)), [(1, 80), (6, 40), (11, 30), (149, 55)])

    def test_hosts_on(self) -> None:
        self.assertTrue(channels.hosts_on([2437, 5745], "a"))
        self.assertFalse(channels.hosts_on([2437, 5955, 6115], "a"))  # 6 GHz only
        self.assertTrue(channels.hosts_on([2437], "bg"))

    def test_scan_ignores_6ghz_networks(self) -> None:
        # 6 GHz channels 1 and 149 share numbers with 2.4 and 5 GHz ones.
        self.assertEqual(list(channels.parse_nmcli_scan("5955 MHz:90\n6695 MHz:90\n")), [])


if __name__ == "__main__":
    unittest.main()
