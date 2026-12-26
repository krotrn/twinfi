{
  description = "Run a Wi-Fi hotspot on Linux while staying connected to Wi-Fi (AP+STA)";

  inputs.nixpkgs.url = "https://channels.nixos.org/nixos-unstable/nixexprs.tar.xz";

  outputs =
    { self, nixpkgs }:
    let
      forEachSystem =
        output:
        nixpkgs.lib.genAttrs [ "x86_64-linux" "aarch64-linux" ] (
          system: output nixpkgs.legacyPackages.${system}
        );
    in
    {
      packages = forEachSystem (pkgs: {
        default = pkgs.callPackage ./packaging/nix/package.nix { };
      });
      nixosModules.default = ./packaging/nix/module.nix;
      checks = forEachSystem (pkgs: {
        nixos = pkgs.testers.runNixOSTest (import ./packaging/nix/test.nix self.nixosModules.default);
      });
    };
}
