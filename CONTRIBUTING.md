# Contributing to twinfi

Thanks for helping! Bug reports with hardware details are as valuable as code.

## Reporting a bug

Please include:

- `twinfi --version` and your distribution
- `twinfi detect --json`
- `iw phy phy0 info` (use your card's phy)
- the failing command with `TWINFI_DEBUG=1`, plus `journalctl -u twinfi -u twinfi-hostapd -n 100` if relevant

If `twinfi detect` gets your card wrong, the `iw phy` output is enough for us to
add a regression test (`tests/fixtures/iw/`).

To test a checkout on real hardware, `sudo scripts/hardware_check.sh` starts
the hotspot, keeps it up while you join from a phone, stops it, checks the
system was restored, and writes `/tmp/twinfi-hardware-report.txt` to attach.
It ends with a PASS/FAIL summary: channel width, whether your WiFi stayed
connected, whether the hotspot stayed up, and cleanup. `BAND=a WIDTH=80` tests
80 MHz on 5 GHz, and `IPERF=1` adds a speed test (options are at the top of
the script). The report contains network names and MAC addresses; remove them
if you'd rather not share them.
`sudo METHOD=p2p scripts/hardware_check.sh` tests the Wi-Fi Direct method on
its own; reports from cards and distributions not yet listed in
[docs/wifi-direct.md](docs/wifi-direct.md) are especially welcome.

## Development setup

```bash
git clone https://github.com/krotrn/twinfi && cd twinfi

# with uv (recommended): creates .venv with the package + dev tools
uv sync && . .venv/bin/activate

# or with pip >= 25.1
python3 -m venv .venv && . .venv/bin/activate && make dev

make check      # lint + format check + type check + tests with coverage
```

`make dev` installs the dev tools (ruff, mypy, pyright, coverage) and the GTK 4 /
libadwaita type stubs (pygobject-stubs, without PyGObject itself) into whichever environment
is active, using uv when available. The dev tools are a PEP 735 dependency
group (`[dependency-groups]` in `pyproject.toml`), so `uv sync` installs them
by default. For the desktop app inside a venv, create it with
`--system-site-packages` so it can see your distribution's PyGObject.

Run your checkout without installing: `./twinfi.py detect`, `sudo ./twinfi.py start`.

The test suite needs **no root and no WiFi hardware**:

```bash
make test       # python -m tests.run: every test, on all cores
make coverage   # same, with a coverage report (CI requires ≥ 97 %)
make lint       # ruff check + ruff format --check
make typecheck  # mypy --strict, no explicit Any (CLI, GUI with GTK code, tests, scripts); pyright
make fmt        # apply formatting
make gui        # run the desktop app from this checkout
make gui-smoke  # build every GUI view headlessly (see below)
```

Coverage says which code the tests run, not whether they would notice it
being wrong. `make mutate` finds out for one module: it changes the code a
little at a time (`<` to `<=`, `and` to `or`, a number, a returned value),
runs the module's tests on each change, and lists the changes they missed.

```bash
make mutate MODULE=twinfi_cli/net/usage.py TESTS=tests.unit.test_usage
make mutate MODULE=twinfi_cli/services/watch.py TESTS=tests.unit.test_watch ARGS="--limit 40"  # a sample: quicker
```

It works on temporary copies, never your checkout. Pull requests don't run it: the
Weekly workflow does, for five modules at a time, and lists them in its summary. Some
of what it lists makes no difference to the program; add a test where it does.
Use it with unit tests and without root. `python scripts/mutate.py --help` has
the options.

### GUI changes

Read "The GUI" in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) first. In short:

- The GUI talks to the CLI only (`twinfi_gui/backend.py`). Add the operation
  to the CLI first, then call it from the GUI.
- It must run on libadwaita 1.1 / GTK 4.6 (Ubuntu 22.04) and should look
  current on the newest release. Outside `twinfi_gui/compat.py`, use only
  libadwaita 1.1 API. For anything newer, add a helper to `compat.py` that
  checks `hasattr(Adw, "Widget")` and falls back. `tests/unit/test_gui.py`
  enforces this.
- Don't block the main loop: run subprocesses through `window.run_async` or
  `window.run_privileged`.
