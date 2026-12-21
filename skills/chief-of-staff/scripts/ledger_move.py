#!/usr/bin/env python3
"""Move the ledger root from ~/.local/state/chief-of-staff to ~/.local/state/deskstack/ledger, and back (plan 4.4).

The two places are ledger_store.LEGACY_ROOT (the old one) and ledger_store.LEDGER_ROOT (the new one). A host goes
through these states; ledger_store.located_root() reads every one of them as the same ledger:

    legacy    the old place is the directory, the new one does not exist
    aliased   the old place is the directory, the new one is a link to it (the setup step creates the link)
    half      the new place is the directory, the old one does not exist (an --apply or --rollback that stopped)
    moved     the new place is the directory, the old one is a link to it

    --check     print the state and what keeps a move from running now; exit 0 when nothing does
    --apply     legacy, aliased or half -> moved: drop the link, rename the directory, link the old place to it
    --rollback  moved, half or legacy -> aliased: the same steps in reverse

A move needs no blocker: no task in state queued, starting or running; no process (other than this one) whose
argv or environment names either place, or whose working directory is in the ledger; and a client config that
names this ledger as its "ledger_root", because only then do the stores refuse to create a missing root
(ledger_store.RootMissing) while a place is briefly absent. --apply and --rollback take the ledger lock
(<root>/.lock), look for blockers again under it, and compare the sha256 of every task.json before and after.
Nothing is copied or rewritten: the directory keeps its inode, so the records keep their bytes. A run that stopped
part way is run again. It reads the state and does only the steps left.

Standard library only. Exit status: 0 done (or nothing to do), 1 blocked or refused, 2 a usage error.
"""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ledger_store  # noqa: E402

ACTIVE_STATES = ("queued", "starting", "running")
LOCK_WAIT_SECONDS = 30


class Refused(Exception):
    """The places are in a state no step leads out of, or a blocker keeps the move from running."""


def places():
    """(new, old): LEDGER_ROOT and LEGACY_ROOT, expanded, not resolved."""
    return Path(ledger_store.LEDGER_ROOT).expanduser(), Path(ledger_store.LEGACY_ROOT).expanduser()


def kind(path):
    """"absent", "dir" (a real directory) or "link"; Refused for anything else."""
    if path.is_symlink():
        return "link"
    if not os.path.lexists(path):
        return "absent"
    if path.is_dir():
        return "dir"
    raise Refused(f"{path} is neither a directory nor a link")


def state():
    """The state of the two places, and the real directory holding the ledger."""
    new, old = places()
    shape = (kind(new), kind(old))
    links_to = {"new": new.resolve() == old.resolve(), "old": old.resolve() == new.resolve()}
    if shape == ("absent", "dir"):
        return "legacy", old
    if shape == ("link", "dir") and links_to["new"]:
        return "aliased", old
    if shape == ("dir", "absent"):
        return "half", new
    if shape == ("dir", "link") and links_to["old"]:
        return "moved", new
    if shape == ("dir", "dir"):
        raise Refused(f"two ledgers: {new} and {old} are both directories; nothing moves until one is gone")
    raise Refused(f"no step leads from this state: {new} is {shape[0]}, {old} is {shape[1]}"
                  + (" (a link that does not lead to the other place)" if "link" in shape else ""))


def path_pattern(paths):
    """A regex for any of paths as a whole path or a path prefix inside a longer string (an argv word such as
    COS_STATE_DIR=<path> or --task-dir <path>/<task>), but not a longer name (chief-of-staff-v2)."""
    words = sorted({str(path) for path in paths}, key=len, reverse=True)
    return re.compile("(?:" + "|".join(map(re.escape, words)) + r")(?=$|[/\s'\":;,=)])")


def process_blockers(real, proc="/proc"):
    """The processes other than this one that name a place in argv or environment, or work inside the ledger."""
    new, old = places()
    named = path_pattern([real, new, old, ledger_store.LEDGER_ROOT, ledger_store.LEGACY_ROOT])
    inside = {str(real), str(new), str(old)}
    found = {"argv": [], "environ": [], "cwd": []}
    for entry in os.scandir(proc):
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        pid = int(entry.name)
        for what in ("argv", "environ"):
            try:
                raw = Path(entry.path, "cmdline" if what == "argv" else "environ").read_bytes()
            except OSError:   # another user's process, or one that has exited
                continue
            if any(named.search(word) for word in raw.decode("utf-8", "replace").split("\0")):
                found[what].append(pid)
        try:
            cwd = os.readlink(Path(entry.path, "cwd"))
        except OSError:
            continue
        if any(cwd == place or cwd.startswith(place + "/") for place in inside):
            found["cwd"].append(pid)
    return found


def blockers(real, client_config=None):
    """Everything that keeps a move from running now (empty lists and None when nothing does)."""
    found = process_blockers(real)
    store = ledger_store.open(real, client_config=client_config)
    found["tasks"] = sorted(task["id"] for task in store.iter_tasks(skip_unreadable=True, ordered=False)
                            if task.get("state") in ACTIVE_STATES)
    found["client_config"] = config_problem(real, client_config)
    return found


