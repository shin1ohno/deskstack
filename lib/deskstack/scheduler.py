"""The one timer that runs the loops: a systemd user timer on Linux, a launchd agent on a Mac.

    DESKSTACK_HOME/schedule.json    the PC that holds the timer, and when it was registered
    DESKSTACK_HOME/heartbeat.json   when a run that the timer started last succeeded

The timer calls `deskstack setup tick` every ten minutes, and that command calls `deskstack loops run`. The
times of the loops are in config/loops.json, so a new loop needs no new timer.

A timer starts without the PATH of a login shell. The unit therefore names python and deskstack by their
absolute paths, and its PATH begins with the folder of `claude`. Registering again writes the same files again,
so there is never a second timer, and a program that moved is found again.

setup_flow.register is the only caller: it holds the approval gate (GT16).
"""

from __future__ import annotations

import json
import os
import platform
import plistlib
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from deskstack import clock, outbound, store
from deskstack.contracts import REPO_ROOT
from deskstack.loops import schedule

UNIT = "deskstack-loops"
MINUTES = 10
SILENCE = timedelta(minutes=30)
CLAUDE_FOLDERS = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin")
SYSTEM_FOLDERS = ("/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")


def _call(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)


def _checked(*args: str) -> str:
    done = _call(*args)
    if done.returncode:
        raise OSError(f"{' '.join(args)} exited {done.returncode}: {done.stderr.strip()}")
    return done.stdout


