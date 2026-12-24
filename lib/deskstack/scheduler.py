"""The one timer that runs the loops: a systemd user timer on Linux, a launchd agent on a Mac.

    DESKSTACK_HOME/schedule.json    the PC that holds the timer, the program it starts, and when it was registered
    DESKSTACK_HOME/heartbeat.json   when a tick of the timer last found every loop in order
    DESKSTACK_HOME/tick.json        when the timer last finished a tick, also one that found a failing loop

The timer calls `deskstack setup tick` every ten minutes, and that command calls `deskstack loops run`. The
times of the loops are in config/loops.json, so a new loop needs no new timer.

A timer starts without the PATH of a login shell. The unit therefore names python and deskstack by their
absolute paths, and its PATH begins with the folder of `claude`. Registering again writes the same files again,
so this PC never has a second timer, and a program that moved is found again. A timer that belongs to another
DESKSTACK_HOME is left alone. Each PC has a DESKSTACK_HOME of its own, so a timer on another PC cannot be seen
from here; only the owner knows. schedule.json tells PCs apart when they share or inherited one DESKSTACK_HOME.

setup_flow.register is the only caller of `register`: it holds the approval gate (GT16).
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import plistlib
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from deskstack import clock, envprobe, outbound, store
from deskstack.contracts import REPO_ROOT
from deskstack.loops import l1, lease, schedule

UNIT = "deskstack-loops"
MINUTES = 10
SILENCE = timedelta(minutes=30)
CLAUDE_FOLDERS = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin")
MACHINE_ID = Path("/etc/machine-id")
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


def _program() -> str:
    return str(REPO_ROOT / "bin" / "deskstack")


def _command() -> list[str]:
    return [sys.executable, _program(), "setup", "tick"]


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

    def home(self) -> str | None:
        """The DESKSTACK_HOME of the installed timer, "" when it names none, None when there is no timer."""
        if not self.service.exists():
            return None
        found = re.search(r'"DESKSTACK_HOME=((?:[^"\\]|\\.)*)"', self.service.read_text(encoding="utf-8"))
        return re.sub(r"\\(.)", r"\1", found.group(1)).replace("%%", "%") if found else ""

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

    def home(self) -> str | None:
        """The DESKSTACK_HOME of the installed timer, "" when it names none, None when there is no timer."""
        if not self.plist.exists():
            return None
        return plistlib.loads(self.plist.read_bytes()).get("EnvironmentVariables", {}).get("DESKSTACK_HOME", "")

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


def _awake() -> float:
    """Seconds that this PC was awake since it started, the same in every process.

    On a Mac, CLOCK_MONOTONIC goes on during sleep, and before Python 3.10 time.monotonic starts at zero in
    each process. On Linux, CLOCK_MONOTONIC stops during sleep.
    """
    return time.clock_gettime(getattr(time, "CLOCK_UPTIME_RAW", time.CLOCK_MONOTONIC))


def _save(name: str, **fields) -> None:
    """A moment, by the clock and by the time this PC was awake."""
    _replace(_path(name), json.dumps({"at": clock.stamp(), "awake": _awake(), **fields}).encode())


def _load(name: str) -> dict | None:
    try:
        return json.loads(_path(name).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None


def _pc_name() -> str:
    name = _call("scutil", "--get", "LocalHostName").stdout.strip() if sys.platform == "darwin" else ""
    return name or platform.node()


def _machine() -> str:
    """A mark of this PC that stays when its name changes."""
    if sys.platform == "darwin":
        found = re.search(r'"IOPlatformUUID" = "([^"]+)"', _call("ioreg", "-rd1", "-c", "IOPlatformExpertDevice").stdout)
        number = found.group(1) if found else ""
    else:
        number = MACHINE_ID.read_text().strip()
    if not number:
        raise OSError("this PC has no machine id")
    return hashlib.sha256(f"deskstack:{number}".encode()).hexdigest()[:16]


def _check(system: Systemd | Launchd, take_over: bool = False) -> None:
    """Refuse to touch the timer of another DESKSTACK_HOME, or one that another PC registered in this one."""
    home, installed = str(store.home().absolute()), system.home()
    if installed is not None and os.path.realpath(installed) != os.path.realpath(home):
        raise outbound.Refused("GT16", f"この PC の定期実行は、別の DESKSTACK_HOME（{installed or '不明'}）のものです。代わりに、"
                                       "その DESKSTACK_HOME を指定して `deskstack setup unregister` を実行してください。")
    record = _load("schedule")
    if record and record["machine"] != _machine() and not take_over:
        raise outbound.Refused("GT16", f"定期実行は {record['pc']} に登録済みです。動かす PC は1台だけです。代わりに、"
                                       f"{record['pc']} で `deskstack setup unregister` を実行してください。その PC がもうなければ、"
                                       "ここで `deskstack setup register --take-over` を実行してください。")


def register(unit: str = UNIT, take_over: bool = False) -> dict:
    """Register the timer, or bring the registered one up to date."""
    system = _system(unit)
    _check(system, take_over)
    name, machine = _pc_name(), _machine()  # before the timer: without them no record could name it
    result = system.install(_command(), _environment())
    _save("schedule", pc=name, machine=machine, program=_program())
    return {"pc": name, "unit": unit, **result}


def unregister(unit: str = UNIT) -> dict:
    system = _system(unit)
    _check(system)
    if system.home() is not None:
        system.remove()
    for name in ("schedule", "heartbeat", "tick"):
        _path(name).unlink(missing_ok=True)
    return {"unit": unit, "registered": False}


# --------------------------------------------------------------------------
# Whether it still works


def _timetable(entry: dict) -> dict:
    """The times that `loops run` uses. Raises schedule.Unsupported."""
    if entry["loop"] == l1.LOOP:
        return l1.timetable(entry, envprobe.user_config().get("l1", {}))
    return schedule.timetable(entry)


def _failing(now: datetime) -> list[str]:
    """The approved loops whose newest run failed or was cut off, and that still need a run for their latest time."""
    approval = (envprobe.read() or {}).get("approval", {})
    names = []
    for entry in envprobe.loops_config()["loops"]:
        loop = entry["loop"]
        if not entry["implemented"] or not approval.get("approved_at") or loop not in approval["loops"]:
            continue
        try:
            member = lease.member(loop)
            if member.off or member.since is None:
                continue
            table = _timetable(entry)
        except (ValueError, schedule.Unsupported):  # `loops run` cannot use this loop either
            names.append(loop)
            continue
        runs = lease.runs(loop)
        if not runs or runs[0]["state"] == "succeeded" or lease.live(runs[0], now):
            continue
        if clock.parse(runs[0]["started_at"]) < member.since:
            continue
        succeeded = next((clock.parse(run["started_at"]) for run in runs if run["state"] == "succeeded"), None)
        if schedule.due(table, now, member.since, succeeded):
            names.append(loop)
    return names


def beat(succeeded: bool = True) -> None:
    """The timer finished a tick. `succeeded` is whether `loops run` did.

    A tick with nothing due proves nothing while a loop still has to succeed. A tick that failed although no
    loop is failing is not recorded at all, so that the owner hears of it.
    """
    failing = _failing(clock.now())
    if succeeded and not failing:
        _save("heartbeat")
    if succeeded or failing:
        _save("tick")


def silent_since(now: datetime, *names: str) -> datetime | None:
    """The newest of the named moments and the registration, if it is too long ago. None in every other case.

    Without names: when the timer last finished a tick.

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
    moments = [record, *filter(None, map(_load, names or ("heartbeat", "tick")))]
    last = max(moments, key=lambda moment: clock.parse(moment["at"]))
    at, awake = clock.parse(last["at"]), _awake()
    if awake >= last["awake"]:
        awake -= last["awake"]
    return at.astimezone(now.tzinfo) if now - at > SILENCE and awake > SILENCE.total_seconds() else None


def problem(now: datetime) -> dict | None:
    """What the owner should know about the timer: `title`, `next_action` and `since`. None while all is well.

    A plugin update installs deskstack in a new folder, and the timer goes on with the old one until it is gone.
    Only the owner knows which one is wanted, so this does not register anything.
    """
    record = _load("schedule")
    if record and record["program"] != _program():
        return {"title": "ループの定期実行が、今とは別の場所の deskstack を使っています", "since": record["at"],
                "next_action": "プラグインの更新なら deskstack setup register で切り替える"}
    since = silent_since(now)
    if since:
        return {"title": f"ループの定期実行が {since:%m/%d %H:%M} を最後に動いていません", "since": clock.stamp(since),
                "next_action": "deskstack setup register で登録し直す"}
    since, loops = silent_since(now, "heartbeat"), _failing(now)
    if since and loops:
        return {"title": f"ループ {'・'.join(loops)} が {since:%m/%d %H:%M} を最後に成功していません", "since": clock.stamp(since),
                "next_action": f"deskstack loops run {' '.join(loops)} で理由を見る"}
    return None
