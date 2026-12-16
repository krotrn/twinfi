"""twinfi_cli.schema stays in step with the code that builds the documents."""

from __future__ import annotations

import dataclasses
import json
import typing
import unittest

from tests import documents
from tests.support import isolate_paths, schema_errors
from twinfi_cli import schema
from twinfi_cli import state as state_store
from twinfi_cli.config import model
from twinfi_cli.hw.bands import BandCapability
from twinfi_cli.hw.capability import HardwareCapability
from twinfi_cli.net.clients import Client
from twinfi_cli.state import HotspotState


def keys(td: type) -> typing.Set[str]:
    return set(typing.get_type_hints(td))


def field_names(cls: type) -> typing.Set[str]:
    return {f.name for f in dataclasses.fields(cls)}


class SchemaMatchesCodeTests(unittest.TestCase):
    def test_dataclasses_and_their_json_types_have_the_same_fields(self) -> None:
        for cls, td in (
            (HotspotState, schema.HotspotJson),
            (HardwareCapability, schema.CapabilityJson),
            (Client, schema.ClientJson),
            (BandCapability, schema.BandJson),
        ):
            with self.subTest(cls.__name__):
                self.assertEqual(field_names(cls), keys(td))

    def test_profile_keys(self) -> None:
        self.assertEqual(set(model.PROFILE_KEYS), keys(schema.Profile))
        self.assertEqual(keys(schema.Settings) | {"password"}, keys(schema.Profile))
        self.assertEqual(schema_errors(model.DEFAULT_PROFILE, schema.Profile), [])

    def test_a_state_converts_to_its_json_type(self) -> None:
        st = HotspotState(
            method="hostapd",
            base_interface="wlo1",
            ap_interface="wlo1_ap",
            ssid="Net",
            channel=6,
            band="bg",
            same_channel_required=True,
            client_limits={"aa:bb:cc:dd:ee:ff": {"pref": 49152, "kbps": 800}},
        )
        self.assertEqual(schema_errors(st.to_dict(), schema.HotspotJson), [])

    def test_a_normalized_config_matches_its_type(self) -> None:
        config = model.normalize({"profiles": {"a": {"hidden": "yes", "client_limits": {"aa:bb:cc:dd:ee:ff": "5"}}}})
        self.assertEqual(schema_errors(config, schema.Config), [])


class TestDocumentsTests(unittest.TestCase):
    """The documents the GUI tests feed in are what the CLI prints."""

    def test_each_matches_its_type(self) -> None:
        config = documents.status_config(profiles=["default", "travel"], client_limits={"aa:bb:cc:dd:ee:ff": 500})
        on = documents.status(
            hotspot=documents.hotspot(blocked=["aa:bb:cc:dd:ee:ff"], notes=["n"]),
            clients=[documents.client("aa:bb:cc:dd:ee:ff", limit_kbps=500)],
            interfaces=[documents.interface("wlo1", "Home")],
            autostart=documents.autostart("systemd", enabled=True, running=False),
            config=config,
        )
        for value, expected in (
            (on, schema.Status),
            (documents.status(), schema.Status),
            (documents.detect(), schema.Detect),
            (documents.detect(documents.capability(ap_sta=False), methods={}), schema.Detect),
            (documents.config_json(config, "secret123"), schema.ConfigJson),
        ):
            with self.subTest(expected=expected.__name__):
                self.assertEqual(schema_errors(value, expected), [])


class HandEditedConfigTests(unittest.TestCase):
    """Values of the wrong type in config.json are read into their declared type."""

    def profile(self, **values: object) -> schema.Profile:
        return model.normalize({"profiles": {"default": values}})["profiles"]["default"]

    def test_wrong_types_become_valid_values(self) -> None:
        profile = self.profile(ssid=1234, interface=7, password=["x"], hidden="no", band=5, allowed_macs=3)
        self.assertEqual(profile["ssid"], "1234")
        self.assertIsNone(profile["interface"])
        self.assertIsNone(profile["password"])
        self.assertIs(profile["hidden"], False)
        self.assertEqual(profile["band"], "auto")
        self.assertIsNone(profile["allowed_macs"])
        self.assertEqual(schema_errors(profile, schema.Profile), [])

    def test_unusable_ssid_gives_the_default(self) -> None:
        for bad in (None, True, ["x"], {"a": 1}):
            with self.subTest(bad=bad):
                self.assertEqual(self.profile(ssid=bad)["ssid"], model.DEFAULT_PROFILE["ssid"])


