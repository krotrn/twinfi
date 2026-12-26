# `nix flake check`: twinfi on a NixOS machine with simulated Wi-Fi.
module: {
  name = "twinfi";

  nodes.machine =
    { lib, ... }:
    {
      imports = [ module ];
      programs.twinfi = {
        enable = true;
        startAtBoot = true;
      };
      boot.kernelModules = [ "mac80211_hwsim" ];
      networking.wireless.enable = lib.mkOverride 0 true; # test machines turn it off
    };

  testScript = ''
    import json


    def method():
        return json.loads(machine.succeed("twinfi status --json"))["hotspot"]["method"]


    machine.wait_for_unit("multi-user.target")

    with subtest("the boot service starts the hotspot"):
        machine.wait_until_succeeds("twinfi status --check")
        print(machine.succeed("twinfi status; systemctl status twinfi.service"))
        machine.succeed("test -e /etc/twinfi/config.json")
        assert method() == "hostapd", method()

    with subtest("NetworkManager knows the hotspot's connection"):
        # Whether it then starts depends on how fast the machine is.
        said = machine.execute("systemctl stop twinfi.service; twinfi start --method nmcli 2>&1")[1]
        assert "unknown connection" not in said, said
        machine.succeed("twinfi stop")

    with subtest("the desktop app may ask for the password"):
        action = machine.succeed("pkaction --action-id com.github.twinfi.manage --verbose")
        binary = action.split("policykit.exec.path -> ")[1].split()[0]
        machine.succeed(f"test $(realpath $(which twinfi)) = {binary}")

    with subtest("what is up to the configuration is left to it"):
        for command, hint in (
            ("enable", "programs.twinfi.startAtBoot = true"),
            ("disable", "programs.twinfi.startAtBoot = false"),
            ("update", "nix flake update twinfi"),
            ("schedule 08:00-23:00", "startAt"),
        ):
            assert hint in machine.fail(f"twinfi {command} 2>&1"), command

    with subtest("uninstall stops it and removes its settings"):
        assert "programs.twinfi" in machine.succeed("twinfi uninstall --yes 2>&1")
        machine.fail("systemctl is-active twinfi.service")
        machine.fail("test -e /etc/twinfi || test -e /run/twinfi")
  '';
}
