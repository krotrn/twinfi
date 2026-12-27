"""The GUI's only way to talk to twinfi: the CLI, with JSON for data.

Keeping the GUI a client of the CLI means one implementation of every
operation and one privilege boundary: privileged calls run
``pkexec /path/to/twinfi <args>`` (covered by the com.github.twinfi.manage
polkit action), never a root shell. Once `twinfi no-password on` lets this user do
the everyday ones without a password, those run ``twinfi-everyday`` instead. Secrets travel over stdin, never argv.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import IO, Callable, List, Mapping, Optional, Sequence, Tuple

from twinfi_cli import __version__
from twinfi_cli.config.everyday import is_everyday
from twinfi_cli.schema import ConfigJson, Detect, Join, PersonJson, PhoneJson, SlowJson, Status, UsageDays, conforms

TWINFI = shutil.which("twinfi") or "/usr/bin/twinfi"


@dataclass
class Result:
    ok: bool
    message: str
    stdout: str = ""
    stderr: str = ""  # its warnings, or what an error advises
    config: Optional[ConfigJson] = None  # from secrets()
    join: Optional[Join] = None  # from add_person() and show_person()
    phones: Optional[PhoneJson] = None  # from allow_phone() and what else is about the page for phones
    problem: str = ""  # why that password doesn't work now
    restart: bool = False  # what was saved waits for the running hotspot's restart


def strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def first_error(text: str) -> str:
    """The error in what a command said; without one, the first line."""
    lines = [line.strip() for line in strip_ansi(text).splitlines() if line.strip("✘⚠ \t")]
    found = next((line for line in lines if line.startswith("✘")), lines[0] if lines else "Unknown error")
    return found.lstrip("✘⚠ ").strip()[:200]


def warnings_in(stderr: str) -> List[str]:
    lines = (line.strip() for line in strip_ansi(stderr).splitlines())
    return [line.lstrip("⚠ ") for line in lines if line.startswith("⚠")]


def hints_in(stderr: str) -> List[str]:
    """What an error's text advises, but not what is for the terminal."""
    after = strip_ansi(stderr).rpartition("✘")[2].splitlines()[1:]
    return [line.strip() for line in after if line.startswith("     ") and "sudo " not in line]


def pkexec_failure(returncode: int, stderr: str) -> Optional[str]:
    """Explain failures that come from pkexec itself rather than twinfi."""
    low = stderr.lower()
    if "no authentication agent" in low:
        return "No polkit authentication agent is running. Start one (e.g. polkit-gnome) or use the terminal."
    if returncode == 126:
        return "Authentication cancelled."
    if returncode == 127 and ("not authorized" in low or "authorization" in low or not stderr.strip()):
        return "Not authorized."
    return None


# Changing a schedule waits up to two minutes for a scheduled start or stop under way,
# then for systemd; the time to type the password counts too.
AD_LIST_TIMEOUT = 420  # typing the password, and the download (adlist.DEADLINE)
SCHEDULE_TIMEOUT = 300


def _run(argv: List[str], stdin: Optional[str] = None, timeout: float = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=timeout,
        env={**os.environ, "NO_COLOR": "1"},
    )


Heard = Callable[[str], object]  # gets each line a command prints, as it comes, in another thread


def _run_heard(argv: List[str], stdin: Optional[str], timeout: float, heard: Heard) -> subprocess.CompletedProcess[str]:
    """As ``_run``, and ``heard`` gets each line of its output at once."""
    out: List[str] = []
    err: List[str] = []

    def read(stream: IO[str], lines: List[str], tell: Optional[Heard] = None) -> None:
        for line in stream:
            lines.append(line)
            if tell is not None:
                tell(strip_ansi(line).rstrip("\n"))

    with subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        env={**os.environ, "NO_COLOR": "1"},
    ) as proc:
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None  # they are pipes
        readers = [
            threading.Thread(target=read, args=(proc.stdout, out, heard), daemon=True),
            threading.Thread(target=read, args=(proc.stderr, err), daemon=True),
        ]
        for reader in readers:
            reader.start()
        try:
            proc.stdin.write(stdin or "")
            proc.stdin.close()
        except BrokenPipeError:
            pass  # it ended without reading it: its error says why
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise
        for reader in readers:
            reader.join()
    return subprocess.CompletedProcess(argv, proc.returncode, "".join(out), "".join(err))