- Escape user-controlled text with `compat.esc()` before putting it in a row,
  toast or status page.
- Keep logic that doesn't need GTK in `helpers.py` or `backend.py`, where it
  can be unit-tested.

Check every view without a desktop session and get screenshots for your PR:

```bash
make gui-smoke                  # writes gui-screenshots/*.png
```

This needs `gtk4-broadwayd` (Arch: `gtk4`, Debian/Ubuntu: `libgtk-4-bin`,
Fedora: `gtk4`) or `Xvfb`. On PyGObject older than 3.44 it still checks every
view but can't take screenshots (Debian 12), or takes them through Xvfb and
ImageMagick (Ubuntu 22.04). CI runs it on Ubuntu 22.04, Debian 12, Ubuntu
24.04, Fedora and Arch and uploads the screenshots as artifacts.

To update the README screenshots and the app's tour (`app.gif`, made with
ImageMagick), render them with the stock theme so your own GTK settings don't
leak in:

```bash
XDG_CONFIG_HOME=$(mktemp -d) python3 scripts/gui_smoke.py /tmp/shots --jobs 8
cp /tmp/shots/speed.png        docs/screenshots/hotspot.png
cp /tmp/shots/on-clients.png   docs/screenshots/devices.png
cp /tmp/shots/device.png       docs/screenshots/device.png
cp /tmp/shots/usage.png        docs/screenshots/usage.png
cp /tmp/shots/off-settings.png docs/screenshots/settings.png
cp /tmp/shots/on-share.png     docs/screenshots/share.png
cp /tmp/shots/narrow.png       docs/screenshots/narrow.png
convert -delay 250 -loop 0 docs/screenshots/{hotspot,devices,device,usage,settings}.png \
  /tmp/shots/settings-network.png -background white -alpha remove +dither -colors 128 \
  -layers Optimize docs/screenshots/app.gif
```

## Guidelines

- Read [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) first. Keep dependencies
  pointing down the layers: `cmd` → `services` → `net`/`hw`/`config` → `core`
  (`tests/unit/test_architecture.py` checks it).
- Start processes only through `core.shell.run` with an argv list. Never
  `shell=True`, and never put secrets in argv.
- Show a secret only through `output.reveal_secret`, `reveal_field` or
  `reveal_document`, never `print` or `output.info` (which is logged).
- Library code raises `TwinfiError` subclasses with `hints`. It doesn't print
  advice or call `sys.exit`.
- Any change to system state must be undoable: register a rollback step in the
  `Transaction`, and record what `stop` needs in `HotspotState`.
- Write all files through `core.fsutil.atomic_write`.
- Add tests. Prefer pure functions (parsers, renderers, decisions) with unit
  tests, use `FakeShell` for command sequences, and add an integration test in
  `tests/integration/` for new user-visible behaviour.
- Python ≥ 3.10 and the standard library only for the CLI.
- Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/)
  (`feat:`, `fix:`, `docs:`, `refactor:`, `test:`, `ci:`, `chore:`).
- Add a line to `CHANGELOG.md` under "Unreleased" for user-visible changes.
- `--json` output is a public interface ([docs/json-output.md](docs/json-output.md)):
  add keys freely, and document renames or removals in the changelog. Add a
  key to its `TypedDict` in `twinfi_cli/schema.py` too; the integration tests
  fail on keys the type doesn't declare.
- Keep functions small: ruff rejects complexity over 10 and too many
  branches or statements. Split a long function into named steps, and
  dispatch on a value with a table rather than an if/elif chain. Declare a
  fact once: a new command is one `Command` in `cmd/registry.py`; a new setting value
  goes in `config/validate.py` (the CLI and the app follow it).
- Everything is typed, tests included: write no `Any` (mypy rejects it). Give
  JSON-shaped data a `TypedDict` and narrow `object` with `isinstance`, or
  with `schema.conforms` for a whole document; don't `cast`. Annotate what
  `json.load` returns as `object`. The modules listed under
  `disallow_any_expr` in `pyproject.toml` may not use an `Any` a library
  returns either; add a module there once it has none. A new call into
  jeepney or qrcode needs its signature in `typings/`.

## Releasing (maintainers)