def _replace(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_bytes(data)
    os.chmod(temp, 0o600)
    os.replace(temp, path)


# --------------------------------------------------------------------------
# What the timer starts


def _claude() -> str:
    folders = [os.environ.get("PATH", ""), *(os.path.expanduser(folder) for folder in CLAUDE_FOLDERS)]
    found = shutil.which("claude", path=os.pathsep.join(folders))
    if not found:
        raise ValueError("claude が見つからないので登録しません。claude のあるフォルダを PATH に足して、もう一度実行してください")
    return os.path.abspath(found)  # a link stays a link: an update moves the file behind it


def _command() -> list[str]:
    return [sys.executable, str(REPO_ROOT / "bin" / "deskstack"), "setup", "tick"]


def _environment() -> dict[str, str]:
    folders = [os.path.dirname(_claude()), os.path.dirname(sys.executable), *SYSTEM_FOLDERS]
    env = {"PATH": os.pathsep.join(dict.fromkeys(folders)), "DESKSTACK_HOME": str(store.home().absolute())}
    if os.environ.get("CLAUDE_CONFIG_DIR"):  # the login of claude lies there
        env["CLAUDE_CONFIG_DIR"] = os.environ["CLAUDE_CONFIG_DIR"]
    return env


# --------------------------------------------------------------------------
# Linux


class Systemd:
    def __init__(self, unit: str):
        folder = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"
        self.timer, self.service = folder / f"{unit}.timer", folder / f"{unit}.service"

    @staticmethod
    def _quote(value: str) -> str:
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'

    def install(self, command: list[str], env: dict[str, str]) -> dict:
        start = " ".join(self._quote(word).replace("$", "$$") for word in command)
        variables = " ".join(self._quote(f"{name}={value}") for name, value in env.items())
        _replace(self.service, f"[Unit]\nDescription=deskstack: run the loops that are due\n\n"
                               f"[Service]\nType=oneshot\nEnvironment={variables}\nExecStart={start}\n".encode())
        _replace(self.timer, f"[Unit]\nDescription=deskstack: look for loops that are due\n\n"
                             f"[Timer]\nOnCalendar=*:0/{MINUTES}\nPersistent=true\n\n"
                             f"[Install]\nWantedBy=timers.target\n".encode())
        _checked("systemctl", "--user", "daemon-reload")
        _checked("systemctl", "--user", "enable", self.timer.name)
        _checked("systemctl", "--user", "restart", self.timer.name)  # `start` would keep the times of an older file
        following = _checked("systemctl", "--user", "show", "--property=NextElapseUSecRealtime", "--value",
                             self.timer.name).strip()
        if not following:
            raise OSError(f"{self.timer.name} has no next time")
        return {"next": following, "notes": self._notes()}

    @staticmethod
    def _notes() -> list[str]:
        if "Linger=yes" in _call("loginctl", "show-user", str(os.getuid()), "--property=Linger").stdout:
            return []
        return ["この PC はログアウトすると定期実行が止まります。止めたくなければ `loginctl enable-linger` を実行してください"]

    def remove(self) -> None:
        if self.timer.exists():
            _checked("systemctl", "--user", "disable", "--now", self.timer.name)
            _call("systemctl", "--user", "clean", "--what=state", self.timer.name)  # when it last ran
        self.timer.unlink(missing_ok=True)
        self.service.unlink(missing_ok=True)
        _checked("systemctl", "--user", "daemon-reload")


# --------------------------------------------------------------------------
# Mac


class Launchd:
    def __init__(self, unit: str):
        self.label, self.domain = unit, f"gui/{os.getuid()}"
        self.plist = Path.home() / "Library" / "LaunchAgents" / f"{unit}.plist"

    def _is_loaded(self) -> bool:
        return _call("launchctl", "print", f"{self.domain}/{self.label}").returncode == 0

    def install(self, command: list[str], env: dict[str, str]) -> dict:
        # launchd makes up for a StartCalendarInterval that passed during sleep, but not for a StartInterval.
        # RunAtLoad makes up for the time that the Mac was off.
        data = plistlib.dumps({
            "Label": self.label, "ProgramArguments": command, "EnvironmentVariables": env, "RunAtLoad": True,
            "StartCalendarInterval": [{"Minute": minute} for minute in range(0, 60, MINUTES)],
            "StandardErrorPath": str(store.home().absolute() / "timer.log")})
        loaded = self._is_loaded()
        if not loaded or not self.plist.exists() or self.plist.read_bytes() != data:
            _replace(self.plist, data)
            if loaded:
                _checked("launchctl", "bootout", f"{self.domain}/{self.label}")
            self._load()
        return {"next": None, "notes": []}

    def _load(self) -> None:
        _checked("launchctl", "enable", f"{self.domain}/{self.label}")
        for _ in range(9):  # the old agent may still be stopping
            if _call("launchctl", "bootstrap", self.domain, str(self.plist)).returncode == 0:
                return
            time.sleep(1)
        _checked("launchctl", "bootstrap", self.domain, str(self.plist))

    def remove(self) -> None:
        if self._is_loaded():
            _checked("launchctl", "bootout", f"{self.domain}/{self.label}")
        self.plist.unlink(missing_ok=True)


def _system(unit: str) -> Systemd | Launchd:
    kinds = {"linux": Systemd, "darwin": Launchd}
    if sys.platform not in kinds:
        raise ValueError(f"no timer for {sys.platform}; use Linux or a Mac")
    return kinds[sys.platform](unit)


# --------------------------------------------------------------------------
# The registration


def _path(name: str) -> Path:
    return store.home() / f"{name}.json"


def _save(name: str, **fields) -> None:
    """A moment, by the clock and by the time this PC was awake."""
    _replace(_path(name), json.dumps({"at": clock.stamp(), "awake": time.monotonic(), **fields}).encode())


def _load(name: str) -> dict | None:
    try:
        return json.loads(_path(name).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None


def _this_pc() -> str:
    """On a Mac the host name can change with the network. The local host name does not."""
    name = _call("scutil", "--get", "LocalHostName").stdout.strip() if sys.platform == "darwin" else ""
    return name or platform.node()


def _check_pc() -> str:
    """The name of this PC. Refused when another one holds the timer: each PC has a ledger of its own."""
    here, record = _this_pc(), _load("schedule")
    if record and record["pc"] != here:
        raise outbound.Refused("GT16", f"定期実行は {record['pc']} に登録済みです。動かす PC は1台だけです。代わりに、"
                                       f"{record['pc']} で `deskstack setup unregister` を実行してから、ここで登録してください。")
    return here


def register(unit: str = UNIT) -> dict:
    """Register the timer, or bring the registered one up to date."""
    here = _check_pc()
    result = _system(unit).install(_command(), _environment())
    _save("schedule", pc=here)
    return {"pc": here, "unit": unit, **result}


def unregister(unit: str = UNIT) -> dict:
    here = _check_pc()
    _system(unit).remove()
    for name in ("schedule", "heartbeat"):
        _path(name).unlink(missing_ok=True)
    return {"pc": here, "unit": unit, "registered": False}


# --------------------------------------------------------------------------
# Whether it still works


def beat() -> None:
    """A run that the timer started succeeded."""
    _save("heartbeat")


def silent_since(now: datetime) -> datetime | None:
    """When the timer last worked, if that is too long ago for one that runs. None in every other case.

    Only working hours count, and only the time that the PC was awake: a laptop that slept gets time to catch
    up. The time awake starts at zero with each start of the PC. Once it passes the value from before the start,
    the answer can come up to 30 minutes late, which does no harm.
    """
    record = _load("schedule")
    if record is None or not schedule.is_working_day(now.date()):
        return None
    start, end = schedule.WORKING_HOURS
    if not start <= now.time() < end:
        return None
    last = max(record, _load("heartbeat") or record, key=lambda moment: clock.parse(moment["at"]))
    at, awake = clock.parse(last["at"]), time.monotonic()
    if awake >= last["awake"]:
        awake -= last["awake"]
    return at if now - at > SILENCE and awake > SILENCE.total_seconds() else None
