# The NixOS module: `twinfi enable`, the sleep hook and the app's password prompt, as configuration.
{
  config,
  lib,
  pkgs,
  ...
}:

let
  cfg = config.programs.twinfi;
in
{
  options.programs.twinfi = {
    enable = lib.mkEnableOption "twinfi, a Wi-Fi hotspot next to the Wi-Fi connection";
    package = lib.mkOption {
      type = lib.types.package;
      default = pkgs.callPackage ./package.nix { };
      defaultText = lib.literalMD "the package of twinfi's flake, built with this system's nixpkgs";
      description = "The twinfi package to use.";
    };
    startAtBoot = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Whether to start the hotspot at boot and keep it running, as `twinfi enable` does elsewhere.";
    };
  };

  config = lib.mkIf cfg.enable {
    networking.networkmanager.enable = lib.mkDefault true;
    environment.systemPackages = [ cfg.package ];
    # Where NixOS has systemd look for them.
    environment.etc."systemd/system-sleep/twinfi".source =
      "${cfg.package}/lib/systemd/system-sleep/twinfi-sleep";
    systemd.packages = [ cfg.package ];
    systemd.services.twinfi.wantedBy = lib.optional cfg.startAtBoot "multi-user.target";
  };
}