class SchemaErrorsTests(unittest.TestCase):
    """The runtime check the integration tests run on every --json document."""

    def test_accepts_a_matching_document(self) -> None:
        client: schema.ClientJson = {"mac": "m", "ip": "", "hostname": "", "limit_kbps": None, "blocked": False}
        self.assertEqual(schema_errors([client], typing.List[schema.ClientJson]), [])

    def test_reports_missing_undeclared_and_mistyped_keys(self) -> None:
        errors = schema_errors(
            {"mac": "m", "ip": 1, "hostname": "", "limit_kbps": "5", "blocked": 0, "extra": 1}, schema.ClientJson
        )
        self.assertEqual(
            sorted(errors),
            [
                "$.blocked: 0 is not a bool",
                "$.ip: 1 is not str",
                "$.limit_kbps: '5' is not int",
                "$: undeclared key 'extra'",
            ],
        )
        self.assertEqual(
            schema_errors({}, schema.Join), ["$: missing 'hidden'", "$: missing 'password'", "$: missing 'ssid'"]
        )

    def test_optional_keys_and_nested_types(self) -> None:
        verdict: typing.Dict[str, object] = {"level": "ok", "mode": "ap+sta", "messages": [], "next": "x"}
        self.assertEqual(schema_errors(verdict, schema.Verdict), [])
        self.assertEqual(schema_errors({**verdict, "warnings": [1]}, schema.Verdict), ["$.warnings[0]: 1 is not str"])
        self.assertEqual(schema_errors({"x": True}, typing.Dict[str, int]), ["$['x']: True is not int"])
        self.assertEqual(schema_errors(None, typing.Optional[schema.Join]), [])
        self.assertEqual(schema_errors("x", typing.Optional[int]), ["$: 'x' is not int"])

    def test_conforms_allows_keys_added_later(self) -> None:
        client: typing.Dict[str, object] = {"mac": "m", "ip": "", "hostname": "", "limit_kbps": None, "blocked": False}
        self.assertTrue(schema.conforms(client, schema.ClientJson))
        self.assertTrue(schema.conforms({**client, "vendor": "x"}, schema.ClientJson))
        self.assertEqual(schema.problems({**client, "vendor": "x"}, schema.ClientJson, extra=True), [])
        self.assertFalse(schema.conforms({**client, "blocked": "no"}, schema.ClientJson))
        self.assertFalse(schema.conforms({"mac": "m"}, schema.ClientJson))
        self.assertFalse(schema.conforms([client], schema.ClientJson))


class StateFileTests(unittest.TestCase):
    """The state file is checked against HotspotJson as it is read."""

    def setUp(self) -> None:
        isolate_paths(self)
        self.st = HotspotState(
            method="hostapd",
            base_interface="wlo1",
            ap_interface="wlo1_ap",
            ssid="Net",
            channel=6,
            band="bg",
            same_channel_required=True,
        )

    def write(self, data: object) -> None:
        from twinfi_cli.core import paths

        paths.ensure_run_dir()
        paths.STATE_PATH.write_text(json.dumps(data))

    def test_round_trip(self) -> None:
        state_store.save(self.st)
        self.assertEqual(state_store.load(), self.st)

    def test_other_versions_files_load(self) -> None:
        data = self.st.to_dict()
        older = {k: v for k, v in data.items() if k not in ("profile", "security", "start_options")}
        self.write({**older, "firewall": {}, "added_later": [1, 2]})
        loaded = state_store.load()
        assert loaded is not None
        self.assertEqual((loaded.ssid, loaded.profile, loaded.start_options), ("Net", None, {}))

    def test_wrong_types_make_the_file_unreadable(self) -> None:
        for change in ({"channel": "6"}, {"blocked": "aa:bb"}, {"client_limits": {"m": {"pref": "1", "kbps": 2}}}):
            with self.subTest(change=change):
                self.write({**self.st.to_dict(), **change})
                self.assertIsNone(state_store.load())
        for broken in ([1], {"ssid": "Net"}):  # not an object; required fields missing
            with self.subTest(broken=broken):
                self.write(broken)
                self.assertIsNone(state_store.load())
