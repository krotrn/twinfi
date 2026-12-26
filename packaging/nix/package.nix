{
  lib,
  python3Packages,
  wrapGAppsHook4,
  gobject-introspection,
  desktop-file-utils,
  installShellFiles,
  gtk4,
  libadwaita,
  networkmanager,
  iw,
  iproute2,
  hostapd,
  dnsmasq,
  nftables,
  iptables,
  conntrack-tools,
  openssl,
  usbutils,
  pciutils,
  systemd,
}:

let
  # What twinfi runs. After the system's own in PATH: its nmcli matches its NetworkManager.
  tools = lib.makeBinPath [
    networkmanager
    iw
    iproute2
    hostapd
    dnsmasq
    nftables
    iptables
    conntrack-tools
    openssl
    usbutils
    pciutils
    systemd
  ];
in
python3Packages.buildPythonApplication {
  pname = "twinfi";
  inherit ((lib.importTOML ../../pyproject.toml).project) version;
  pyproject = true;
  # Without install.sh and get.sh: their tests need a system that isn't Nix's.
  src = lib.fileset.toSource {
    root = ../..;
    fileset = lib.fileset.unions [
      ../../pyproject.toml
      ../../README.md
      ../../LICENSE
      ../../twinfi_cli
      ../../twinfi_gui
      ../../tests
    ];
  };

  build-system = [ python3Packages.setuptools ];
  dependencies = [
    python3Packages.jeepney
    python3Packages.pygobject3
    python3Packages.qrcode
  ];
  nativeBuildInputs = [
    wrapGAppsHook4
    gobject-introspection
    desktop-file-utils
    installShellFiles
  ];
  buildInputs = [
    gtk4
    libadwaita
  ];
  nativeCheckInputs = [ openssl ];

  checkPhase = ''
    runHook preCheck
    python -m unittest discover -s tests -t .
    runHook postCheck
  '';

  postInstall = ''
    rm $out/bin/apsta  # the name until 0.13, which Nix never had
    install -Dm644 twinfi_cli/data/twinfi.service -t $out/lib/systemd/system
    install -Dm755 twinfi_cli/data/twinfi-sleep -t $out/lib/systemd/system-sleep
    install -Dm644 twinfi_cli/data/com.github.twinfi.policy -t $out/share/polkit-1/actions
    substituteInPlace $out/lib/systemd/system/twinfi.service \
      $out/lib/systemd/system-sleep/twinfi-sleep \
      $out/share/polkit-1/actions/com.github.twinfi.policy \
      --replace-fail /usr/bin/twinfi $out/bin/twinfi
    wrapProgram $out/lib/systemd/system-sleep/twinfi-sleep --suffix PATH : ${lib.makeBinPath [ systemd ]}

    install -Dm644 twinfi_gui/data/com.github.twinfi.Gtk.desktop -t $out/share/applications
    install -Dm644 twinfi_gui/data/com.github.twinfi.Gtk.metainfo.xml -t $out/share/metainfo
    mkdir -p $out/share/icons
    cp -r twinfi_gui/data/icons/hicolor $out/share/icons/
    desktop-file-validate $out/share/applications/com.github.twinfi.Gtk.desktop

    bash ${../../panel}/install.sh $out/share $out/bin/twinfi

    for shell in bash zsh fish; do
      python -m twinfi_cli completion $shell > twinfi.$shell
    done
    installShellCompletion --cmd twinfi --bash twinfi.bash --zsh twinfi.zsh --fish twinfi.fish
  '';

  # One wrapper for Python and GTK. The app finds this twinfi first: the one in the polkit policy.
  dontWrapGApps = true;
  preFixup = ''
    makeWrapperArgs+=("''${gappsWrapperArgs[@]}" --prefix PATH : $out/bin --suffix PATH : ${tools})
  '';

  meta = {
    description = "Run a Wi-Fi hotspot while staying connected to Wi-Fi (AP+STA)";
    homepage = "https://github.com/krotrn/twinfi";
    changelog = "https://github.com/krotrn/twinfi/blob/main/CHANGELOG.md";
    license = lib.licenses.mit;
    platforms = lib.platforms.linux;
    mainProgram = "twinfi";
  };
}
