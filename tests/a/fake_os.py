"""Stands in for the timers of the operating system, so that no test registers a real one."""

import os
import plistlib
import subprocess
import sys
from pathlib import Path
from unittest import mock

from deskstack import scheduler

FOLDERS = {"linux": ".config/systemd/user", "darwin": "Library/LaunchAgents"}


class FakeOS:
    """systemctl, loginctl, launchctl, scutil and ioreg, as far as a registration can see them."""

    def __init__(self, user, platform):
        self.user, self.folder, self.claude = user, user / FOLDERS[platform], user / ".local" / "bin" / "claude"
        self.pc, self.machine, self.linger = "pc-one", "machine-one", True
        self.active: dict[str, dict] = {}
        self.changes = 0

    def __call__(self, *args):
        done = subprocess.CompletedProcess(args, 0, "", "")
        name = Path(args[0]).name
        if name == "scutil":
            done.stdout = self.pc + "\n"
        elif name == "ioreg":
            done.stdout = f'    | "IOPlatformUUID" = "{self.machine}"\n'
        elif name == "loginctl":
            done.stdout = f"Linger={'yes' if self.linger else 'no'}\n"
        else:
            getattr(self, name)(done, [a for a in args[1:] if a != "--user"])
        return done

    def systemctl(self, done, words):
        verb, unit = words[0], words[-1]
        if verb == "show":
            done.stdout = "Tue 2027-01-12 10:10:00 JST\n" if unit in self.active else "\n"
            return
        self.changes += 1
        if verb in ("restart", "start") or "--now" in words and verb == "enable":
            self.active[unit] = "".join((self.folder / unit).with_suffix(end).read_text() for end in (".timer", ".service"))
        elif verb == "disable":
            self.active.pop(unit, None)

    def launchctl(self, done, words):
        verb, target = words[0], words[-1]
        label = Path(target).name
        if verb == "bootstrap":
            plist = plistlib.loads(Path(target).read_bytes())
            if plist["Label"] in self.active:  # launchd refuses a second one with this error
                done.returncode, done.stderr = 5, "Bootstrap failed: 5: Input/output error"
                return
            self.active[plist["Label"]] = plist
        elif verb == "bootout":
            done.returncode = 0 if self.active.pop(label, None) else 3
        elif verb == "print":
            done.returncode = 0 if label in self.active else 113
            return
        self.changes += 1


def replace_for(case, platform="linux"):
    """Give a HomeTestCase a home folder with a `claude` that notes its path and fails, and timers of its own."""
    user = Path(case.home) / "user 5% home"  # a path may hold a space and a percent sign
    system = FakeOS(user, platform)
    system.claude.parent.mkdir(parents=True)
    system.claude.write_text(f'#!/bin/sh\necho "$0" >> "{user}/started"\nexit 1\n')
    system.claude.chmod(0o755)
    for patch in (mock.patch.dict(os.environ, {"HOME": str(user), "PATH": "/usr/bin:/bin"}),
                  mock.patch.object(sys, "platform", platform),
                  mock.patch.object(scheduler, "_call", system),
                  mock.patch.object(scheduler, "MACHINE_ID", mock.Mock(read_text=lambda: system.machine + "\n"), create=True),
                  mock.patch.object(scheduler.platform, "node", lambda: system.pc)):
        patch.start()
        case.addCleanup(patch.stop)
    for name in ("XDG_CONFIG_HOME", "CLAUDE_CONFIG_DIR"):
        os.environ.pop(name, None)
    return system
