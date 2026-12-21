"""What each band can do, and which channel widths and Wi-Fi generations to try."""

import json
import unittest
import unittest.mock as mock
from typing import List, Optional, Sequence

from tests.support import fixture
from twinfi_cli.hw import bands, capability
from twinfi_cli.hw.bands import BandCapability
from twinfi_cli.net import radio
from twinfi_cli.net.channels import Channel

BLOCK_149 = [5745, 5765, 5785, 5805]
FULL = BandCapability(ht40=True, short_gi=(20, 40, 80), vht=True, he=True, he80=True)


class ParseBandsTests(unittest.TestCase):
    def test_intel_wifi6(self) -> None:
        found = bands.parse(fixture("iw/intel_alderlake.txt"))
        self.assertEqual(found["a"], FULL)
        self.assertEqual(found["bg"], BandCapability(ht40=True, short_gi=(20, 40), he=True))

    def test_wifi6_only_as_a_client_doesnt_count(self) -> None:
        text = "\tBand 2:\n\t\tHE Iftypes: managed, P2P-client\n\t\t\t\tHE40/HE80/5GHz\n"
        self.assertEqual(bands.parse(text)["a"], BandCapability())

    def test_he80_is_read_from_the_ap_section(self) -> None:
        text = (
            "\tBand 2:\n\t\tHE Iftypes: managed\n\t\t\t\tHE40/HE80/5GHz\n"
            "\t\tHE Iftypes: AP\n\t\t\tHE MAC Capabilities (0x0):\n"
        )
        self.assertEqual(bands.parse(text)["a"], BandCapability(he=True))

    def test_6ghz_band_is_left_out_and_lends_nothing_to_5ghz(self) -> None:
        text = (
            "\tBand 2:\n\t\tCapabilities: 0x1ff\n\t\t\tHT20/HT40\n"
            "\tBand 4:\n\t\tHE Iftypes: AP\n\t\t\t\tHE40/HE80/5GHz\n\t\tVHT Capabilities (0x0):\n"
        )
        # No AP mode on 6 GHz under Linux; its Wi-Fi 6 must not make 5 GHz look capable.
        self.assertEqual(bands.parse(text), {"a": BandCapability(ht40=True)})

    def test_no_bands(self) -> None:
        self.assertEqual(bands.parse(""), {})

    def test_detect_json_can_hold_them(self) -> None:
        cap = capability.from_iw_text("wlo1", "phy0", fixture("iw/intel_alderlake.txt"))
        self.assertTrue(json.loads(json.dumps(cap.to_dict()))["bands"]["a"]["he80"])


class ModesTests(unittest.TestCase):
    def modes(
        self, number: int, band: str = "a", cap: Optional[BandCapability] = FULL, allowed: Sequence[int] = BLOCK_149
    ) -> List[radio.RadioMode]:
        return radio.modes(Channel(number, band), cap, allowed)

    def test_best_first_and_plain_20mhz_last(self) -> None:
        modes = self.modes(149)
        self.assertEqual([(m.width, m.ax) for m in modes], [(80, True), (80, False), (20, False)])
        self.assertEqual(modes[-1], radio.BASIC)

    def test_secondary_channel_and_centre(self) -> None:
        for number, secondary in ((149, 1), (153, -1), (157, 1), (161, -1)):
            best = self.modes(number)[0]
            self.assertEqual((best.secondary, best.center), (secondary, 155), number)

    def test_40mhz_when_part_of_the_block_is_blocked(self) -> None:
        best = self.modes(149, allowed=[5745, 5765])[0]
        self.assertEqual((best.width, best.secondary, best.center), (40, 1, 0))

    def test_40mhz_without_wifi5(self) -> None:
        modes = self.modes(149, cap=BandCapability(ht40=True, short_gi=(20, 40)))
        self.assertEqual([(m.width, m.ax) for m in modes], [(40, False), (20, False)])

    def test_20mhz_when_the_neighbour_channel_is_blocked(self) -> None:
        self.assertEqual(self.modes(149, allowed=[5745])[0].width, 20)
        self.assertEqual(self.modes(165, allowed=[*BLOCK_149, 5825])[0].width, 20)  # no partner channel

    def test_24ghz_stays_20mhz(self) -> None:
        best = self.modes(6, "bg", allowed=[2412, 2437, 2462])[0]
        self.assertEqual((best.width, best.secondary, best.ax, best.short_gi), (20, 0, True, (20,)))

    def test_wifi6_without_80mhz_isnt_used_at_80mhz(self) -> None:
        cap = BandCapability(ht40=True, short_gi=(20,), vht=True, he=True)
        self.assertEqual([(m.width, m.ax) for m in self.modes(149, cap=cap)], [(80, False), (20, False)])

    def test_unknown_card_gets_only_the_plain_mode(self) -> None:
        self.assertEqual(self.modes(149, cap=None), [radio.BASIC])
        self.assertEqual(self.modes(149, cap=BandCapability()), [radio.BASIC])


class PolicyTests(unittest.TestCase):
    def test_auto_is_fast_only_where_it_is_proven(self) -> None:
        self.assertTrue(radio.go_fast("auto", "p2p", "iwlwifi"))
        for method, driver in (("hostapd", "iwlwifi"), ("nmcli", "iwlwifi"), ("p2p", "mt7921e"), ("p2p", "")):
            self.assertFalse(radio.go_fast("auto", method, driver), (method, driver))

    def test_the_setting_wins(self) -> None:
        self.assertTrue(radio.go_fast("wide", "hostapd", "rtw89"))
        self.assertFalse(radio.go_fast("20", "p2p", "iwlwifi"))


class FirstWorkingTests(unittest.TestCase):
    def test_no_fast_attempts_after_the_deadline(self) -> None:
        tried: List[radio.RadioMode] = []
        fast = radio.RadioMode(ax=True)
        with mock.patch("twinfi_cli.net.radio.time.monotonic", return_value=50):
            mode, _ = radio.first_working([fast, radio.BASIC], tried.append, deadline=50)
            self.assertEqual((mode, tried), (radio.BASIC, [radio.BASIC]))
            mode, _ = radio.first_working([fast, radio.BASIC], tried.append, deadline=51)
            self.assertEqual(mode, fast)


if __name__ == "__main__":
    unittest.main()