def config_problem(real, client_config=None):
    """Why the client config does not keep the stores from creating a root during the move; None when it does: it
    names a "ledger_root" that is this ledger."""
    path = Path(client_config) if client_config is not None else ledger_store.client_config_path()
    config = ledger_store.read_client_config(path) or {}
    if not config.get("ledger_root"):
        return f"the client config {path} names no ledger_root, so a store could create a root while a place is absent"
    if ledger_store.ledger_root_of(config) != real.resolve():
        return f"the client config's ledger_root {config['ledger_root']} is not this ledger ({real})"
    return None


def blocked(found):
    return any(found[key] for key in ("argv", "environ", "cwd", "tasks", "client_config"))


def refuse_blocked(real, client_config=None):
    found = blockers(real, client_config)
    if blocked(found):
        raise Refused("blocked: " + json.dumps(found, sort_keys=True))


def task_hashes(real):
    """{task id: sha256 of its task.json} under the real ledger directory."""
    hashes = {}
    for name in ledger_store.task_dir_names(real):
        hashes[name] = hashlib.sha256((real / name / "task.json").read_bytes()).hexdigest()
    return hashes


@contextlib.contextmanager
def ledger_lock(real, seconds=LOCK_WAIT_SECONDS):
    """The exclusive ledger lock (<real>/.lock, the one FileStore.lock takes), waited for up to seconds."""
    descriptor = os.open(real / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        deadline = time.monotonic() + seconds
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Refused(f"the ledger lock {real}/.lock stayed busy for {seconds} seconds") from None
                time.sleep(0.2)
        yield
    finally:
        os.close(descriptor)


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def make_parent(path):
    """path's directory, created 0700 when missing (~/.local/state/deskstack on a host that has none yet)."""
    if not path.parent.exists():
        path.parent.mkdir(mode=0o700)


def link(place, target):
    """place becomes a relative link to target (both absolute, unresolved)."""
    make_parent(place)
    os.symlink(os.path.relpath(target, place.parent), place)
    sync_directory(place.parent)


def rename(source, destination):
    make_parent(destination)
    os.rename(source, destination)
    sync_directory(source.parent)
    sync_directory(destination.parent)


def steps_for(direction, current):
    """The steps left from current toward direction's end state, as (verb, *paths) tuples."""
    new, old = places()
    if direction == "apply":
        return {"legacy": [("rename", old, new), ("link", old, new)],
                "aliased": [("unlink", new), ("rename", old, new), ("link", old, new)],
                "half": [("link", old, new)],
                "moved": []}[current]
    return {"moved": [("unlink", old), ("rename", new, old), ("link", new, old)],
            "half": [("rename", new, old), ("link", new, old)],
            "legacy": [("link", new, old)],
            "aliased": []}[current]


def run(direction, client_config=None):
    """--apply or --rollback; the summary printed as JSON."""
    current, real = state()
    steps = steps_for(direction, current)
    summary = {"direction": direction, "state_before": current, "steps": [], "root": None}
    if not steps:
        summary.update(state_after=current, root=str(real), task_records=len(task_hashes(real)))
        return summary
    refuse_blocked(real, client_config)   # before the lock too: a blocked run leaves no trace, not even .lock
    with ledger_lock(real):
        if state() != (current, real):
            raise Refused("the places changed while waiting for the ledger lock; run again")
        refuse_blocked(real, client_config)
        before = task_hashes(real)
        for verb, *paths in steps:
            if verb == "unlink":
                os.unlink(paths[0])
                sync_directory(paths[0].parent)
            elif verb == "rename":
                rename(*paths)
                real = paths[1]
            else:
                link(*paths)
            summary["steps"].append(" ".join([verb, *map(str, paths)]))
        after = task_hashes(real)
    if after != before:
        raise Refused(f"task.json hashes differ after the move ({len(before)} before, {len(after)} after); "
                      "the places are left as they are now")
    summary.update(state_after=state()[0], root=str(real), task_records=len(after))
    return summary


def check(client_config=None):
    current, real = state()
    found = blockers(real, client_config)
    return {"state": current, "root": str(real), "blockers": found, "ready": not blocked(found),
            "counts": {key: len(found[key]) for key in ("argv", "environ", "cwd", "tasks")}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true", help="print the state and the blockers")
    action.add_argument("--apply", action="store_true", help="move the ledger to the new place")
    action.add_argument("--rollback", action="store_true", help="move it back to the old place")
    parser.add_argument("--client-config", help="the client config (default $COS_LEDGER_CONFIG, then "
                        "~/.config/cos-ledger/config.json)")
    args = parser.parse_args(argv)
    try:
        if args.check:
            result = check(args.client_config)
            print(json.dumps(result, indent=1, sort_keys=True))
            return 0 if result["ready"] else 1
        print(json.dumps(run("apply" if args.apply else "rollback", args.client_config), indent=1, sort_keys=True))
        return 0
    except (Refused, ledger_store.ConfigError, OSError) as error:
        print("ledger_move.py: refused: " + " ".join(str(error).split()), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