SITES_BLOCKED = "Blocked. Devices may remember a site's address for some minutes."


class StatusReader:
    """Asks one ``twinfi status --serve`` each time: that takes milliseconds, starting one a fifth of a second.
    It ends with this process, whose end closes its input."""

    ANSWER_SECONDS = 30.0
    UPDATE_SECONDS = 10.0  # by then, an update that replaced twinfi has replaced its other files too

    def __init__(self, twinfi: str) -> None:
        self._twinfi = twinfi
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._version: Optional[Tuple[int, int, bool]] = None
        self.settled = False  # no update is under way

    def read(self) -> object:
        """The status document; None if it can't be read this way."""
        with self._lock:
            try:
                return self._ask()
            except (OSError, ValueError):
                self._end()
                return None

    def _ask(self) -> object:
        found = os.stat(self._twinfi)
        self.settled = time.time() - found.st_ctime >= self.UPDATE_SECONDS
        # Started in the middle of an update, it may have read the old files: again once that is over.
        version = (found.st_ino, found.st_mtime_ns, self.settled)
        if self._proc is None or version != self._version:  # none yet, or twinfi was updated
            self._end()
            self._version = version
            self._proc = subprocess.Popen(
                [self._twinfi, "status", "--serve"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                env={**os.environ, "NO_COLOR": "1"},
            )
        proc = self._proc
        assert proc.stdin is not None and proc.stdout is not None  # they are pipes
        too_long = threading.Timer(self.ANSWER_SECONDS, proc.kill)
        too_long.daemon = True
        too_long.start()
        try:
            proc.stdin.write("\n")
            proc.stdin.flush()
            answer: object = json.loads(proc.stdout.readline())  # "" if it ended: a ValueError
        finally:
            too_long.cancel()
        return answer

    def _end(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        proc.kill()
        try:
            proc.communicate()  # closes the pipes
        except (OSError, ValueError):
            pass  # what was still to be written to it


class TwinfiBackend:
    def __init__(self, twinfi: str = TWINFI):
        self.twinfi = twinfi
        self._everyday = f"{twinfi}-everyday"
        self._no_password = False  # from the last status
        self._reader = StatusReader(twinfi)
        self._first_version = ""
        self.updated_to = ""  # the version that replaced this app's while it ran

    def available(self) -> bool:
        return os.path.isfile(self.twinfi) and os.access(self.twinfi, os.X_OK)

    # ── unprivileged ──────────────────────────────────────────────────────────

    def _json(self, *args: str, timeout: float = 30) -> object:
        """A ``--json`` command's document, or None if it failed."""
        try:
            proc = _run([self.twinfi, *args], timeout=timeout)
            if proc.returncode != 0:
                return None
            data: object = json.loads(proc.stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        return data

    # The CLI ships in the same package and writes these documents
    # (twinfi_cli.schema); one that doesn't conform is treated as a failure.
    # Keys a newer CLI adds are allowed.

    def status(self) -> Optional[Status]:
        """From the ``twinfi`` that stays running for this; from one for each if that fails."""
        data = self._reader.read()
        if data is None:
            data = self._json("status", "--json")
        self._notice_update(data)
        if not conforms(data, Status):
            return None
        self._no_password = data["without_asking"] and os.access(self._everyday, os.X_OK)
        return data

    def _notice_update(self, data: object) -> None:
        """Also if a new version's document isn't one this app can read. Another version from the start on is
        another installation's, which a restart wouldn't change."""
        version = data.get("version") if isinstance(data, dict) else None
        if not isinstance(version, str) or not self._reader.settled:
            return
        self._first_version = self._first_version or version
        self.updated_to = "" if version in (__version__, self._first_version) else version

    def detect(self) -> Optional[Detect]:
        data = self._json("detect", "--json")
        return data if conforms(data, Detect) else None

    def why_slow(self, speed: bool = False) -> Optional[SlowJson]:
        """``speed``: measure too, which downloads some megabytes."""
        data = self._json("why-slow", "--json", *(["--speed"] if speed else []), timeout=90 if speed else 30)
        return data if conforms(data, SlowJson) else None

    def phones(self) -> Optional[PhoneJson]:
        """The page phones control the hotspot with."""
        data = self._json("phone", "show", "--json")
        return data if conforms(data, PhoneJson) else None

    def usage(self) -> Optional[UsageDays]:
        data = self._json("usage", "--json")
        return data if conforms(data, UsageDays) else None

    def usage_csv(self) -> Optional[str]:
        """What each device used each day, as a CSV file's text; None if it can't be read."""
        try:
            proc = _run([self.twinfi, "usage", "--csv"], timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
        return proc.stdout if proc.returncode == 0 else None

    def text(self, *args: str) -> str:
        try:
            proc = _run([self.twinfi, *args], timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            return str(exc)
        return strip_ansi(proc.stdout + proc.stderr).strip()

    # ── privileged ────────────────────────────────────────────────────────────

    def privileged(
        self,
        *args: str,
        stdin: Optional[str] = None,
        success: str = "Done.",
        timeout: float = 120,
        heard: Optional[Heard] = None,
    ) -> Result:
        program = self._everyday if self._no_password and is_everyday(args) else self.twinfi
        argv = ["pkexec", program, *args]
        try:
            proc = _run(argv, stdin, timeout) if heard is None else _run_heard(argv, stdin, timeout, heard)
        except FileNotFoundError:
            return Result(False, "pkexec not found; install polkit.")
        except subprocess.TimeoutExpired:
            return Result(False, "The operation timed out.")
        except OSError as exc:
            # e.g. a timed-out action already running as root, which this user can't kill
            return Result(False, f"Could not run twinfi: {exc.strerror or exc}")
        if proc.returncode == 0:
            return Result(True, success, proc.stdout, proc.stderr)
        if not proc.stdout:
            reason = pkexec_failure(proc.returncode, proc.stderr)
            if reason:
                return Result(False, reason)
        return Result(False, first_error(proc.stderr or proc.stdout), stderr=proc.stderr)

    def _changed(self, result: Result) -> Result:
        """Say so when the change waits for a restart."""
        if self._waits(result).restart:
            result.message = f"{result.message} Restart the hotspot to use them."
        elif result.ok and "Devices need the new name or password" in result.stdout:
            result.message = f"{result.message} Devices need the new name or password to join."
        return result

    @staticmethod
    def _waits(result: Result) -> Result:
        """Note whether the change waits for a restart (the CLI tells, knowing what changed and what runs)."""
        result.restart = result.ok and "Restart the hotspot to apply" in result.stdout
        return result

    def _watched(self, result: Result) -> Result:
        """Say so when no watcher will follow what was set (the CLI tells, knowing what runs)."""
        if result.ok and "No watcher runs for the hotspot" in result.stderr:
            result.message = "Saved, but nothing watches this hotspot. Stop and start it to have it followed."
        elif result.ok and "On this system only the service" in result.stderr:
            result.message = "Saved, but on this system only a hotspot started by Start at boot follows it."
        return result

    def start(self, allow_disconnect: bool = False, ssid: str = "", password: str = "") -> Result:
        """Start the hotspot, first saving a new ``ssid`` or ``password`` (over stdin, never on the
        command line) in the active profile."""
        args = ["start"] + (["--allow-disconnect"] if allow_disconnect else [])
        if ssid:
            args.append(f"--ssid={ssid}")  # in one: it may start with "-"
        if password:
            args.append("--password-stdin")
        stdin = password + "\n" if password else None
        # It may try several methods.
        return self.privileged(*args, stdin=stdin, success="Hotspot started.", timeout=180)

    def stop(self) -> Result:
        return self.privileged("stop", success="Hotspot stopped.")

    def restart(self) -> Result:
        return self.privileged("restart", success="Hotspot restarted.", timeout=240)  # a stop and a start

    def secrets(self) -> Result:
        """Active profile settings including the password (asks for authentication)."""
        result = self.privileged("config", "--json", "--show-password", success="")
        if result.ok:
            try:
                data: object = json.loads(result.stdout)
            except ValueError:
                data = None
            if not conforms(data, ConfigJson):
                return Result(False, "Could not read the configuration.")
            result.config = data
        return result

    def add_person(self, name: str) -> Result:
        """Give ``name`` a password of their own; the result's ``join`` has it."""
        result = self._joined(self.privileged("people", "add", "--json", "--", name, success=f"{name} can join now."))
        if result.problem:
            result.message = result.problem
        return result

    def show_person(self, name: str) -> Result:
        return self._joined(self.privileged("people", "show", "--json", "--", name, success=""))

    def _joined(self, result: Result) -> Result:
        if not result.ok:
            return result
        try:
            data: object = json.loads(result.stdout)
        except ValueError:
            data = None
        if not conforms(data, PersonJson):
            return Result(False, "Could not read the password.")
        result.join = data["join"]
        self._waits(result)
        result.problem = (
            "This password works once the hotspot is restarted." if result.restart else data["problem"] or ""
        )
        return result

    def remove_person(self, name: str) -> Result:
        """Make the password of ``name`` stop working; their devices are disconnected."""
        return self.privileged("people", "remove", "--", name, success=f"The password of {name} doesn't work any more.")

    def turn_on_guest(self, name: str, password: str) -> Result:
        """Turn on the guest network, or change its ``name`` or ``password`` ("" for either: the last one);
        the result's ``join`` has both. The password goes over stdin, never on the command line."""
        args = ["guest", "on", "--json", *(["--password-stdin"] if password else []), *(["--", name] if name else [])]
        result = self._joined(
            self.privileged(*args, stdin=password + "\n" if password else None, success="Guests can join now.")
        )
        if result.problem:
            result.message = result.problem
        return result

    def show_guest(self) -> Result:
        return self._joined(self.privileged("guest", "show", "--json", success=""))

    def turn_off_guest(self) -> Result:
        return self.privileged("guest", "off", success="The guest network is off.")

    def allow_phone(self, mac: str) -> Result:
        """Let ``mac`` control the hotspot, and turn the page for that on."""
        return self._phones("on", "--json", "--", mac, success="That phone can control the hotspot.")

    def turn_on_phones(self) -> Result:
        return self._phones("on", "--json", success="Your phones can control the hotspot.")

    def new_phone_password(self) -> Result:
        return self._phones("password", "--json", success="The page has a new password.")

    def turn_off_phones(self) -> Result:
        return self.privileged("phone", "off", success="Phones can't control the hotspot any more.")

    def forbid_phone(self, mac: str) -> Result:
        return self.privileged("phone", "remove", mac, success="That phone can't control the hotspot any more.")

    def _phones(self, *args: str, success: str) -> Result:
        result = self.privileged("phone", *args, success=success)
        if not result.ok:
            return result
        try:
            data: object = json.loads(result.stdout)
        except ValueError:
            data = None
        if not conforms(data, PhoneJson):
            return Result(False, "Could not read the page's address.")
        result.phones = data
        return result

    def _by_vpn(self, *args: str, success: str, timeout: float = 120) -> Result:
        """``twinfi vpn ...``, saying so when the devices have no internet now."""
        return self._warned(self.privileged("vpn", *args, success=success, timeout=timeout))

    @staticmethod
    def _warned(result: Result) -> Result:
        """Say what the CLI warns of, too, or what it advises: such as the package that is missing."""
        more = warnings_in(result.stderr) if result.ok else hints_in(result.stderr)
        result.message = " ".join([result.message, *more])
        return result

    def turn_on_vpn(self, name: str, devices: Optional[Sequence[str]]) -> Result:
        """Send ``devices`` (None: all) through the VPN ``name`` ("auto": the one that is up)."""
        whose = ["--only", *devices] if devices is not None else ["--all"]
        return self._by_vpn("on", *whose, "--", name, success="Devices go through the VPN, or have no internet.")

    def turn_off_vpn(self) -> Result:
        return self._by_vpn("off", success="Devices use this computer's own connection.")

    def send_only_through_vpn(self, client: str) -> Result:
        return self._by_vpn("on", "--only", client, success="Only that device goes through the VPN.")

    def send_all_through_vpn(self) -> Result:
        return self._by_vpn("on", "--all", success="Every device goes through the VPN.")

    def add_to_vpn(self, client: str) -> Result:
        return self._by_vpn("add", client, success="The device goes through the VPN.")

    def remove_from_vpn(self, client: str) -> Result:
        return self._by_vpn("remove", client, success="The device goes past the VPN now.")

    def import_vpn(self, name: str, text: str, heard: Heard) -> Result:
        """Add the VPN in ``text``, with its login, as ``name``, and connect it."""
        result = self.privileged(
            *("vpn", "import", "-", "--log", "--name", name),
            stdin=text,
            success=f"{name} is added.",
            timeout=300,
            heard=heard,
        )
        if result.ok and "and connected it" in result.stdout:
            result.message = f"{name} is added and connected."
        return self._warned(result)

    def connect_vpn(self, name: str, heard: Heard) -> Result:
        """``heard`` gets the steps and the log's lines."""
        success = f"{name} is connected."
        return self._warned(self.privileged("vpn", "connect", "--log", name, success=success, timeout=300, heard=heard))

    def disconnect_vpn(self, name: str) -> Result:
        return self._by_vpn("disconnect", name, success=f"{name} is disconnected, until you connect it.")

    def delete_vpn(self, name: str) -> Result:
        return self._by_vpn("delete", name, success=f"{name} is deleted.")

    def make_backup(self) -> Result:
        """Every setting, with the passwords, as the text of a file, in the result's ``stdout``."""
        return self.privileged("backup", "-", success="")

    def make_report(self) -> Result:
        """What an issue about a problem needs, names and passwords left out, in the result's ``stdout``."""
        return self.privileged("report", "-", success="", timeout=300)  # commands may hang

    def restore_backup(self, text: str) -> Result:
        return self._restored(self.privileged("restore", "-", stdin=text, timeout=SCHEDULE_TIMEOUT))

    def undo_restore(self) -> Result:
        return self._restored(self.privileged("restore", "--undo", timeout=SCHEDULE_TIMEOUT))

    def _restored(self, result: Result) -> Result:
        if self._waits(result).restart:
            result.message = "Settings restored. Restart the hotspot to use them."
        elif result.ok:
            result.message = "Settings restored."
        if result.ok:  # and what this computer can't have
            result.message = " ".join([result.message, *warnings_in(result.stderr)])
        return result

    def set_config(self, changes: Mapping[str, str], password: str = "", success: str = "Settings saved.") -> Result:
        """Save settings of the active profile, e.g. {"band": "a"}, as ``twinfi config --set`` takes
        them; a new ``password`` goes over stdin, never on the command line."""
        args = ["config"]
        for key, value in changes.items():
            args += ["--set", f"{key}={value}"]
        if password:
            args.append("--password-stdin")
        stdin = password + "\n" if password else None
        return self._changed(self.privileged(*args, stdin=stdin, success=success))

    def generate_password(self) -> Result:
        result = self._waits(self.privileged("config", "--generate-password", success="New password set."))
        if result.restart:
            result.message = "New password set. Restart the hotspot to use it."
        elif result.ok and "Devices need the new" in result.stdout:
            result.message = "New password set. Devices need it to join."
        return result

    def delete_profile(self, name: str) -> Result:
        return self.privileged("profile", "delete", name, success=f"Deleted profile “{name}”.")

    def use_profile(self, name: str) -> Result:
        result = self._waits(self.privileged("profile", "use", name, success=f"Using profile “{name}”."))
        if result.restart:
            result.message = f"Using profile “{name}” from the next start."
        return result

    def create_profile(self, name: str) -> Result:
        return self.privileged("profile", "create", name, success=f"Created profile “{name}”.")

    def disconnect(self, client: str, block: bool = False) -> Result:
        args = ["clients", "disconnect", client] + (["--block"] if block else [])
        return self.privileged(*args, success="Device blocked." if block else "Device disconnected.")

    def unblock(self, client: str) -> Result:
        return self.privileged("clients", "unblock", client, success="Device unblocked.")

    def limit(self, client: str, kbps: int) -> Result:
        return self.privileged("clients", "limit", client, str(kbps), success="Speed limit applied.")

    def unlimit(self, client: str) -> Result:
        return self.privileged("clients", "unlimit", client, success="Speed limit removed.")

    def cap(self, client: str, value: str) -> Result:
        """Give a device its own data cap: MB, "off" for none, or "" for the profile's again."""
        if not value:
            return self.privileged("clients", "uncap", client, success="The device has the profile's data cap again.")
        success = "The device has no data cap." if value == "off" else "Data cap set."
        return self._watched(self.privileged("clients", "cap", client, value, success=success))

    def pause(self, client: str) -> Result:
        """Take a device's internet until it is resumed; it stays connected."""
        return self.privileged("clients", "pause", client, success="The device has no internet now.")

    def resume(self, client: str) -> Result:
        result = self.privileged("clients", "resume", client, success="The device has internet again.")
        if result.ok and "Its group " in result.stdout:
            result.message = "Resumed. The device still has no internet: its group is paused."
        elif result.ok and "still has downtime" in result.stdout:
            result.message = "Resumed. The device still has no internet in its downtime."
        elif result.ok and "screen time for today is used up" in result.stdout:
            result.message = "Resumed. Its screen time is used up, so it has no internet until midnight."
        return result

    def _group(self, action: str, name: str, *more: str, success: str) -> Result:
        return self.privileged("groups", action, "--", name, *more, success=success)

    def create_group(self, name: str) -> Result:
        return self._group("add", name, success=f"Created the group “{name}”.")

    def delete_group(self, name: str) -> Result:
        return self._group("remove", name, success=f"Deleted the group “{name}”.")

    def add_to_group(self, name: str, client: str) -> Result:
        return self._group("add", name, client, success=f"The device is in “{name}”.")

    def remove_from_group(self, name: str, client: str) -> Result:
        return self._group("remove", name, client, success=f"The device isn't in “{name}” any more.")

    def pause_group(self, name: str) -> Result:
        return self._group("pause", name, success="The group's devices have no internet now.")

    def resume_group(self, name: str) -> Result:
        return self._group("resume", name, success="The group isn't paused any more.")

    def group_screen_time(self, name: str, length: str) -> Result:
        """As screen_time, for each device of a group."""
        text = "Screen time removed." if length == "off" else "Screen time set."
        return self._watched(self._group("screentime", name, length, success=text))

    def group_downtime(self, name: str, times: str, days: str) -> Result:
        """As downtime, for the devices of a group."""
        text = "Downtime removed." if times == "off" else "Downtime set."
        return self._watched(self._group("downtime", name, times, *([days] if days else []), success=text))

    def block_group_sites(self, name: str, sites: Sequence[str]) -> Result:
        return self._group("block", name, *sites, success=SITES_BLOCKED)

    def unblock_group_site(self, name: str, site: str) -> Result:
        return self._group("unblock", name, site, success="Not blocked any more.")

    def block_sites(self, sites: Sequence[str], client: Optional[str]) -> Result:
        """Block sites or services for one device, or (None) everyone."""
        whose = ["--device", client] if client else []
        return self.privileged("sites", "block", *sites, *whose, success=SITES_BLOCKED)

    def unblock_site(self, site: str, client: Optional[str]) -> Result:
        """Stop blocking ``site``, or "all" of them."""
        whose = ["--device", client] if client else []
        return self.privileged("sites", "unblock", site, *whose, success="Not blocked any more.")

    def block_ads(self, on: bool) -> Result:
        text = "Ads are blocked." if on else "Ads aren't blocked any more."
        return self.privileged("sites", "ads", "on" if on else "off", success=text, timeout=AD_LIST_TIMEOUT)

    def update_ad_list(self) -> Result:
        return self.privileged("sites", "ads", "update", success="Ad list updated.", timeout=AD_LIST_TIMEOUT)

    def fix_address(self, client: str, fixed: bool) -> Result:
        """Always give a device the address it has now, or (not ``fixed``) any one, with no ports to it."""
        if fixed:
            return self.privileged("clients", "address", client, success="The device keeps its address.")
        return self.privileged("clients", "address", client, "off", success="Fixed address removed.")

    def forward(self, client: str, port: str, to_port: str, udp: bool) -> Result:
        """Lead this computer's ``port`` to the device's ``to_port``."""
        extra = ["--udp"] if udp else []
        result = self.privileged("clients", "forward", client, port, to_port, *extra, success="Port forwarded.")
        if result.ok and "A program on this computer uses port" in result.stderr:
            result.message = f"Port forwarded. A program here uses {port} too: others now reach the device instead."
        return result

    def unforward(self, outside: str) -> Result:
        """Stop forwarding ``outside`` ("8080/tcp")."""
        port, _, protocol = outside.partition("/")
        extra = ["--udp"] if protocol == "udp" else []
        return self.privileged("clients", "unforward", port, *extra, success="The port isn't forwarded any more.")

    def screen_time(self, client: str, length: str) -> Result:
        """How long a device has internet each day ("120m"; "off": no limit)."""
        success = "Screen time removed." if length == "off" else "Screen time set."
        result = self.privileged("clients", "screentime", client, length, success=success)
        return result if length == "off" else self._watched(result)

    def downtime(self, client: str, times: str, days: str) -> Result:
        """A device has no internet at ``times`` ("21:00-07:00"; "off": it always has it) on ``days``."""
        if times == "off":
            return self.privileged("clients", "downtime", client, "off", success="Downtime removed.")
        args = ("clients", "downtime", client, times, "--days", days)
        return self._watched(self.privileged(*args, success="Downtime set."))

    def guest(self, client: str, length: str) -> Result:
        """Let a device stay for ``length`` ("3h"), then have it blocked; "off" calls that off."""
        success = "Guest pass called off. The device can stay." if length == "off" else "Guest pass given."
        result = self._watched(self.privileged("clients", "guest", client, length, success=success))
        if result.ok and "had no guest pass" in result.stdout:  # it ended meanwhile
            result.message = "The guest pass has already ended. If the device is blocked, unblock it."
        return result

    def rename(self, mac: str, name: str) -> Result:
        """Name a device; an empty ``name`` forgets its name."""
        # "--": a name may start with "-" and must not be read as an option.
        return self.privileged("clients", "name", "--", mac, *([name] if name else []), success="Device renamed.")

    def set_schedule(self, window: str, days: str) -> Result:
        """Start and stop the hotspot at the times of ``window`` ("08:00-23:00") on ``days``."""
        return self.privileged(
            "schedule", window, "--days", days, success="Schedule set. It applies from now.", timeout=SCHEDULE_TIMEOUT
        )

    def remove_schedule(self) -> Result:
        return self.privileged("schedule", "off", success="Schedule removed.", timeout=SCHEDULE_TIMEOUT)

    def set_no_password(self, on: bool) -> Result:
        """For this user: polkit tells twinfi whose password it was, or who asked."""
        text = "Everyday actions don't ask for the password." if on else "Every action asks for the password again."
        return self.privileged("no-password", "on" if on else "off", success=text)

    def set_autostart(self, enabled: bool) -> Result:
        if enabled:
            return self.privileged("enable", success="The hotspot will start automatically.")
        return self.privileged("disable", success="Automatic start turned off.")
