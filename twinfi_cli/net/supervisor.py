"""Run hostapd/dnsmasq so something notices when they die.

* ``SystemdSupervisor`` launches each daemon as a transient unit
  (``systemd-run``): restarted on failure, logs in the journal, and outside
  the caller's login session, so logging out of the desktop that ran
  ``pkexec twinfi start`` doesn't kill it.
* ``PidfileSupervisor`` is the fallback for non-systemd systems: classic
  daemonisation with a pidfile, verified against /proc before signalling.
"""

from __future__ import annotations

import os
import re
import signal
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Union

from ..core import fsutil, shell


@dataclass
class Daemon:
    name: str  # also the executable's basename
    foreground: List[str]  # argv when a supervisor keeps it in the foreground
    background: List[str]  # argv that daemonises and writes ``pidfile``
    pidfile: Path
    instance: str = ""  # tells apart several of the same program
    conf: Optional[Path] = None  # its configuration, if it goes with it

    @property
    def unit(self) -> str:
        return f"twinfi-{self.name}{self.instance}.service"


class SystemdSupervisor:
    kind = "systemd"

    def start(self, d: Daemon) -> None:
        shell.run(["systemctl", "stop", d.unit])
        shell.run(["systemctl", "reset-failed", d.unit])
        shell.run(
            [
                "systemd-run",
                f"--unit={d.unit}",
                "--collect",
                "--quiet",
                f"--description=twinfi {d.name}",
                "-p",
                "Restart=on-failure",
                "-p",
                "RestartSec=2",
                # Give up after 5 failures a minute instead of restarting forever.
                "-p",
                "StartLimitIntervalSec=60",
                "-p",
                "StartLimitBurst=5",
                "--",
                *d.foreground,
            ]
        ).check(f"Starting {d.name}")

    def stop(self, d: Daemon) -> None:
        shell.run(["systemctl", "stop", d.unit], timeout=15)

    def reload(self, d: Daemon) -> bool:
        """Tell it to read its configuration again (SIGHUP); False if that can't reach it."""
        return shell.run(["systemctl", "kill", "--signal=HUP", d.unit]).ok

    def running(self, d: Daemon) -> bool:
        return shell.run(["systemctl", "is-active", "--quiet", d.unit]).ok

    def logs(self, d: Daemon) -> str:
        return shell.out(["journalctl", "-u", d.unit, "-n", "8", "--no-pager", "-o", "cat"])


def _pid_matches(pid: int, name: str) -> bool:
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    # Match the program, or the script run by an interpreter (argv[1]).
    return any(os.path.basename(a.decode(errors="replace")) == name for a in argv[:2] if a)


def _is_exiting(pid: int) -> bool:
    """Its command line goes first, what it had open only later; a zombie has nothing left."""
    try:
        if Path(f"/proc/{pid}/cmdline").read_bytes():
            return False
        status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return not re.search(r"^State:\s*[ZX]", status, re.MULTILINE)


class PidfileSupervisor:
    kind = "pidfile"

    def _pid(self, d: Daemon) -> Optional[int]:
        try:
            pid = int(d.pidfile.read_text().strip())
        except (OSError, ValueError):
            return None
        return pid if _pid_matches(pid, d.name) else None

    def start(self, d: Daemon) -> None:
        self.stop(d)
        shell.run(d.background, daemonizes=True).check(f"Starting {d.name}")

    def stop(self, d: Daemon) -> None:
        pid = self._pid(d)
        if pid is not None:
            try:
                os.kill(pid, signal.SIGTERM)
                for _ in range(150):
                    if not _pid_matches(pid, d.name) and not _is_exiting(pid):
                        break
                    time.sleep(0.02)
                else:
                    if _pid_matches(pid, d.name):
                        os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass  # it exited on its own between the check and the signal
        fsutil.remove(d.pidfile)

    def reload(self, d: Daemon) -> bool:
        """Tell it to read its configuration again (SIGHUP); False if that can't reach it."""
        pid = self._pid(d)
        if pid is None:
            return False
        try:
            os.kill(pid, signal.SIGHUP)
        except ProcessLookupError:
            return False  # it exited on its own
        return True

    def running(self, d: Daemon) -> bool:
        return self._pid(d) is not None

    def logs(self, d: Daemon) -> str:
        return ""


Supervisor = Union["SystemdSupervisor", "PidfileSupervisor"]


def get(kind: Optional[str] = None) -> Supervisor:
    """The supervisor named ``kind``, or the best available one."""
    kind = kind or os.environ.get("TWINFI_SUPERVISOR")
    if kind == "systemd":
        return SystemdSupervisor()
    if kind == "pidfile":
        return PidfileSupervisor()
    if Path("/run/systemd/system").is_dir() and shell.have("systemd-run"):
        return SystemdSupervisor()
    return PidfileSupervisor()


def stop_left_behind(d: Daemon) -> None:
    """Stop ``d`` however a start that died may have run it.

    With no state there's no record of which supervisor ran it: the one found
    now, and its pidfile (which names it only if it is still that program).
    """
    sup = get()
    sup.stop(d)
    if sup.kind != PidfileSupervisor.kind:
        PidfileSupervisor().stop(d)
