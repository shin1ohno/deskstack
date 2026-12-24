"""Who may run a loop, and until when (contracts/schemas/run.schema.json).

    runs/lock, runs/counter      the number of the newest run of any loop
    runs/<loop>/lock             held for one check and the write it allows, never for a whole run
    runs/<loop>/<number>.json    one run; the highest number is the current one
    runs/<loop>/<number>.hand    an empty mark: the owner started that run, not the timer
    runs/<loop>/timetable.json   since when the loop is on the timetable, and whether it is off
    sessions/<number>.json       the session with the owner that a run was started for (`held_by`)

Gate GT27: a command that writes for a loop does so inside `writing`. It holds the lock of the loop,
and a command that carries a run number (DESKSTACK_RUN) goes on only while that run is the current one.
A run that was replaced, ended or is past its deadline can therefore change nothing any more, and a new
run cannot start in the middle of a write.
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from deskstack import clock, contracts, store

KEEP = 20  # run files kept per loop, besides the last success
MAX_REASON = 200  # run.schema.json reason


class Refused(Exception):
    """GT27: this run may not start or may not write."""

    gate = "GT27"
    exit_code = 3


@dataclass(frozen=True)
class Member:
    """A loop on the timetable. `since` is None until `loops run` first saw it."""
    since: datetime | None
    off: bool


# --------------------------------------------------------------------------
# Files


def _folder(*parts: str) -> Path:
    path = store.home()
    for part in ("runs", *parts):
        path = path / part
        path.mkdir(mode=0o700, exist_ok=True)
    return path


@contextmanager
def _locked(folder: Path, wait: float | None = None):
    """Hold the lock of a folder. Raises Refused when it is not free within `wait` seconds; None waits for ever."""
    fd = os.open(folder / "lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        if wait is None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        else:
            deadline = time.monotonic() + wait
            while not _try_lock(fd):
                if time.monotonic() >= deadline:
                    raise Refused(f"another write of {folder.name} is not done after {wait:g} seconds; try again")
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def _try_lock(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _write(path: Path, text: str) -> None:
    """Replace a file in one step, also across a power cut. Callers hold a lock, so one temporary name is enough."""
    temp = path.with_suffix(".tmp")
    temp.unlink(missing_ok=True)
    with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "w") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)
    folder = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


def _numbers(folder: Path) -> list[int]:
    return sorted((int(p.stem) for p in folder.glob("*.json") if p.stem.isdecimal()), reverse=True)


def _read(folder: Path, number: int) -> dict:
    """One run. A file that cannot be read counts as an expired run.

    A write replaces the whole file, so only a crash of the machine leaves such a file, and no process of
    that run is left. Its number stays used, and the loop goes on.
    """
    path = folder / f"{number}.json"
    try:
        run = json.loads(path.read_text(encoding="utf-8"))
        if not contracts.validate(run, contracts.load_schema("run")):
            return run
    except ValueError:
        pass
    written = clock.stamp(datetime.fromtimestamp(path.stat().st_mtime, clock.now().tzinfo))
    return {"v": 1, "loop": folder.name, "run": number, "started_at": written, "expires_at": written,
            "state": "expired"}


def _save(folder: Path, run: dict) -> dict:
    errors = contracts.validate(run, contracts.load_schema("run"))
    if errors:
        raise contracts.SchemaError(errors)
    _write(folder / f"{run['run']}.json", json.dumps(run) + "\n")
    return run


def _current(folder: Path) -> dict | None:
    numbers = _numbers(folder)
    return _read(folder, numbers[0]) if numbers else None


def _next_number() -> int:
    root = _folder()
    with _locked(root):
        counter = root / "counter"
        text = counter.read_text(errors="replace").strip() if counter.exists() else ""
        used = [int(text)] if text.isascii() and text.isdecimal() else []
        used += [n for folder in root.iterdir() if folder.is_dir() for n in _numbers(folder)[:1]]
        number = max(used, default=0) + 1
        _write(counter, f"{number}\n")
    return number


# --------------------------------------------------------------------------
# Runs


def live(run: dict | None, now: datetime) -> bool:
    return run is not None and run["state"] == "running" and now < clock.parse(run["expires_at"])


def runs(loop: str) -> list[dict]:
    """The runs that are still on file, newest first."""
    folder, found = _folder(loop), []
    for number in _numbers(folder):
        try:
            found.append(_read(folder, number))
        except FileNotFoundError:
            continue  # cleared by a run that started meanwhile
    return found


def by_hand(loop: str) -> set[int]:
    """The numbers of the runs on file that the owner started."""
    return {int(p.stem) for p in _folder(loop).glob("*.hand")}


def acquire(loop: str, minutes: int, wanted: Callable[[], bool] = lambda: True,
            session: str | None = None, hand: bool = False) -> dict | None:
    """Start a run. Refused while another one is live. None when `wanted`, asked under the lock, says no.

    `session` is the id of the session with the owner that takes the turn. An unattended run has none.
    `hand` says that the owner started an unattended run. A run with a session is always by hand.
    """
    folder = _folder(loop)
    with _locked(folder):
        now, current = clock.now(), _current(folder)
        if live(current, now):
            raise Refused(f"run {current['run']} of {loop} is in progress until {current['expires_at']}")
        if not wanted():
            return None
        if current and current["state"] == "running":
            _save(folder, {**current, "state": "expired"})
        number = _next_number()
        if session is not None:
            # Before the run: a kill in between leaves a binding of a number that nobody uses again, and
            # never a run whose session is not known.
            _bind(number, session)
        if hand or session is not None:
            _write(folder / f"{number}.hand", "")  # before the run too, so a kill never makes it a run of the timer
        run = _save(folder, {"v": 1, "loop": loop, "run": number, "started_at": clock.stamp(now),
                             "expires_at": clock.stamp(now + timedelta(minutes=minutes)), "state": "running"})
        _clear(folder)
    return run


def _clear(folder: Path) -> None:
    numbers = _numbers(folder)
    for number in numbers[1:]:
        _binding(number).unlink(missing_ok=True)
    success = next((n for n in numbers if _read(folder, n)["state"] == "succeeded"), None)
    for number in numbers[KEEP:]:
        if number != success:
            (folder / f"{number}.json").unlink()
    for mark in folder.glob("*.hand"):  # also one whose run was never saved
        if not mark.with_suffix(".json").exists():
            mark.unlink()


def _end(folder: Path, run: dict, state: str, reason: str | None = None) -> dict:
    """End a run once. A run that already ended keeps its result. `reason` is kept with a failure."""
    if run["state"] != "running":
        return run
    if state == "succeeded" and not live(run, clock.now()):
        state = "failed"
    why = {"reason": reason[:MAX_REASON]} if reason and state == "failed" else {}
    return _save(folder, {**run, "state": state, **why})


def finish(loop: str, number: int, state: str, reason: str | None = None) -> dict:
    """End a run and return it as it now stands. A run that had already ended keeps its result.

    `reason` is the reason code of a failure (docs/loop-l1.md), never text from a source.
    """
    folder = _folder(loop)
    with _locked(folder):
        try:
            run = _read(folder, number)
        except FileNotFoundError:
            raise Refused(f"there is no run {number} of {loop}") from None
        return _end(folder, run, state, reason)


# --------------------------------------------------------------------------
# The session of a run


def _binding(number: int) -> Path:
    return store.home() / "sessions" / f"{number}.json"


def _bind(number: int, session: str) -> None:
    path = _binding(number)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    _write(path, json.dumps({"session": session}) + "\n")


def _session_of(number: int) -> str | None:
    """The session of a run, None for a run without one. ValueError when the binding cannot be read."""
    try:
        doc = json.loads(_binding(number).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(type(exc).__name__) from None
    session = doc.get("session") if isinstance(doc, dict) else None
    if not isinstance(session, str):
        raise ValueError("no session")
    return session


def held_by(session: str) -> tuple[int | None, bool]:
    """(the run that this session holds, whether it may hold one that cannot be told).

    A session holds its run until the run is ended or a newer one replaces it, also past the deadline: the
    model goes on with the procedure then, and does not know that its writes are refused. A binding that
    cannot be read leaves every session in doubt, but only until the deadline of its run.
    """
    unsure = False
    for folder in (store.home() / "runs").glob("*/"):
        number = next(iter(_numbers(folder)), None)
        if number is None:
            continue
        try:
            run = _read(folder, number)
        except FileNotFoundError:
            continue  # cleared by a newer run, which this session did not start: it is here
        try:
            holder = _session_of(number)
        except ValueError:
            unsure = unsure or live(run, clock.now())
            continue
        # The newest run is `expired` only when its file cannot be read, or after a crash before the next run.
        if holder == session and run["state"] in ("running", "expired"):
            return number, False
    return None, unsure


class Held:
    """An open write. `run` is the number it was made with, or None."""

    def __init__(self, folder: Path | None, current: dict | None):
        self._folder, self._current = folder, current
        self.run = current["run"] if current else None

    def succeed(self) -> None:
        """This write was the last step of the run."""
        if self._current:
            self._current = _end(self._folder, self._current, "succeeded")


def _loop_of(number: int) -> str | None:
    root = _folder()
    return next((f.name for f in sorted(root.iterdir()) if f.is_dir() and number in _numbers(f)[:1]), None)


def _own(folder: Path, named: str) -> dict:
    """The current run of a loop, for a command that carries the number `named`. Callers hold the lock."""
    current = _current(folder)
    if current is None or str(current["run"]) != named or not live(current, clock.now()):
        raise Refused(f"run {named!r} is not the current run of {folder.name}, has ended or is past its deadline; "
                      f"start a new one with: deskstack loops begin {folder.name}")
    return current


@contextmanager
def writing(loop: str | None, step: bool = True, wait: float | None = None):
    """Hold the turn of `loop` for one write. Raises Refused before the write when the run lost its turn.

    Without DESKSTACK_RUN the write is somebody's direct command. A step of the loop then waits until no
    run is live. `step=False` is for what the owner decides, which a run in progress must not block.
    `loop` is None for a command that belongs to no single loop. `wait` bounds the wait for the lock in
    seconds, and only that: a write that has begun is never cut off.
    """
    named = os.environ.get("DESKSTACK_RUN")
    if not named:
        if loop is None:
            yield Held(None, None)
            return
        folder = _folder(loop)
        with _locked(folder, wait):
            current = _current(folder)
            if step and live(current, clock.now()):
                raise Refused(f"run {current['run']} of {loop} is in progress until {current['expires_at']}; "
                              "try again after it, or set DESKSTACK_RUN if this is that run")
            yield Held(None, None)
        return
    number = int(named) if named.isascii() and named.isdecimal() else 0
    owner = loop or _loop_of(number)
    if owner is None:
        raise Refused(f"run {named!r} is not a current run; start a new one with: deskstack loops begin <loop>")
    folder = _folder(owner)
    with _locked(folder, wait):
        yield Held(folder, _own(folder, named))


# --------------------------------------------------------------------------
# The timetable


def _member(folder: Path) -> Member:
    try:
        doc = json.loads((folder / "timetable.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Member(None, False)
    except ValueError:  # it may have said that the loop is off, so nobody but the owner replaces it
        raise ValueError(f"the timetable of {folder.name} cannot be read; "
                         f"set it again with: deskstack loops on|off {folder.name}") from None
    return Member(clock.parse(doc["since"]), doc["off"])


def _set_member(folder: Path, off: bool) -> None:
    _write(folder / "timetable.json", json.dumps({"since": clock.stamp(), "off": off}) + "\n")


def member(loop: str) -> Member:
    return _member(_folder(loop))


def join(loop: str) -> None:
    """Put a loop on the timetable from now on, unless it is there or was switched off."""
    folder = _folder(loop)
    with _locked(folder):
        if _member(folder).since is None:
            _set_member(folder, off=False)


def switch(loop: str, off: bool) -> None:
    """Take a loop off the timetable and end its run, or put it back from now on.

    The owner's own command carries no run number and always works. With DESKSTACK_RUN set, only the
    current run of this loop may do it.
    """
    folder, named = _folder(loop), os.environ.get("DESKSTACK_RUN")
    with _locked(folder):
        current = _own(folder, named) if named else _current(folder)
        if off and current:
            _end(folder, current, "failed")
        _set_member(folder, off)
