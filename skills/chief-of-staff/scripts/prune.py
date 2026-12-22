#!/usr/bin/env python3
"""Reclaim checkouts, caches and worker trees from terminal chief-of-staff tasks.

Removes git checkouts that hold no unsaved work, directories carrying a signed
CACHEDIR.TAG, and node_modules. A checkout with unsaved work stays until its
task has been terminal for --unsaved-after-days; then its tracked diff, its
untracked file list and a bundle of its unpushed refs are saved under
<task>/pruned/ and verified before it goes. Once a task has been quiet in a
terminal state for --trees-after-days, its worker trees (the task directory's
subdirectories other than its records, and its work root outside the ledger)
go too, whether or not a record names a file in them: a finished task's output
is not copied anywhere (owner decision, 2026-12-20). Task records, evidence
directories, pruned/ and the kept/ of earlier versions always stay. Anything
git cannot answer for is kept, with its repository; a .git that holds no git data
makes no checkout and goes with its tree. Dry-run unless --apply.

--blobs (ledger step M10) sweeps the local blob store instead: a blob that no task
record names (ledger_store.task_blob_shas: check and envelope sha256s, receive blob
records, blob:sha256 references), and on an item-store (SQLite) ledger no FILE# or
BLOB# item names, and that is older than --blob-grace-days goes. It
stops before removing anything when a task record cannot be read. Blob references
are never read as paths, so a task's prune leaves blobs alone. Without the ledger
client config's "blobs" option, or with the s3 store (whose expiry belongs to the
bucket's lifecycle rules), --blobs changes nothing.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import threading

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ledger_store  # noqa: E402
from tasks import TERMINAL, root_dir, work_base  # noqa: E402

DAY = 86400
REMOVABLE = ("delete", "save")
CACHEDIR_SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"
DIFF = ["diff", "--binary", "--no-ext-diff", "--no-textconv", "--ignore-submodules=dirty",
        "--src-prefix=a/", "--dst-prefix=b/"]
# Inherited repository-location variables would point every call at one repository.
GIT_ENV = {k: v for k, v in os.environ.items() if k not in {
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_CEILING_DIRECTORIES"}}
GIT_ENV["GIT_OPTIONAL_LOCKS"] = "0"
# Subdirectories of a task directory that hold its records, never worker trees.
# Nothing inside these is looked at: not even a checkout or a cache goes.
STAYS = re.compile(r"pruned|kept|(.*-)?evidence(-.*)?")
RECORD_DIR = re.compile(STAYS.pattern + r"|inbox|transcripts|placement-.*|plan.*|controller.*")
# A tree renamed for removal; one that a killed run left is renamed again by the next.
ASIDE = re.compile(r"(?:\.pruning-\d{8}T\d{6}Z-)+(.+)", re.DOTALL)
TREES_AFTER_DAYS = 7  # owner decision Q7: worker trees go seven days after the task ends


def git_result(repo, *args, out=None):
    """(stdout as text, "" when streamed to out, or None when git fails; the first line of
    what git said on failure, else None)."""
    try:
        proc = subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(repo), *args],
                              env=GIT_ENV, timeout=600,
                              stdout=out or subprocess.PIPE, stderr=subprocess.PIPE)
    except subprocess.TimeoutExpired:
        return None, "git %s: timed out" % (args[0] if args else "")
    except OSError as error:
        return None, "git %s: %s" % (args[0] if args else "", error)
    if proc.returncode:
        said = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        return None, (said[0].strip()[:500] if said else
                      "git %s: exit %d" % (args[0] if args else "", proc.returncode))
    return "" if out else proc.stdout.decode("utf-8", "replace"), None


def git(repo, *args, out=None):
    """Return stdout as text ("" when streamed to out), or None when git fails."""
    return git_result(repo, *args, out=out)[0]


def inside(child, parent):
    child, parent = str(child), str(parent)
    return child == parent or child.startswith(parent.rstrip("/") + "/")


def live_cwds():
    """Working directories of this user's processes, or None when unreadable."""
    if Path("/proc").is_dir():
        cwds = set()
        for pid in os.listdir("/proc"):
            if pid.isdigit():
                try:
                    cwds.add(Path(os.readlink(f"/proc/{pid}/cwd").removesuffix(" (deleted)")))
                except OSError:
                    pass
        return cwds
    try:
        proc = subprocess.run(["lsof", "-w", "-d", "cwd", "-Fn"], capture_output=True,
                              text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None
    cwds = {Path(line[1:]) for line in proc.stdout.splitlines() if line.startswith("n/")}
    return cwds or None


def counts_subdirectories(root):
    """True when a directory's link count is 2 plus its subdirectories (ext4, xfs, tmpfs)."""
    try:
        with os.scandir(root) as entries:
            subdirs = sum(entry.is_dir(follow_symlinks=False) for entry in entries)
        return os.lstat(root).st_nlink == 2 + subdirs
    except OSError:
        return False


def borrowed_object_dirs(root):
    """Object directories other repositories under root depend on, with the reason.

    Two ways to depend on another repository's objects: objects/info/alternates
    (a `git clone --shared`), and a partial clone whose promisor remote is a local
    path, which fetches missing blobs from it on demand.

    The files that can say so are named */objects/info/alternates and *.git/config.
    A directory with no subdirectories (link count 2) can hold one only when it is
    named `info` or ends in `.git`, so every other leaf directory is pruned without
    being opened: the plain trees that fill the state root are never listed. The prune
    is used only where the link count means what it says (counts_subdirectories).
    """
    leaf = ["-o", "(", "-links", "2", "!", "-name", "info", "!", "-name", "*.git", ")"]
    for _ in range(2):  # a directory removed mid-walk fails find once
        proc = subprocess.run([
            "find", str(root),
            "(", "-name", "node_modules", "-o", "-path", "*/objects/pack",
            "-o", "-path", "*/objects/[0-9a-f][0-9a-f]",
            *(leaf if counts_subdirectories(root) else []), ")", "-type", "d", "-prune",
            "-o", "-type", "f", "(",
            "-path", "*/objects/info/alternates", "-o", "-path", "*.git/config",
            ")", "-print",
        ], capture_output=True, text=True)
        if proc.returncode == 0:
            break
    else:
        return None
    borrowed = {}
    for name in proc.stdout.splitlines():
        note_sharing(Path(name), borrowed)
    return borrowed


def note_sharing(path, borrowed):
    """Record what one config or alternates file lends from, into borrowed."""
    try:
        text = path.read_text(errors="replace")
    except (FileNotFoundError, NotADirectoryError):
        return
    if path.name == "alternates":
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                borrowed[(path.parent.parent / line).resolve()] = "alternates-source"
    elif path.name == "config" and ("promisor" in text.lower() or "partialclone" in text.lower()):
        for source in local_promisors(path):
            for objects in (source / ".git" / "objects", source / "objects"):
                borrowed.setdefault(objects.resolve(), "promisor-source")


def local_promisors(config):
    """Local-path promisor remotes named in one repository's config file."""
    listing = git(config.parent, "config", "-f", str(config), "--get-regexp",
                  r"^(remote\..*\.(promisor|url)|extensions\.partialclone)$")
    remotes, urls = set(), {}
    for line in (listing or "").splitlines():
        key, _, value = line.partition(" ")
        if key == "extensions.partialclone":
            remotes.add(value)
        elif key.endswith(".promisor") and value.lower() in ("true", "yes", "on", "1"):
            remotes.add(key[len("remote."):-len(".promisor")])
        elif key.endswith(".url"):
            urls[key[len("remote."):-len(".url")]] = value
    # git resolves a relative local URL from the work tree, or the git dir of a bare repository.
    base = config.parent.parent if config.parent.name == ".git" else config.parent
    for remote in remotes:
        url = urls.get(remote, "")
        if url.startswith("file://"):
            url = url[len("file://"):]
        elif "://" in url or re.match(r"^[^/]+:", url):
            continue  # network remote: the objects live elsewhere
        if url:
            yield (base / url).resolve()


def stamp(entry):
    try:
        at = datetime.fromisoformat(entry["at"])
    except (KeyError, TypeError, ValueError):
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def terminal_at(task):
    """When the task first entered a terminal state, from its history."""
    for entry in task.get("history") or []:
        if entry.get("state") in TERMINAL:
            return stamp(entry)
    return None


def quiet_since(task):
    """Start of the worker-tree clock: the later of the last entry into a terminal
    state and the last history entry, or None when either cannot be read."""
    entered, previous, last = None, None, None
    for entry in task.get("history") or []:
        at = stamp(entry)
        if at is None:
            return None
        last = at
        state = entry.get("state")
        if state is None:
            continue
        if state in TERMINAL and previous not in TERMINAL:
            entered = at
        elif state not in TERMINAL:
            entered = None
        previous = state
    if entered is None or task.get("state") not in TERMINAL:
        return None
    return max(entered, last)


def stays(path, task_dir):
    return path != task_dir and inside(path, task_dir) and bool(
        STAYS.fullmatch(path.relative_to(task_dir).parts[0]))


def protected(path, task_dir):
    """Paths that hold the task's own records and are never removed whole."""
    return (path == task_dir or stays(path, task_dir)
            or (path.parent == task_dir and path.name.startswith("attempt-")))


def signed_cache(directory):
    try:
        with (directory / "CACHEDIR.TAG").open("rb") as tag:
            signed = tag.read(len(CACHEDIR_SIGNATURE)) == CACHEDIR_SIGNATURE
    except OSError:
        return False
    return signed and not (directory / ".git").exists()


def task_areas(task_dir, task, root):
    """The task directory, then each recorded work area (<work base>/<task>) outside the ledger."""
    areas = [task_dir]
    for attempt in task.get("attempts") or []:
        value = (attempt.get("execution_context") or {}).get("work_root")
        if not isinstance(value, str):
            continue
        path = Path(value)
        if (not path.is_absolute() or path.name != str(attempt.get("number"))
                or path.parent.name != task_dir.name):
            continue
        area = path.parent
        # A work root inside the ledger (the COS_WORK_ROOT rollback) is a task subdirectory.
        if inside(area, root) or inside(root, area) or area in areas:
            continue
        if area.is_dir() and not area.is_symlink() and area.resolve() == area:
            areas.append(area)
    return areas


def scan(area, task_dir):
    """Repositories and caches in one area, or None when the walk was incomplete."""
    # Nothing under kept/ or pruned/ is ever a candidate, and kept/ can hold most of the files.
    own = ["(", "-path", str(task_dir / "kept"), "-o", "-path", str(task_dir / "pruned"), ")", "-prune", "-o"]
    proc = subprocess.run(["find", str(area), *own,
                           "-name", "node_modules", "-type", "d", "-prune", "-print",
                           "-o", "-name", ".git", "-print", "-prune",
                           "-o", "-name", "CACHEDIR.TAG", "-type", "f", "-print"],
                          capture_output=True, text=True)
    if proc.returncode:
        return None
    repos, caches = [], []
    for line in proc.stdout.splitlines():
        path = Path(line)
        if path.name == ".git":
            repos.append(path.parent)
        elif path.name == "node_modules":
            caches.append(path)
        elif signed_cache(path.parent):
            caches.append(path.parent)
    caches = [c for c in caches if c != area and not protected(c, task_dir)]
    caches = [c for c in caches if not any(o != c and inside(c, o) for o in caches)]
    # A tagged directory declares everything below it regenerable, including the
    # git checkouts Cargo keeps under its git cache.
    repos = [r for r in repos if not stays(r, task_dir) and not any(inside(r, c) for c in caches)]
    return repos, caches


def present(path):
    """False only when path is missing (ENOENT, ENOTDIR). Any other error, such as a
    directory above it that cannot be searched, is raised: unreachable is not gone (review G1)."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def holds_git_data(path):
    """True when anything is below path (objects, refs) other than empty directories.
    Raises OSError when it or a directory below it cannot be read."""
    def unreadable(error):
        raise error
    if not present(path):
        return False
    for _current, _dirs, files in os.walk(path, onerror=unreadable):
        if files:
            return True
    return False


def repository_of(repo):
    """What a checkout's .git names when git itself cannot read it: (repository, data).

    repository is the git directory the checkout's work belongs to, or None when the .git
    names none; data is False only for a .git that holds no git data at all:
    a gitdir file whose target is missing, a dangling symlink, or a directory with no
    objects, no refs and no pointer to another repository. Such a .git is no checkout:
    its directory is a plain one, which goes with its tree. Anything else stays git's to
    answer, and git could not. A target that exists but cannot be reached is not missing,
    and a gitdir names a repository only where its commondir leads to one.
    """
    dot = repo / ".git"
    try:
        target = Path(os.path.realpath(dot)) if dot.is_symlink() else dot
        if not present(target):
            return None, False  # a symlink whose target is missing
        if target.is_file():
            with target.open("rb") as handle:
                first = handle.read(4096).decode("utf-8", "replace").splitlines()
            if not first or not first[0].startswith("gitdir:"):
                return None, True
            gitdir = (repo / first[0][len("gitdir:"):].strip())
            if not present(gitdir):
                return None, False  # its repository, or this worktree's place in it, is gone
            gitdir = Path(os.path.realpath(gitdir))
            common = gitdir / "commondir"
            if common.is_file():
                gitdir = Path(os.path.realpath(gitdir / common.read_text().strip()))
            # A worktree's admin directory without commondir, or a commondir that leads to no
            # repository, names none: then every checkout of the task stays (review G2).
            return (gitdir, True) if (gitdir / "objects").is_dir() else (None, True)
        if not target.is_dir():
            return None, True
        if (any(holds_git_data(target / name) for name in ("objects", "refs", "reftable"))
                or any((target / name).exists() for name in ("packed-refs", "commondir"))):
            return Path(os.path.realpath(target)), True
        return None, False
    except OSError:
        return None, True


def fingerprint(repo, run=None):
    """Digest of everything removal would lose; it must not change before removal.
    run stands in for git (inspect passes one that remembers what git said)."""
    run = run or git
    head = run(repo, "rev-parse", "--verify", "-q", "HEAD")
    diffs = [[*DIFF, "HEAD"]] if head else [[*DIFF, "--cached"], DIFF]
    parts = [run(repo, "status", "--porcelain", "--untracked-files=normal"), head or "unborn",
             run(repo, "for-each-ref", "--format=%(objectname) %(refname)"),
             *(run(repo, *d) for d in diffs),
             run(repo, "ls-files", "--others", "--exclude-standard")]
    if None in parts:
        return None
    digest = hashlib.sha256("\0".join(parts).encode())
    for name in parts[-1].splitlines():
        try:
            st = os.lstat(repo / name)
        except OSError:
            return None
        digest.update(f"{name}\0{st.st_size}\0{st.st_mtime_ns}\0".encode())
    return digest.hexdigest()


def inspect(repo, task_dir, borrowed, areas):
    """What removing one checkout would lose and what stops it. "error" holds the first
    line git wrote for a git-error; "plain" marks a .git that holds no git data, so that
    the directory is no checkout; "repository" is where its .git points when git cannot
    say, so that settle keeps what shares it."""
    info = {"linked": False, "common": None, "head": None, "blocker": None, "unsaved": [],
            "bare": False, "fingerprint": None, "error": None, "plain": False, "repository": None}

    def run(*args):
        text, error = git_result(*args)
        if text is None:
            info["error"] = error
        return text
    dirs = run(repo, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir")
    if dirs is None:
        info["repository"], data = repository_of(repo)
        if not data:
            info["plain"] = True
            return info
    if dirs is not None and len(dirs.splitlines()) == 2:
        git_dir, common = (str(Path(p).resolve()) for p in dirs.splitlines())
        info["common"] = common
        # A linked worktree has its own git dir under the common one; a submodule does not.
        info["linked"] = git_dir != common
        # A bare repository of this or another task is no checkout, so nothing saves what only
        # it holds before its tree goes: its worktrees do.
        info["bare"] = info["linked"] and Path(common).name != ".git" and any(
            inside(common, base) for base in (task_dir.parent, work_base(), *areas))
    if protected(repo, task_dir) or repo in areas:
        info["blocker"] = "task-or-attempt-root"
        return info
    if repo.is_symlink() or repo.resolve() != repo:
        info["blocker"] = "symlink"
        return info
    if info["common"] is None:
        info["blocker"] = "git-error"
        return info
    lender = borrowed.get((Path(info["common"]) / "objects").resolve())
    if lender:
        info["blocker"] = lender
        return info
    status = run(repo, "status", "--porcelain", "--untracked-files=normal")
    if status is None:
        info["blocker"] = "git-error"
        return info
    lines = status.splitlines()
    if any(not line.startswith("??") for line in lines):
        info["unsaved"].append("dirty")
    if any(line.startswith("??") for line in lines):
        info["unsaved"].append("untracked")
    head = run(repo, "rev-parse", "--verify", "-q", "HEAD")
    if head:
        info["head"] = head.strip()
    else:
        branch = run(repo, "symbolic-ref", "-q", "HEAD")
        exists = branch and run(repo, "for-each-ref", "--count=1", branch.strip())
        if not branch or exists is None or exists.strip():
            info["blocker"] = "git-error"
            return info
        info["unsaved"].append("unborn-head")
    tip = ["HEAD"] if info["head"] else []
    if info["linked"] and not info["bare"]:
        # Branches and the stash live in the common repository, which this removal keeps.
        unpushed = run(repo, "rev-list", "-n1", *tip, "--not", "--remotes", "--branches")
    else:
        stash = run(repo, "for-each-ref", "--count=1", "refs/stash")
        worktrees = run(repo, "worktree", "list", "--porcelain")
        unpushed = run(repo, "rev-list", "-n1", "--branches", *(["--tags"] if info["bare"] else []), *tip,
                       "--not", "--remotes")
        if stash is None or worktrees is None:
            info["blocker"] = "git-error"
            return info
        if stash.strip():
            info["unsaved"].append("stash")
        for line in worktrees.splitlines():
            if line.startswith("worktree "):
                other = Path(line[len("worktree "):])
                if (other not in (repo, Path(info["common"])) and other.exists()
                        and not any(inside(other, a) for a in areas)):
                    info["blocker"] = "external-worktree"
                    return info
    if unpushed is None:
        info["blocker"] = "git-error"
        return info
    if unpushed.strip():
        info["unsaved"].append("unpushed")
    info["fingerprint"] = fingerprint(repo, run)
    if info["fingerprint"] is None:
        info["blocker"] = "git-error"
    return info


def shares(kept, other):
    """True when a kept checkout's repository is the other checkout's, or may be: a kept
    checkout whose .git cannot be read names no repository, and any checkout of the task
    may hold the commits only it points at (review F1)."""
    repository = kept["common"] or kept["repository"]
    return repository is None or str(repository) == str(other["common"])


def settle(info, decision):
    """Keep a checkout when one nested in it, around it, or sharing its repository is kept.

    A kept checkout git cannot read shares the repository its .git names; one whose .git
    names none shares nothing, so it keeps only what is nested in it or around it."""
    changed = True
    while changed:
        changed = False
        kept = [r for r, d in decision.items() if d not in REMOVABLE]
        for repo, d in decision.items():
            if d in REMOVABLE and any(
                    k != repo and (inside(k, repo) or inside(repo, k) or shares(info[k], info[repo]))
                    for k in kept):
                decision[repo] = "shares-kept-repo"
                changed = True


def only_gitlinks(repo):
    """True when every tracked change is a submodule, which is inspected on its own."""
    status = git(repo, "status", "--porcelain", "--untracked-files=no")
    if not status:
        return False
    for line in status.splitlines():
        entry = git(repo, "ls-files", "-s", "--", line[3:].split(" -> ")[-1])
        if not entry or not entry.startswith("160000 "):
            return False
    return True


def save_dir(repo, task_dir, area):
    if area == task_dir:
        return task_dir / "pruned" / repo.relative_to(task_dir)
    return task_dir / "pruned" / "work-root" / repo.relative_to(area)


def save(repo, info, task_dir, now, area=None):
    """Save and verify what deleting this checkout would lose; return the folder or None."""
    dest = save_dir(repo, task_dir, area or task_dir)
    try:
        dest.mkdir(mode=0o700, parents=True, exist_ok=True)
        files = []
        if "dirty" in info["unsaved"]:
            if info["head"]:
                diffs = [("tracked.diff", [*DIFF, "HEAD"], [])]
            else:
                diffs = [("staged.diff", [*DIFF, "--cached"], ["--cached"]),
                         ("unstaged.diff", DIFF, [])]
            for name, command, check in diffs:
                path = dest / name
                with path.open("wb") as handle:
                    if git(repo, *command, out=handle) is None:
                        return None
                if path.stat().st_size == 0:
                    path.unlink()
                    continue
                # The tree must be exactly HEAD plus this diff: undoing it has to apply cleanly.
                if git(repo, "apply", "--check", "-R", *check, str(path)) is None:
                    return None
                files.append(name)
            if not files and not only_gitlinks(repo):
                return None
        if "untracked" in info["unsaved"]:
            with (dest / "untracked.txt").open("wb") as handle:
                if git(repo, "ls-files", "--others", "--exclude-standard", out=handle) is None:
                    return None
            files.append("untracked.txt")
        if {"unpushed", "stash"} & set(info["unsaved"]):
            tip = ["HEAD"] if info["head"] else []
            refs = tip if info["linked"] and not info["bare"] else ["--branches", "--tags", *tip] + (
                ["refs/stash"] if "stash" in info["unsaved"] else [])
            bundle = dest / "unpushed.bundle"
            if git(repo, "bundle", "create", str(bundle), *refs, "--not", "--remotes") is None:
                return None
            if git(repo, "bundle", "verify", str(bundle)) is None:
                return None
            files.append("unpushed.bundle")
        manifest = {"repo": str(repo), "saved_at": now.isoformat(timespec="seconds"),
                    "reasons": info["unsaved"], "head": info["head"],
                    "branch": (git(repo, "branch", "--show-current") or "").strip() or None,
                    "remotes": (git(repo, "remote", "-v") or "").splitlines(),
                    "files": files,
                    "not_kept": "untracked file contents; ignored files"}
        (dest / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")
    except OSError:
        return None
    return dest


def removable(path, root, task_dir, area=None, tree=False):
    area = area or task_dir
    try:
        same_device = os.lstat(path).st_dev == os.lstat(area).st_dev
    except OSError:
        return False
    if tree:
        # A worker tree is a direct child of its area that holds no record.
        placed = path.parent == area and not (area == task_dir and RECORD_DIR.fullmatch(path.name))
    else:
        placed = not protected(path, task_dir) and (
            len(path.relative_to(root).parts) >= 2 if area == task_dir else path != area)
    # A worker tree's survey has already looked for a mount below it (one_device).
    return (same_device and not path.is_symlink() and path.resolve() == path
            and inside(path, area) and path != area and placed and (tree or one_filesystem(path)))


def one_filesystem(path):
    """rmtree would cross into anything mounted below path; refuse that."""
    device = os.lstat(path).st_dev
    for current, _dirs, _files in os.walk(path):
        try:
            if os.lstat(current).st_dev != device:
                return False
        except OSError:
            return False
    return True


def remove(path, info, root, task_dir, force, area=None):
    if not removable(path, root, task_dir, area):
        return "refused by path guard"
    if info and info["linked"]:
        # git refuses a locked or changed worktree; that refusal stands.
        proc = subprocess.run(["git", "--git-dir", info["common"], "worktree", "remove",
                               *(["--force"] if force else []), str(path)],
                              env=GIT_ENV, capture_output=True, text=True)
        return None if proc.returncode == 0 else (proc.stderr.strip() or "worktree remove failed")
    try:
        shutil.rmtree(path)
    except OSError as error:
        return str(error)
    return None


class Disk:
    """The filesystem as it is; Inventory stands in for it in a frozen-copy dry run."""
    frozen = False

    def entries(self, tree):
        """(relative path, kind, size, disk bytes, mtime_ns, device) for everything below tree, or None."""
        out, pending = [], [""]
        while pending:
            prefix = pending.pop()
            try:
                with os.scandir(os.path.join(tree, prefix)) as found:
                    for entry in found:
                        st, rel = entry.stat(follow_symlinks=False), prefix + entry.name
                        kind = ("d" if stat.S_ISDIR(st.st_mode) else "f" if stat.S_ISREG(st.st_mode)
                                else "l" if stat.S_ISLNK(st.st_mode) else "o")
                        out.append((rel, kind, st.st_size, st.st_blocks * 512, st.st_mtime_ns, st.st_dev))
                        if kind == "d":
                            pending.append(rel + "/")
            except OSError:
                return None
        return out

    def children(self, area):
        try:
            return sorted(p for p in area.iterdir() if p.is_dir() and not p.is_symlink())
        except OSError:
            return None

    def live(self, path):
        return path


class Inventory(Disk):
    """A frozen copy: task records copied under root, tree listings in DIR/<task>.tsv[.gz].

    A listing line is `kind<TAB>size<TAB>disk bytes<TAB>mtime seconds<TAB>path relative
    to the task directory`, as `find <task> -mindepth 1 -printf '%y\\t%s\\t%b\\t%T@\\t%P\\n'`
    writes it with %b multiplied by 512. DIR/source-root names the live root.
    """
    frozen = True

    def __init__(self, directory, root):
        self.directory, self.root = directory, root
        self.source = Path((directory / "source-root").read_text().strip())
        self.cache = {}

    def listing(self, task_dir):
        if task_dir.name not in self.cache:
            rows = {}
            for name in (task_dir.name + ".tsv.gz", task_dir.name + ".tsv"):
                path = self.directory / name
                if path.is_file():
                    opener = gzip.open if name.endswith(".gz") else open
                    with opener(path, "rt", encoding="utf-8", errors="surrogateescape") as handle:
                        for line in handle:
                            kind, size, blocks, mtime, rel = line.rstrip("\n").split("\t", 4)
                            rows[rel] = (kind, int(size), int(blocks) * 512,
                                         int(float(mtime) * 1e9))
                    break
            else:
                rows = None
            self.cache = {task_dir.name: rows}  # one task at a time keeps memory bounded
        return self.cache[task_dir.name]

    def split(self, path):
        try:
            rel = path.relative_to(self.root)
        except ValueError:
            return None, None
        if not rel.parts:
            return None, None
        return self.root / rel.parts[0], Path(*rel.parts[1:]) if len(rel.parts) > 1 else Path()

    def entries(self, tree):
        task_dir, rel = self.split(tree)
        rows = self.listing(task_dir) if task_dir else None
        if rows is None:
            return None
        prefix = str(rel) + "/"
        return [(k[len(prefix):], *v) for k, v in rows.items() if k.startswith(prefix)]

    def children(self, area):
        rows = self.listing(area)
        if rows is None:
            return None
        return sorted(area / k for k, v in rows.items() if "/" not in k and v[0] == "d")

    def live(self, path):
        try:
            return self.source / path.relative_to(self.root)
        except ValueError:
            return path


def discard(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def write_by_rename(path, text):
    """Write text to path through a temporary file, removed again if the write fails."""
    temporary = path.with_name(".%s.%d.tmp" % (path.name, os.getpid()))
    try:
        temporary.write_text(text)
        os.replace(temporary, path)
    except BaseException:
        discard(temporary)
        raise


def tree_survey(disk, tree):
    rows = disk.entries(tree)
    if rows is None:
        return None
    digest = hashlib.sha256()
    for row in sorted(rows):
        digest.update(("\0".join(map(str, row)) + "\n").encode("utf-8", "surrogateescape"))
    return {"bytes": sum(r[3] for r in rows), "files": sum(r[1] == "f" for r in rows),
            # Directory mtimes move when this run removes a nested checkout; files do not.
            "newest": max((r[4] for r in rows if r[1] != "d"), default=0),
            "git": sorted(os.path.dirname(r[0]) or "." for r in rows if os.path.basename(r[0]) == ".git"),
            # One per worktree of a repository in the tree: names the worktree's .git file.
            "gitdirs": [tree / r[0] for r in rows if r[0].endswith("/gitdir")
                        and r[0].split("/")[-3:-2] == ["worktrees"]],
            # rmtree would cross into anything mounted below the tree.
            "one_device": disk.frozen or {r[5] for r in rows if r[1] == "d"} <= {os.lstat(tree).st_dev},
            "fingerprint": digest.hexdigest()}


def lent_aside(areas, disk, borrowed):
    """borrowed, and what a tree left renamed aside by a killed run lends: its borrowers
    name it by the path it had before."""
    lent = dict(borrowed)
    for area in areas:
        for tree in disk.children(area) or []:
            name = ASIDE.fullmatch(tree.name)
            if name:
                was = area / name[1]
                lent.update({tree / b.relative_to(was): why for b, why in borrowed.items() if inside(b, was)})
    return lent


def has_worktrees(survey, gone):
    """True while a worktree of a repository in the tree exists and is not about to go."""
    for gitdir in survey["gitdirs"]:
        worktree = Path(os.path.normpath(gitdir.parent / gitdir.read_text().strip()))
        if worktree.exists() and not any(inside(worktree, g) for g in gone):
            return True
    return False


def plan_trees(task_dir, areas, disk, borrowed, now, args, gone, plain=frozenset()):
    """Worker trees of an aged task and what to do with each.

    gone: checkouts and caches this run removes first; a tree whose every
    checkout lies in one of them is reclaimable once they are gone.
    plain: directories whose .git holds no git data; they hold no checkout.
    """
    window = getattr(args, "trees_after_days", TREES_AFTER_DAYS) * DAY * 1e9
    trees = {}
    for area in areas:
        children = disk.children(area)
        if children is None:
            trees[area] = {"decision": "walk-error", "bytes": 0, "files": 0, "area": area}
            continue
        for tree in children:
            if area == task_dir and RECORD_DIR.fullmatch(tree.name):
                continue
            survey = tree_survey(disk, tree)
            if survey is None:
                trees[tree] = {"decision": "walk-error", "bytes": 0, "files": 0, "area": area}
                continue
            survey["area"] = area
            survey["git"] = [rel for rel in survey["git"] if tree / rel not in plain]
            if any(inside(disk.live(b), disk.live(tree)) for b in borrowed):
                survey["decision"] = "lends-objects"
            elif survey["git"] and (disk.frozen or not all(
                    any(inside(tree / rel, g) for g in gone) for rel in survey["git"])):
                survey["decision"] = "holds-checkout"
            elif not disk.frozen and has_worktrees(survey, gone):
                survey["decision"] = "has-worktrees"
            elif now.timestamp() * 1e9 - survey["newest"] < window:
                survey["decision"] = "recent-change"
            else:
                survey["decision"] = "delete-after-checkouts" if survey["git"] else "delete"
            trees[tree] = survey
    return trees


def rmtree(path):
    """shutil.rmtree, except that a directory below path that lacks the owner's write
    permission (mode 0500 or 0555, as tools leave them) gets u+w and one more try."""
    def retry(function, name, error):
        error = error if isinstance(error, BaseException) else error[1]  # onerror passes exc_info
        parent = os.path.dirname(name)
        # Never path's own parent: the area stays as it is.
        if (function not in (os.unlink, os.rmdir) or not isinstance(error, PermissionError)
                or not inside(parent, path)):
            raise error
        # The mode goes on the directory that was opened, never on what a link put in its
        # place names, and a FIFO put there is not waited on (review F5). A link swapped in
        # above it is not caught. A parent that has u+w already gets it again: a no-op.
        try:
            fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            raise error from None
        try:
            os.fchmod(fd, stat.S_IMODE(os.fstat(fd).st_mode) | stat.S_IWUSR)
        finally:
            os.close(fd)
        function(name)
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:
        shutil.rmtree(path, onerror=retry)


def aside_paths(chosen, now):
    """Where each tree is renamed before it goes: .pruning-<UTC>-<name it had before any
    run renamed it>, so that a tree whose removal fails again and again does not gather
    one prefix per run. Two trees that would meet at one name keep the full name: a tree
    not renamed before takes its name first, so a leftover of an earlier run cannot take
    the only name it has (review F3)."""
    stamp, paths = now.strftime("%Y%m%dT%H%M%SZ"), {}
    for tree in sorted(chosen, key=lambda t: bool(ASIDE.fullmatch(t.name))):
        earlier = ASIDE.fullmatch(tree.name)
        for name in (earlier[1] if earlier else tree.name, tree.name):
            aside = tree.with_name((".pruning-%s-%s" % (stamp, name))[:255])
            if aside not in paths.values():
                paths[tree] = aside
                break
    return paths


# Trees of one task removed at once. On this host's ZFS, 4 removed a 200k-file tree 1.66-1.79 times as fast
# as 1 in each of three interleaved runs; 8 ranged from 1.00 to 2.72 times and used a third more CPU
# (measurement 2026-12-21, chief-of-staff task 6f81b053aa274e91, rmtree-measurement-1.md).
TREE_WORKERS = 4
# Trees removed at once in the whole run: tasks run up to 8 at once, each with TREE_WORKERS, and
# the measurement went no higher than 8 removals at once (review F6). Single checkouts that
# go before the trees (remove()) are outside this cap.
REMOVALS = threading.BoundedSemaphore(8)


def remove_trees(trees, task_dir, root, disk, result, now, record, workers=None):
    """Remove each tree that has not changed since its survey: renamed aside first, so a
    writer that reaches it by path after the last survey writes to a new directory
    instead of into what is removed (review N3). Up to `workers` trees go at once; the
    outcome of each is written to result in the order the trees were chosen."""
    chosen = [t for t, s in trees.items() if s["decision"] == "delete"]
    if chosen:
        # The intent goes on disk before the first tree does (review N1).
        record("removing-trees", planned=[str(t) for t in chosen])
    cwds = live_cwds()
    asides = aside_paths(chosen, now)

    def one(tree):
        """(decision, error) for a tree that stays, or (None, None) once it is gone."""
        survey = trees[tree]
        if cwds is None or any(inside(c, tree) for c in cwds):
            return "in-use", "in use at removal time"
        if not survey["one_device"] or not removable(tree, root, task_dir, survey["area"], tree=True):
            return "refused-by-path-guard", "refused by path guard"
        aside = asides.get(tree)
        if aside is None:
            return "remove-failed", "rename aside: no free name"
        # The cap is taken before the rename, so that the last look below is the one rmtree
        # acts on, however long the wait for the cap was (review G3).
        with REMOVALS:
            try:
                os.rename(tree, aside)  # refused when aside exists and holds anything
            except OSError as error:
                return "remove-failed", "rename aside: %s" % error
            again = tree_survey(disk, aside)
            now_cwds = live_cwds()
            if (again is None or again["fingerprint"] != survey["fingerprint"]
                    or not again["one_device"] or now_cwds is None
                    or any(inside(c, aside) for c in now_cwds)
                    or not removable(aside, root, task_dir, survey["area"], tree=True)):
                error = "changed since inspection"
                try:
                    os.rename(aside, tree)  # put it back; refused if the path was made anew
                except OSError as rename_error:
                    error += "; left at %s: %s" % (aside, rename_error)
                return "changed-since-inspection", error
            try:
                rmtree(aside)
            except OSError as error:
                return "remove-failed", "%s (partly removed at %s)" % (error, aside)
        return None, None

    def guarded_one(tree):
        try:
            return one(tree)
        except Exception as error:  # noqa: BLE001 - the other trees' outcomes must still be recorded
            aside = asides.get(tree)
            where = " (left at %s)" % aside if aside is not None and os.path.lexists(aside) else ""
            return "remove-failed", repr(error) + where  # the next run finds it by that name (review F7)
    workers = workers or TREE_WORKERS
    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(guarded_one, chosen))
    else:
        outcomes = [guarded_one(tree) for tree in chosen]
    for tree, (decision, error) in zip(chosen, outcomes):
        if decision:
            trees[tree]["decision"] = decision
            result["errors"].append({"path": str(tree), "error": error})
        else:
            result["trees_deleted"].append(str(tree))
            result["reclaimed_bytes"] += trees[tree]["bytes"]
    for area in {s["area"] for s in trees.values()} - {task_dir}:
        try:
            area.rmdir()  # only when empty
        except OSError:
            pass


def prune_task(task_dir, task, args, root, now, borrowed, disk=None):
    disk = disk or Disk()
    result = {"task": task_dir.name, "repos": [], "save": [], "caches": [], "kept": [],
              "deleted": [], "saved": {}, "errors": [], "trees": [], "trees_deleted": [],
              "reclaimable_bytes": 0, "reclaimed_bytes": 0}
    areas = [task_dir] if disk.frozen else task_areas(task_dir, task, root)
    borrowed = lent_aside(areas, disk, borrowed)
    area_of = {}
    repos, caches = [], []
    if not disk.frozen:
        for area in areas:
            scanned = scan(area, task_dir)
            if scanned is None:
                result["errors"].append({"path": str(area), "error": "incomplete directory walk"})
                return result
            for path in scanned[0] + scanned[1]:
                area_of[path] = area
            repos += scanned[0]
            caches += scanned[1]
    # A cache holding objects another repository borrows stays with them.
    caches = [c for c in caches if not any(inside(b, c) for b in borrowed)]
    info = {r: inspect(r, task_dir, borrowed, areas) for r in repos}
    # A .git with no git data makes no checkout: its directory goes with its tree.
    plain = {r for r, i in info.items() if i["plain"]}
    info = {r: i for r, i in info.items() if r not in plain}
    since = terminal_at(task)
    aged = since is not None and (now - since).total_seconds() >= args.unsaved_after_days * DAY
    quiet = quiet_since(task)
    after = getattr(args, "trees_after_days", TREES_AFTER_DAYS)
    trees_aged = quiet is not None and (now - quiet).total_seconds() >= after * DAY
    decision = {}
    for repo, i in info.items():
        if i["blocker"]:
            decision[repo] = i["blocker"]
        elif not i["unsaved"]:
            decision[repo] = "delete"
        elif aged:
            decision[repo] = "save"
        else:
            decision[repo] = "unsaved-age-unknown" if since is None else "unsaved-recent"
    settle(info, decision)
    top, drop_caches, trees = [], [], {}
    stamp_name = now.strftime("%Y%m%dT%H%M%SZ")

    def record(status, **extra):
        """<task>/pruned-<UTC>.json: what is about to go, then what went (review N1)."""
        result["status"] = status
        body = dict(result, **extra)
        write_by_rename(task_dir / f"pruned-{stamp_name}.json", json.dumps(body, indent=1) + "\n")

    try:
        if args.apply:
            for repo in sorted(r for r, d in decision.items() if d == "save"):
                dest = save(repo, info[repo], task_dir, now, area_of[repo])
                if dest is None:
                    decision[repo] = "save-failed"
                    result["errors"].append({"path": str(repo),
                                             "error": "save or verification failed"})
                else:
                    result["saved"][str(repo)] = str(dest)
            settle(info, decision)
        chosen = [r for r, d in decision.items() if d in REMOVABLE]
        top = [r for r in chosen if not any(o != r and inside(r, o) for o in chosen)]
        drop_caches = [c for c in caches if not any(inside(c, r) for r in top)]
        if args.apply:
            if top or drop_caches:
                fill(result, top, drop_caches, decision, info, trees, disk)
                record("removing", planned=[str(p) for p in top + drop_caches])
            remove_all(task_dir, root, info, decision, top, drop_caches, result, area_of)
        if trees_aged:
            # With --apply, surveyed once the checkouts and caches are gone.
            trees = plan_trees(task_dir, areas, disk, borrowed, now, args,
                               [] if args.apply else top + drop_caches, plain)
            if args.apply:
                remove_trees(trees, task_dir, root, disk, result, now,
                             lambda status, **extra: (fill(result, top, drop_caches, decision, info,
                                                           trees, disk),
                                                      record(status, **extra)))
    except Exception as error:  # record what was already removed before giving up on the task
        result["errors"].append({"path": str(task_dir), "error": repr(error)})
    fill(result, top, drop_caches, decision, info, trees, disk)
    if args.apply and (result["deleted"] or result["trees_deleted"] or result["saved"]
                       or result["errors"] or result.get("status")):
        try:
            record("done")
        except Exception as error:  # the deletions above stand; say the record is missing
            result["errors"].append({"path": str(task_dir / f"pruned-{stamp_name}.json"),
                                     "error": "writing the prune record: %r" % error})
    return result


def fill(result, top, drop_caches, decision, info, trees, disk):
    result["repos"] = [str(r) for r in top]
    result["save"] = sorted(str(r) for r, d in decision.items() if d == "save")
    result["caches"] = [str(c) for c in drop_caches]
    result["kept"] = [dict({"path": str(r), "reason": d, "unsaved": info[r]["unsaved"]},
                           **({"error": info[r]["error"]} if d == "git-error" else {}))
                      for r, d in sorted(decision.items()) if d not in REMOVABLE]
    going = [t for t, s in trees.items() if s["decision"].startswith("delete")]
    result["trees"] = [{"path": str(disk.live(t)), "decision": s["decision"], "bytes": s["bytes"],
                        "files": s["files"]} for t, s in sorted(trees.items())]
    result["reclaimable_bytes"] = sum(trees[t]["bytes"] for t in going)


def remove_all(task_dir, root, info, decision, top, caches, result, area_of=None):
    area_of = area_of or {}
    errors = result["errors"]
    cwds = live_cwds()
    areas = {task_dir, *area_of.values()}
    if cwds is None or any(inside(c, a) for c in cwds for a in areas):
        errors.append({"path": str(task_dir), "error": "in use at removal time"})
        top[:], caches[:] = [], []
        return
    failed = set()
    # Linked worktrees first, so `git worktree remove` still finds their repository.
    for repo in sorted(top, key=lambda r: not info[r]["linked"]):
        held = [r for r in info if inside(r, repo)]  # this checkout and every one nested in it
        if any(not info[r]["linked"] and info[r]["common"] in failed for r in held):
            error = "a worktree of a repository here was not removed"
        elif any(fingerprint(r) != info[r]["fingerprint"] for r in held):
            error = "changed since inspection"
        else:
            error = remove(repo, info[repo], root, task_dir, decision[repo] == "save",
                           area_of.get(repo))
        if error:
            failed.add(info[repo]["common"])
            decision[repo] = "remove-failed"
            errors.append({"path": str(repo), "error": error})
        else:
            result["deleted"].append(str(repo))
    for cache in caches:
        if cache.exists():
            error = remove(cache, None, root, task_dir, False, area_of.get(cache))
            (errors.append({"path": str(cache), "error": error}) if error
             else result["deleted"].append(str(cache)))


def empty_result(task_dir, error):
    return {"task": task_dir.name, "repos": [], "save": [], "caches": [], "kept": [],
            "deleted": [], "saved": {}, "errors": [{"path": str(task_dir), "error": error}],
            "trees": [], "trees_deleted": [], "reclaimable_bytes": 0, "reclaimed_bytes": 0}


def guarded(task_dir, *rest):
    try:
        return prune_task(task_dir, *rest)
    except Exception as error:  # one task's failure must not hide the others' results
        return empty_result(task_dir, repr(error))


BLOB_GRACE_DAYS = 7  # D0 7.5: an unreferenced blob is collected after seven days


def service_records(store):
    """{task ID: record} as the ledger service has them when it is authoritative, so that task.json is only its export
    (remote_store.py); None on a ledger whose files are. Raises OSError or ValueError when the service cannot say."""
    if getattr(store, "backend", None) != "remote":
        return None
    return {task["id"]: task for task in store.iter_tasks()}


def export_outdated(store, work):
    """Bring the task.json of every task in work up to its record: workers and hooks read it, and after the trees are
    gone it must not still say that the task runs. RemoteStore repairs an export it reads under the ledger lock."""
    for task_dir, task in work:
        try:
            current = json.loads(store.read_task_text(task_dir.name))
        except (OSError, ValueError):
            current = None
        if current != task:
            with store.lock():
                store.read_task(task_dir.name)


def sweep_blobs(ledger, blobs, *, apply, grace_days, now):
    """Remove (with apply) or list the local blobs no task record names and older than grace_days."""
    referenced, unreadable, tasks = set(), [], 0
    try:
        for task in (service_records(ledger) or {}).values():   # beside the exports, which may be behind
            referenced |= ledger_store.task_blob_shas(task)
    except (OSError, ValueError) as error:
        return {"status": "error", "detail": f"the ledger service cannot be read; no blob was removed: {error}"}
    for name in ledger.task_names():
        if not ledger_store.TASK_ID.fullmatch(name) or not ledger.has_task(name):
            continue
        try:
            task = json.loads(ledger.read_task_text(name, encoding="utf-8"))
        except (OSError, ValueError):
            unreadable.append(name)
            continue
        tasks += 1
        referenced |= ledger_store.task_blob_shas(task)
    if unreadable:
        return {"status": "error", "detail": "task records cannot be read; no blob was removed",
                "unreadable": unreadable}
    try:
        items = ledger_store.item_store_blob_shas(ledger)
    except Exception as error:  # noqa: BLE001 - an unreadable item store stops the sweep (fail closed)
        return {"status": "error", "detail": "the item store cannot be read; no blob was removed: %s"
                % type(error).__name__}
    if items is not None:
        referenced |= items   # FILE# and BLOB# items: imported evidence the C10 export restores (review B1)
    result = {"status": "ok", "apply": apply, "tasks": tasks, "blobs": 0, "referenced": 0, "young": 0,
              "removed": [], "would_remove": [], "removed_bytes": 0, "strays": [],
              "item_store_shas": None if items is None else len(items)}
    cutoff = now - grace_days * DAY
    for entry in blobs.entries():
        sha = entry["sha256"]
        if sha is None:
            result["strays"].append(entry["name"])
            continue
        result["blobs"] += 1
        if sha in referenced:
            result["referenced"] += 1
        elif entry["mtime"] > cutoff:
            result["young"] += 1
        elif not apply:
            result["would_remove"].append(sha)
        elif blobs.remove(sha):
            result["removed"].append(sha)
            result["removed_bytes"] += entry["size"]
    return result


def main_blobs(args):
    try:
        ledger = ledger_store.open(root_dir())
        config = ledger_store.read_client_config()
    except ledger_store.ConfigError as error:
        print(json.dumps({"status": "error", "detail": str(error)}))
        return 1
    settings = ledger_store.blob_settings(config) if config else None
    if settings is None or ledger_store.ledger_root_of(config) != Path(ledger.root).resolve():
        print(json.dumps({"status": "ok", "blobs": "not configured"}))
        return 0
    if settings["store"] != "local":
        # No client deletes from the bucket: expiry belongs to its lifecycle rules (design 10, a home-monitor change).
        print(json.dumps({"status": "ok", "blobs": "s3: not swept here; the bucket's lifecycle rules own expiry"}))
        return 0
    lock = ledger.try_prune_lock()  # held until exit
    if lock is None:
        print(json.dumps({"status": "busy", "detail": "another prune is running"}))
        return 0
    result = sweep_blobs(ledger, ledger_store.LocalBlobStore(settings["dir"], settings["limit"]), apply=args.apply,
                         grace_days=args.blob_grace_days, now=datetime.now(timezone.utc).timestamp())
    print(json.dumps(result, indent=1))
    return 0 if result["status"] == "ok" else 1


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("task_ids", nargs="*", metavar="task-id")
    cli.add_argument("--terminal", action="store_true", help="Every accepted or cancelled task")
    cli.add_argument("--apply", action="store_true", help="Delete; without it nothing changes")
    cli.add_argument("--unsaved-after-days", type=int, default=7, metavar="DAYS",
                     help="Save then delete unsaved work this long after the task ended")
    cli.add_argument("--trees-after-days", type=int, default=TREES_AFTER_DAYS, metavar="DAYS",
                     help="Remove worker trees this long after the task last changed while terminal")
    cli.add_argument("--keep-small-bytes", type=int, metavar="BYTES",
                     help="Accepted so that older callers do not fail; has no effect")
    cli.add_argument("--inventory", type=Path, metavar="DIR",
                     help="Dry run against a frozen copy: tree listings in DIR (no --apply)")
    cli.add_argument("--verbose", action="store_true", help="Print every path, not only counts")
    cli.add_argument("--blobs", action="store_true",
                     help="Sweep the local blob store (ledger M10) instead of task trees")
    cli.add_argument("--blob-grace-days", type=int, default=BLOB_GRACE_DAYS, metavar="DAYS",
                     help="Keep an unreferenced blob this long after it was last stored")
    return cli


def main():
    cli = parser()
    args = cli.parse_args()
    if args.blobs:
        if args.task_ids or args.terminal or args.inventory:
            cli.error("--blobs sweeps the blob store; it takes no task IDs, --terminal or --inventory")
        if args.blob_grace_days < 0:
            cli.error("--blob-grace-days must be zero or more")
        return main_blobs(args)
    if bool(args.task_ids) == args.terminal:
        cli.error("give task IDs or --terminal, not both")
    if args.unsaved_after_days < 0 or args.trees_after_days < 0:
        cli.error("--unsaved-after-days and --trees-after-days must be zero or more")
    if args.inventory and args.apply:
        cli.error("--inventory is a dry run; it cannot --apply")
    for task_id in args.task_ids:
        if not re.fullmatch(r"[a-f0-9]{16}", task_id):
            cli.error(f"invalid task ID: {task_id}")
    try:
        store = ledger_store.open(root_dir())
    except ledger_store.ConfigError as error:
        print(json.dumps({"status": "error", "detail": str(error)}))
        return 1
    root = store.root
    lock = store.try_prune_lock()  # held until exit
    if lock is None:
        print(json.dumps({"status": "busy", "detail": "another prune is running"}))
        return 0
    disk = Inventory(args.inventory.resolve(), root) if args.inventory else Disk()
    cwds = live_cwds()
    base, roots = work_base(), [root]
    if not disk.frozen and base.is_dir() and not inside(base, root):
        roots.insert(0, base)
    with ThreadPoolExecutor(max_workers=2) as pool:
        found = list(pool.map(borrowed_object_dirs, roots))
    borrowed = None if None in found else {k: v for lent in found for k, v in lent.items()}
    if cwds is None or borrowed is None:
        what = ("process working directories" if cwds is None
                else "object sharing under the state root")
        print(json.dumps({"status": "error", "detail": f"cannot read {what}"}))
        return 1
    if disk.frozen:
        borrowed = {(root / b.relative_to(disk.source)) if inside(b, disk.source) else b: v
                    for b, v in borrowed.items()}
    try:
        records = service_records(store)
    except (OSError, ValueError) as error:
        detail = f"the ledger service cannot be read; nothing was removed: {error}"
        print(json.dumps({"status": "error", "detail": detail}))
        return 1
    if args.terminal:
        dirs = store.task_dirs()
    else:
        dirs = [store.entry_dir(task_id) for task_id in args.task_ids]
    skipped = {"missing": [], "unreadable": [], "not-terminal": [], "busy": [], "symlink": [], "not-in-service": []}
    work = []
    for task_dir in dirs:
        if task_dir.is_symlink() or (task_dir.exists() and task_dir.resolve() != task_dir):
            skipped["symlink"].append(task_dir.name)
            continue
        if not store.has_task(task_dir.name):
            skipped["missing"].append(task_dir.name)
            continue
        try:
            task = json.loads(store.read_task_text(task_dir.name))
            state = task.get("state")
        except (OSError, ValueError, AttributeError):
            skipped["unreadable"].append(task_dir.name)
            continue
        if records is not None:
            task = records.get(task_dir.name)
            if task is None:   # the only record of the task is the one here
                skipped["not-in-service"].append(task_dir.name)
                continue
            state = task.get("state")
        areas = [disk.live(task_dir)] if disk.frozen else task_areas(task_dir, task, root)
        if state not in TERMINAL:
            skipped["not-terminal"].append(task_dir.name)
        elif any(inside(c, a) for c in cwds for a in areas):
            skipped["busy"].append(task_dir.name)
        else:
            work.append((task_dir, task))
    if args.apply and records is not None:
        try:
            export_outdated(store, work)
        except (OSError, ValueError) as error:
            print(json.dumps({"status": "error", "detail": f"a task cannot be exported; nothing was removed: {error}"}))
            return 1
    now = datetime.now(timezone.utc)
    workers = 1 if disk.frozen else 8  # the inventory reads one task's listing at a time
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(lambda item: guarded(*item, args, root, now, borrowed, disk), work))
    reasons, tree_reasons = {}, {}
    for result in results:
        for item in result["kept"]:
            reasons[item["reason"]] = reasons.get(item["reason"], 0) + 1
        for item in result["trees"]:
            if not item["decision"].startswith("delete"):
                tree_reasons[item["decision"]] = tree_reasons.get(item["decision"], 0) + 1
    summary = {
        "status": "ok", "apply": args.apply, "tasks": len(work),
        "skipped": {k: len(v) for k, v in skipped.items() if v},
        "repos": sum(len(r["repos"]) for r in results),
        "save": sum(len(r["save"]) for r in results),
        "caches": sum(len(r["caches"]) for r in results),
        "trees": sum(t["decision"].startswith("delete") for r in results for t in r["trees"]),
        "tree_bytes": sum(r["reclaimable_bytes"] for r in results),
        "tree_bytes_after_checkouts": sum(t["bytes"] for r in results for t in r["trees"]
                                          if t["decision"] == "delete-after-checkouts"),
        "deleted": sum(len(r["deleted"]) for r in results),
        "trees_deleted": sum(len(r["trees_deleted"]) for r in results),
        "reclaimed_bytes": sum(r["reclaimed_bytes"] for r in results),
        "kept": reasons,
        "trees_kept": tree_reasons,
        "errors": sum(len(r["errors"]) for r in results),
    }
    if args.verbose:
        summary["skipped_tasks"] = {k: v for k, v in skipped.items() if v}
        summary["results"] = [r for r in results if r["repos"] or r["caches"] or r["kept"]
                              or r["errors"] or r["trees"]]
    print(json.dumps(summary, indent=1))
    return 1 if summary["errors"] or skipped["missing"] or skipped["unreadable"] else 0


if __name__ == "__main__":
    sys.exit(main())