1. Make sure `CHANGELOG.md` has everything under `## [Unreleased]`.
2. Run the **Version Bump** workflow (Actions → Version Bump → `X.Y.Z`). It
   updates every version field and turns "Unreleased" into
   `## [X.Y.Z] - date`, commits, tags `vX.Y.Z` and starts **Release**.
   Locally, the same steps are:

   ```bash
   python scripts/bump_version.py X.Y.Z
   python scripts/release_check.py X.Y.Z
   git commit -am "chore: release X.Y.Z" && git tag vX.Y.Z && git push origin main vX.Y.Z
   ```

**Release** (`.github/workflows/release.yml`) publishes only after every check
passes:

```mermaid
flowchart LR
    V["verify<br/>versions + changelog"] --> CI["CI<br/>lint, tests,<br/>GUI on 7 distros,<br/>Python build"]
    V --> PK["packages<br/>Arch, .deb, .rpm, Nix,<br/>install tests, lintian"]
    CI --> AT["attest<br/>build provenance"]
    PK --> AT
    AT --> PYPI["PyPI"]
    AT --> GH["GitHub release"]
    AT --> PAC["pacman repo"]
    AT --> AUR["AUR"]
    AT --> PPA["Launchpad PPA"]
    AT --> COPR["COPR"]
```

| Target         | Needs                                                                     |
| -------------- | ------------------------------------------------------------------------- |
| PyPI           | trusted publisher for this repo + `pypi` environment (no stored token)    |
| GitHub release | nothing; notes come from the CHANGELOG section, files get `SHA256SUMS`    |
| pacman repo    | nothing (`ARCH_GPG_PRIVATE_KEY` to sign it)                               |
| AUR            | `AUR_SSH_PRIVATE_KEY`                                                     |
| Launchpad PPA  | `LAUNCHPAD_GPG_PRIVATE_KEY` (+ `LAUNCHPAD_GPG_PASSPHRASE`), `vars.PPA`    |
| COPR           | `COPR_API_CONFIG`; `vars.COPR` if it isn't `krotrn/twinfi`                |

Targets whose secret is missing are skipped with a notice. Every release
file carries a build-provenance attestation:
`gh attestation verify twinfi_X.Y.Z-1_all.deb --repo krotrn/twinfi`.

Build packages locally with `packaging/arch/ci-build.sh local` (Arch) or
`packaging/deb/ci-build.sh binary` (on Ubuntu) or `packaging/rpm/ci-build.sh`
(on Fedora or openSUSE). `nix flake check` builds the Nix package and tries it on a
NixOS virtual machine (`packaging/nix/test.nix`); nothing is published for Nix, as the
flake is read from this repository. `nix flake update` moves its `flake.lock` to a newer
nixpkgs; do that now and then.

#### Setting up COPR (once)

1. Sign in to [COPR](https://copr.fedorainfracloud.org) with a Fedora account and
   make a project named `twinfi`. As chroots, tick `x86_64` and `aarch64` of every
   current Fedora release and `rawhide`, and tick *Follow Fedora branching*, which
   adds new releases by itself. No build-time network access is needed.
2. If the project isn't `krotrn/twinfi`, set the repository variable `COPR` to
   `account/project`.
3. Open <https://copr.fedorainfracloud.org/api>, and save the whole text it shows
   (from `[copr-cli]` on) as the repository secret `COPR_API_CONFIG`.
4. Once the first release has been built there, tell people in the README, under
   *Fedora*: `sudo dnf copr enable krotrn/twinfi`, then `sudo dnf install twinfi`.
   `sudo twinfi update` already knows a package from COPR and updates it with dnf.

The token expires after 180 days: before a release, make a new one on the same page
and update the secret. With an expired one only the COPR job fails; run it again after
the update.

### Automation

- **Dependabot** proposes updates to GitHub Actions and the dev tools weekly.
- **CodeQL** scans the Python code and the workflows on every PR and weekly.
- **Weekly** runs every check once more, on Sundays, since distributions and tools change without
  a commit here. It adds what takes too long for a PR: the runtime tests on ARM, a hotspot that runs
  for five hours, and mutation tests. *Actions → Weekly → Run workflow* starts it at any time.
