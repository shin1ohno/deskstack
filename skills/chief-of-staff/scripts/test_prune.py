"""Exercise prune.py against real git checkouts in a throwaway state directory."""

from datetime import datetime, timedelta, timezone
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock


SCRIPT = Path(__file__).with_name("prune.py")
GIT_ENV = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@sample.example",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@sample.example")


def git(cwd, *args):
    """Run git to its end: auto-maintenance would go on in the background and change the repository."""
    return subprocess.run(["git", "-c", "init.defaultBranch=main", "-c", "maintenance.auto=false", *args], cwd=cwd,
                           env=GIT_ENV, check=True, capture_output=True, text=True).stdout


class PruneTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.root = self.tmp / "state"
        self.root.mkdir()
        self.origin = self.tmp / "origin.git"
        git(self.tmp, "init", "--bare", "-q", str(self.origin))
        git(self.origin, "config", "maintenance.auto", "false")  # a push does not pass git()'s -c options on
        seed = self.tmp / "seed"
        git(self.tmp, "clone", "-q", str(self.origin), str(seed))
        (seed / "a.txt").write_text("one\n")
        (seed / ".gitignore").write_text("build/\n")
        git(seed, "add", ".")
        git(seed, "commit", "-qm", "seed")
        git(seed, "push", "-q", "origin", "HEAD:main")
        # Never the host's own work root: prune walks it, which takes minutes on a busy host.
        self.env = dict(GIT_ENV, COS_STATE_DIR=str(self.root), COS_WORK_ROOT=str(self.tmp / "work"))

    def task(self, task_id, state="accepted", ended_days_ago=1):
        task_dir = self.root / task_id
        task_dir.mkdir()
        at = (datetime.now(timezone.utc) - timedelta(days=ended_days_ago or 0)).isoformat()
        history = [{"at": at, "state": "running"}]
        if state in ("accepted", "cancelled") and ended_days_ago is not None:
            history.append({"at": at, "state": state})
        (task_dir / "task.json").write_text(json.dumps({"id": task_id, "state": state,
                                                        "history": history}))
        (task_dir / "report-1.md").write_text("evidence\n")
        return task_dir

    def clone(self, task_dir, name="repo"):
        path = task_dir / "attempt-1" / name
        path.parent.mkdir(exist_ok=True)
        git(self.tmp, "clone", "-q", str(self.origin), str(path))
        return path

    def run_prune(self, *args, ok=True):
        result = subprocess.run([sys.executable, str(SCRIPT), *args], env=self.env,
                                text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr + result.stdout)
        return json.loads(result.stdout)

    def test_clean_pushed_clone_is_removed_and_records_stay(self):
        task_dir = self.task("a" * 16)
        repo = self.clone(task_dir)
        out = self.run_prune("a" * 16, "--apply")
        self.assertEqual(out["deleted"], 1)
        self.assertFalse(repo.exists())
        self.assertTrue((task_dir / "task.json").exists())
        self.assertTrue((task_dir / "report-1.md").exists())
        self.assertEqual(len(list(task_dir.glob("pruned-*.json"))), 1)

    def test_dry_run_changes_nothing(self):
        task_dir = self.task("a" * 16)
        repo = self.clone(task_dir)
        out = self.run_prune("--terminal")
        self.assertEqual((out["apply"], out["repos"], out["deleted"]), (False, 1, 0))
        self.assertTrue(repo.exists())
        self.assertEqual(list(task_dir.glob("pruned-*.json")), [])

    def test_non_terminal_task_is_untouched(self):
        task_dir = self.task("a" * 16, state="running")
        repo = self.clone(task_dir)
        out = self.run_prune("--terminal", "--apply")
        self.assertEqual(out["skipped"], {"not-terminal": 1})
        self.assertTrue(repo.exists())

    def unsaved_clone(self, task_dir):
        repo = self.clone(task_dir)
        (repo / "a.txt").write_text("one\nlocal commit\n")
        git(repo, "commit", "-qam", "unpushed work")
        (repo / "a.txt").write_text("one\nlocal commit\nuncommitted edit\n")
        (repo / "new.txt").write_text("untracked\n")
        return repo

    def test_unsaved_kinds_stay_while_recent(self):
        task_dir = self.task("a" * 16, ended_days_ago=6)
        kinds = {}
        for name in ("dirty", "untracked", "unpushed", "stash"):
            kinds[name] = self.clone(task_dir, name)
        (kinds["dirty"] / "a.txt").write_text("changed\n")
        (kinds["untracked"] / "b.txt").write_text("new\n")
        (kinds["unpushed"] / "a.txt").write_text("committed\n")
        git(kinds["unpushed"], "commit", "-qam", "local")
        (kinds["stash"] / "a.txt").write_text("stashed\n")
        git(kinds["stash"], "stash", "-q")
        unborn = task_dir / "attempt-1" / "unborn"
        git(self.tmp, "init", "-q", str(unborn))
        out = self.run_prune("a" * 16, "--apply")
        self.assertEqual(out["kept"], {"unsaved-recent": 5})
        self.assertEqual(out["deleted"], 0)
        for path in [*kinds.values(), unborn]:
            self.assertTrue(path.exists(), path)

    def test_unknown_end_time_never_expires(self):
        task_dir = self.task("a" * 16, ended_days_ago=None)
        repo = self.unsaved_clone(task_dir)
        out = self.run_prune("a" * 16, "--apply")
        self.assertEqual(out["kept"], {"unsaved-age-unknown": 1})
        self.assertTrue(repo.exists())

    def test_expired_unsaved_work_is_saved_restorable_then_removed(self):
        task_dir = self.task("a" * 16, ended_days_ago=8)
        repo = self.unsaved_clone(task_dir)
        (repo / "a.txt").write_text("one\nlocal commit\nuncommitted edit\n")
        out = self.run_prune("a" * 16, "--apply")
        self.assertEqual((out["deleted"], out["errors"]), (1, 0), out)
        self.assertFalse(repo.exists())
        saved = task_dir / "pruned" / "attempt-1" / "repo"
        manifest = json.loads((saved / "manifest.json").read_text())
        self.assertEqual(sorted(manifest["files"]),
                         ["tracked.diff", "unpushed.bundle", "untracked.txt"])
        self.assertEqual((saved / "untracked.txt").read_text(), "new.txt\n")
        fresh = self.tmp / "fresh"
        git(self.tmp, "clone", "-q", str(self.origin), str(fresh))
        git(fresh, "fetch", "-q", str(saved / "unpushed.bundle"), "main:restored")
        git(fresh, "checkout", "-q", "restored")
        self.assertEqual(git(fresh, "log", "-1", "--format=%s").strip(), "unpushed work")
        git(fresh, "apply", str(saved / "tracked.diff"))
        self.assertEqual((fresh / "a.txt").read_text(), "one\nlocal commit\nuncommitted edit\n")

    def test_expired_stash_is_bundled(self):
        task_dir = self.task("a" * 16, ended_days_ago=8)
        repo = self.clone(task_dir)
        (repo / "a.txt").write_text("stashed\n")
        git(repo, "stash", "-q")
        self.run_prune("a" * 16, "--apply")
        self.assertFalse(repo.exists())
        bundle = task_dir / "pruned" / "attempt-1" / "repo" / "unpushed.bundle"
        heads = git(self.tmp, "bundle", "list-heads", str(bundle))
        self.assertIn("refs/stash", heads)

    def test_failed_save_keeps_the_checkout(self):
        task_dir = self.task("a" * 16, ended_days_ago=8)
        repo = self.unsaved_clone(task_dir)
        (task_dir / "pruned").write_text("not a directory\n")
        out = self.run_prune("a" * 16, "--apply", ok=False)
        self.assertEqual(out["kept"], {"save-failed": 1})
        self.assertTrue(repo.exists())
        self.assertEqual(git(repo, "log", "-1", "--format=%s").strip(), "unpushed work")

    def test_linked_worktrees_are_removed_and_unregistered(self):
        task_dir = self.task("a" * 16)
        main = self.clone(task_dir)
        inner = task_dir / "attempt-1" / "wt"
        git(main, "worktree", "add", "-q", "--detach", str(inner))
        external_main = self.tmp / "outside-main"
        git(self.tmp, "clone", "-q", str(self.origin), str(external_main))
        outer = task_dir / "attempt-1" / "wt-external"
        git(external_main, "worktree", "add", "-q", "--detach", str(outer))
        (outer / "build").mkdir()
        (outer / "build" / "out.o").write_text("ignored output\n")
        out = self.run_prune("a" * 16, "--apply")
        self.assertEqual((out["deleted"], out["errors"]), (3, 0), out)
        self.assertFalse(main.exists() or inner.exists() or outer.exists())
        self.assertNotIn(str(outer), git(external_main, "worktree", "list"))

    def test_repository_with_a_worktree_outside_the_task_stays(self):
        task_dir = self.task("a" * 16)
        main = self.clone(task_dir)
        git(main, "worktree", "add", "-q", "--detach", str(self.tmp / "elsewhere"))
        out = self.run_prune("a" * 16, "--apply")
        self.assertEqual(out["kept"], {"external-worktree": 1})
        self.assertTrue(main.exists())

    def test_tagged_caches_go_and_name_alone_is_not_a_cache(self):
        task_dir = self.task("a" * 16)
        target = task_dir / "attempt-1" / "target-mut"
        target.mkdir(parents=True)
        (target / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
        modules = task_dir / "web" / "node_modules"
        modules.mkdir(parents=True)
        evidence = task_dir / "integration-invalid-cache"
        evidence.mkdir()
        (evidence / "result.json").write_text("{}\n")
        out = self.run_prune("a" * 16, "--apply")
        self.assertEqual(out["deleted"], 2)
        self.assertFalse(target.exists() or modules.exists())
        self.assertTrue((evidence / "result.json").exists())

    def test_symlinks_are_not_followed(self):
        task_dir = self.task("a" * 16)
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
        (outside / "keep.txt").write_text("keep\n")
        (task_dir / "node_modules").symlink_to(outside)
        (task_dir / "cache-link").symlink_to(outside)
        self.run_prune("a" * 16, "--apply")
        self.assertTrue((outside / "keep.txt").exists())
        self.assertTrue((task_dir / "node_modules").is_symlink())
        self.assertTrue((task_dir / "cache-link").is_symlink())

    def test_alternates_source_stays_until_its_borrower_is_gone(self):
        task_dir = self.task("a" * 16)
        source = self.clone(task_dir, "checkout")
        borrower = task_dir / "attempt-1" / "mutation-clone"
        git(self.tmp, "clone", "-q", "--shared", str(source), str(borrower))
        (borrower / "probe.rs").write_text("untracked probe\n")
        out = self.run_prune("a" * 16, "--apply")
        self.assertEqual(out["kept"], {"alternates-source": 1, "unsaved-recent": 1})
        self.assertTrue(source.exists())
        git(borrower, "fsck", "--connectivity-only")

    def test_alternates_source_goes_once_the_borrower_is_removed(self):
        task_dir = self.task("a" * 16)
        source = self.clone(task_dir, "checkout")
        borrower = task_dir / "attempt-1" / "shared"
        git(self.tmp, "clone", "-q", "--shared", str(source), str(borrower))
        first = self.run_prune("a" * 16, "--apply")
        self.assertEqual((first["deleted"], first["kept"]), (1, {"alternates-source": 1}))
        second = self.run_prune("a" * 16, "--apply")
        self.assertEqual(second["deleted"], 1)
        self.assertFalse(source.exists() or borrower.exists())

    def test_local_promisor_source_stays_while_a_partial_clone_needs_it(self):
        task_dir = self.task("a" * 16)
        source = self.clone(task_dir, "checkout")
        (source / "a.txt").write_text("second version\n")
        git(source, "commit", "-qam", "second")
        git(source, "push", "-q", "origin", "HEAD:main")
        git(source, "config", "uploadpack.allowFilter", "true")
        partial = self.root / ("d" * 16) / "attempt-1" / "partial"
        self.task("d" * 16)
        git(self.tmp, "clone", "-q", "--filter=blob:none", f"file://{source}", str(partial))
        (partial / "probe.rs").write_text("untracked\n")
        missing = git(partial, "rev-list", "--objects", "--missing=print", "--all")
        self.assertIn("?", [line[:1] for line in missing.splitlines()], "fixture is not partial")
        out = self.run_prune("--terminal", "--apply")
        self.assertEqual(out["kept"], {"promisor-source": 1, "unsaved-recent": 1})
        self.assertTrue(source.exists())
        # The first version's blob was never fetched; reading it needs the source.
        self.assertEqual(git(partial, "show", "HEAD~1:a.txt"), "one\n")

    def test_submodule_stash_keeps_the_parent(self):
        task_dir = self.task("a" * 16)
        parent = self.clone(task_dir, "parent")
        git(parent, "-c", "protocol.file.allow=always", "submodule", "add", "-q",
            str(self.origin), "sub")
        git(parent, "commit", "-qm", "add submodule")
        git(parent, "push", "-q", "origin", "HEAD:main")
        sub = parent / "sub"
        (sub / "a.txt").write_text("stashed in the submodule\n")
        git(sub, "stash", "-q")
        out = self.run_prune("a" * 16, "--apply")
        self.assertEqual(out["kept"], {"unsaved-recent": 1, "shares-kept-repo": 1})
        self.assertIn("stash@{0}", git(sub, "stash", "list"))

    def test_refused_worktree_removal_keeps_its_repository(self):
        task_dir = self.task("a" * 16)
        main = self.clone(task_dir)
        linked = task_dir / "attempt-1" / "wt"
        git(main, "worktree", "add", "-q", "--detach", str(linked))
        git(main, "worktree", "lock", str(linked))
        out = self.run_prune("a" * 16, "--apply", ok=False)
        self.assertEqual(out["kept"], {"remove-failed": 2})
        self.assertTrue(main.exists() and linked.exists())
        self.assertIn(str(linked), git(main, "worktree", "list"))

    def test_unsigned_cachedir_tag_is_not_a_cache(self):
        task_dir = self.task("a" * 16)
        evidence = task_dir / "evidence"
        evidence.mkdir()
        (evidence / "CACHEDIR.TAG").write_text("not the signature\n")
        out = self.run_prune("a" * 16, "--apply")
        self.assertEqual(out["deleted"], 0)
        self.assertTrue(evidence.exists())

    def test_attempt_directory_is_never_a_cache(self):
        task_dir = self.task("a" * 16)
        attempt = task_dir / "attempt-1"
        attempt.mkdir()
        (attempt / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
        (attempt / "brief.md").write_text("brief\n")
        self.run_prune("a" * 16, "--apply")
        self.assertTrue((attempt / "brief.md").exists())

    def test_task_in_use_is_skipped(self):
        task_dir = self.task("a" * 16)
        repo = self.clone(task_dir)
        holder = subprocess.Popen(["sleep", "30"], cwd=repo)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        out = self.run_prune("--terminal", "--apply")
        self.assertEqual(out["skipped"], {"busy": 1})
        self.assertTrue(repo.exists())

    def test_cancelled_counts_and_unreadable_record_does_not_stop_the_sweep(self):
        task_dir = self.task("a" * 16, state="cancelled")
        repo = self.clone(task_dir)
        broken = self.root / ("c" * 16)
        broken.mkdir()
        (broken / "task.json").write_text("{not json")
        out = self.run_prune("--terminal", "--apply", ok=False)
        self.assertEqual((out["skipped"], out["deleted"]), ({"unreadable": 1}, 1))
        self.assertFalse(repo.exists())

    def test_refused_nested_worktree_keeps_the_enclosing_checkout(self):
        task_dir = self.task("a" * 16)
        outer = self.clone(task_dir, "outer")
        with (outer / ".git" / "info" / "exclude").open("a") as exclude:
            exclude.write("nested/\n")
        nested = outer / "nested"
        git(self.tmp, "clone", "-q", str(self.origin), str(nested))
        linked = task_dir / "attempt-1" / "wt"
        git(nested, "worktree", "add", "-q", "--detach", str(linked))
        git(nested, "worktree", "lock", str(linked))
        self.run_prune("a" * 16, "--apply", ok=False)
        self.assertTrue(outer.exists() and nested.exists() and linked.exists())
        git(linked, "status")

    def test_cache_holding_borrowed_objects_stays(self):
        task_dir = self.task("a" * 16)
        cache = task_dir / "attempt-1" / "cargo-git"
        cache.mkdir(parents=True)
        (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
        source = cache / "checkout"
        git(self.tmp, "clone", "-q", str(self.origin), str(source))
        borrower = task_dir / "attempt-1" / "borrower"
        git(self.tmp, "clone", "-q", "--shared", str(source), str(borrower))
        (borrower / "probe.rs").write_text("untracked\n")
        out = self.run_prune("a" * 16, "--apply")
        self.assertEqual((out["caches"], out["deleted"]), (0, 0))
        git(borrower, "fsck", "--connectivity-only")

    def test_dirty_submodule_alone_does_not_block_the_parent_save(self):
        task_dir = self.task("a" * 16, ended_days_ago=8)
        parent = self.clone(task_dir, "parent")
        git(parent, "-c", "protocol.file.allow=always", "submodule", "add", "-q",
            str(self.origin), "sub")
        git(parent, "commit", "-qm", "add submodule")
        git(parent, "push", "-q", "origin", "HEAD:main")
        (parent / "sub" / "a.txt").write_text("edited inside the submodule\n")
        out = self.run_prune("a" * 16, "--apply")
        self.assertEqual((out["deleted"], out["errors"]), (1, 0), out)
        saved = task_dir / "pruned" / "attempt-1" / "parent" / "sub" / "tracked.diff"
        self.assertIn("+edited inside the submodule", saved.read_text())

    def test_change_after_save_keeps_the_checkout(self):
        sys.path.insert(0, str(SCRIPT.parent))
        import prune
        task_dir = self.task("a" * 16, ended_days_ago=8)
        repo = self.clone(task_dir)
        (repo / "a.txt").write_text("first edit\n")
        original = prune.save

        def save_then_edit(*args):
            dest = original(*args)
            (repo / "a.txt").write_text("first edit\nsecond edit after the save\n")
            return dest

        prune.save = save_then_edit
        self.addCleanup(setattr, prune, "save", original)
        args = type("Args", (), {"apply": True, "unsaved_after_days": 7})()
        task = json.loads((task_dir / "task.json").read_text())
        result = prune.prune_task(task_dir, task, args, self.root,
                                  datetime.now(timezone.utc), {})
        self.assertTrue(repo.exists(), "the edit made after the save was deleted")
        self.assertIn("second edit", (repo / "a.txt").read_text())
        self.assertEqual([e["error"] for e in result["errors"]], ["changed since inspection"])

    def test_second_run_while_locked_does_nothing(self):
        task_dir = self.task("a" * 16)
        repo = self.clone(task_dir)
        with (self.root / ".prune.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            out = self.run_prune("--terminal", "--apply")
        self.assertEqual(out["status"], "busy")
        self.assertTrue(repo.exists())

    def test_missing_task_is_an_error(self):
        out = self.run_prune("b" * 16, ok=False)
        self.assertEqual(out["skipped"], {"missing": 1})


class GitHelperTest(unittest.TestCase):
    setUp = PruneTest.setUp

    def test_git_starts_no_maintenance(self):
        """`git commit` and the receiving side of `git push` start `git maintenance run --auto --detach`. It holds
        objects/maintenance.lock after git() has returned (git 2.56), so a test that walks the repository can lose
        the file between listing and reading it. Here maintenance would run before git() returns and leave a
        commit graph, so its absence needs no waiting."""
        seed = self.tmp / "seed"
        graphs = [repo / "objects" / "info" / "commit-graphs" for repo in (seed / ".git", self.origin)]
        for repo in (seed, self.origin):
            git(repo, "config", "maintenance.autoDetach", "false")
            git(repo, "config", "maintenance.commit-graph.enabled", "true")
            git(repo, "config", "maintenance.commit-graph.auto", "-1")   # due at every run

        def commit_and_push(*options):
            git(seed, *options, "commit", "-q", "--allow-empty", "-m", "next")
            git(seed, "push", "-q", "origin", "HEAD:main")
            return [path.exists() for path in graphs]
        self.assertEqual(commit_and_push(), [False, False])
        git(self.origin, "config", "maintenance.auto", "true")
        self.assertEqual(commit_and_push("-c", "maintenance.auto=true"), [True, True], "the check sees no maintenance")


def age(path, days):
    """Set every mtime below path (and path itself) to days ago."""
    when = (datetime.now(timezone.utc) - timedelta(days=days)).timestamp()
    for current, dirs, files in os.walk(path, topdown=False):
        for name in files + dirs:
            os.utime(Path(current) / name, (when, when), follow_symlinks=False)
    os.utime(path, (when, when), follow_symlinks=False)


class WorkerTreeTest(PruneTest):
    """Worker trees of tasks terminal for seven days go, cited or not; records stay."""

    def setUp(self):
        super().setUp()
        self.work = self.tmp / "work"
        self.id = "e" * 16

    def write(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def settle_blocks(self):
        """Wait until what the test wrote has reached disk. On ZFS st_blocks of a new file
        stays at 1 until its transaction group commits, a few seconds later, and the tree
        fingerprint counts disk bytes, so a commit between prune's survey and its last look
        reads as "changed since inspection". os.sync() does not wait for that commit here
        (an LXC container on ZFS). A barrier does: an incompressible file written after the
        fixture shows its full block count only once a commit that covers the fixture is done.
        """
        barrier = self.tmp / ".settle-blocks"
        barrier.write_bytes(os.urandom(8192))
        deadline = time.monotonic() + 60
        while os.lstat(barrier).st_blocks * 512 < 8192 and time.monotonic() < deadline:
            time.sleep(0.1)
        barrier.unlink()

    def run_prune(self, *args, ok=True):
        if "--apply" in args:
            self.settle_blocks()
        return super().run_prune(*args, ok=ok)

    def module(self):
        sys.path.insert(0, str(SCRIPT.parent))
        import prune
        return prune

    def prune_in_process(self, task_dir, now=None):
        prune = self.module()
        self.settle_blocks()
        task = json.loads((task_dir / "task.json").read_text())
        args = type("Args", (), {"apply": True, "unsaved_after_days": 7, "trees_after_days": 7})()
        return prune.guarded(task_dir, task, args, self.root, now or datetime.now(timezone.utc), {})

    def aged_task(self, task_id=None, **kwargs):
        return self.task(task_id or self.id, ended_days_ago=8, **kwargs)

    def scratch_task(self, task_id=None):
        """An aged task with one due tree, <task>/scratch."""
        task_dir = self.aged_task(task_id)
        self.write(task_dir / "scratch" / "sub" / "x.txt", "x\n")
        age(task_dir / "scratch", 9)
        return task_dir

    def fixture(self, ended_days_ago=8):
        """A task with trees in both areas whose files every kind of record names."""
        task_dir = self.task(self.id, ended_days_ago=ended_days_ago)
        work = self.work / self.id / "1"
        record = json.loads((task_dir / "task.json").read_text())
        data = self.write(task_dir / "tmp" / "data.csv", "a,b\n1,2\n")
        report = self.write(task_dir / "scratch" / "report.md", "a small report\n")
        artifact = self.write(work / "out" / "artifact.json", "{}\n")
        record["attempts"] = [{"number": 1, "execution_context": {"work_root": str(work)},
                               "checks": [{"id": "c1", "file": str(artifact)}]}]
        record["history"][-1]["evidence"] = [str(data)]
        (task_dir / "task.json").write_text(json.dumps(record))
        (task_dir / "envelope-1.json").write_text(json.dumps({"artifacts": [str(report), str(artifact)]}))
        (task_dir / "report-1.md").write_text(f"Numbers from `{data}:2-3`.\n")
        self.write(task_dir / "inbox" / "1-a.json", json.dumps({"text": f"see {report}"}))
        self.write(task_dir / "evidence" / "run.log", "evidence\n")
        self.write(task_dir / "kept" / "manifest.json", "{\"files\": {}}\n")
        self.write(task_dir / "kept" / "old" / "copy.txt", "kept by an earlier version\n")
        self.write(task_dir / "pruned" / "repo" / "tracked.diff", "saved by an earlier run\n")
        for tree in (task_dir / "scratch", task_dir / "tmp", work):
            age(tree, ended_days_ago + 1)
        return task_dir

    def snapshot(self):
        found = {}
        for base in (self.root, self.work):
            for current, dirs, files in os.walk(base):
                for name in dirs + files:
                    path = Path(current) / name
                    if name == ".prune.lock":
                        continue
                    st = os.lstat(path)
                    found[str(path)] = (st.st_size, st.st_mtime_ns)
        return found

    def records(self, task_dir):
        """Content of every file that must stay, the prune records aside."""
        return {str(p): p.read_bytes() for p in task_dir.rglob("*") if p.is_file()
                and p.relative_to(task_dir).parts[0] not in ("scratch", "tmp") and not p.name.startswith("pruned-")}

    def test_aged_trees_go_though_records_cite_them_and_nothing_is_copied(self):
        task_dir = self.fixture()
        running = self.task("f" * 16, state="running", ended_days_ago=30)
        self.write(running / "scratch" / "x.txt", f"see {task_dir / 'scratch' / 'report.md'}\n")
        age(running / "scratch", 30)
        records, other = self.records(task_dir), self.records(running)
        out = self.run_prune("--terminal", "--apply")
        self.assertEqual((out["trees_deleted"], out["errors"]), (3, 0), out)
        self.assertFalse((task_dir / "scratch").exists() or (task_dir / "tmp").exists())
        self.assertFalse((self.work / self.id).exists(), "the emptied work area stays")
        self.assertEqual(self.records(task_dir), records)
        self.assertEqual(self.records(running), other)
        self.assertTrue((running / "scratch" / "x.txt").exists())
        self.assertEqual(len(list(task_dir.glob("pruned-*.json"))), 1)

    def test_keep_small_bytes_is_accepted_and_has_no_effect(self):
        for n, option in enumerate(([], ["--keep-small-bytes", "0"], ["--keep-small-bytes", "1048576"])):
            with self.subTest(option):
                task_dir = self.scratch_task(f"{n:016x}")
                out = self.run_prune(task_dir.name, "--apply", *option)
                self.assertEqual((out["trees_deleted"], out["errors"]), (1, 0), out)
                self.assertFalse((task_dir / "scratch").exists() or (task_dir / "kept").exists())

    def test_no_record_but_the_task_record_is_opened(self):
        task_dir = self.fixture()
        self.write(self.root / "design.md", f"see {task_dir / 'scratch' / 'report.md'}\n")
        self.settle_blocks()
        log = self.tmp / "opened.txt"
        code = ("import sys\nsys.path.insert(0, sys.argv[1])\nimport prune\nout = open(sys.argv[2], 'a')\n"
                "sys.addaudithook(lambda event, args: event == 'open' and print(args[0], file=out))\n"
                "sys.argv = ['prune.py', '--terminal', '--apply']\nsys.exit(prune.main())\n")
        result = subprocess.run([sys.executable, "-c", code, str(SCRIPT.parent), str(log)], env=self.env,
                                text=True, capture_output=True, timeout=60)
        self.assertEqual(json.loads(result.stdout)["trees_deleted"], 3, result.stderr)
        opened = set(log.read_text().splitlines())
        self.assertIn(str(task_dir / "task.json"), opened)
        named = [task_dir / "report-1.md", task_dir / "envelope-1.json", task_dir / "inbox" / "1-a.json",
                 task_dir / "evidence" / "run.log", self.root / "design.md", task_dir / "scratch" / "report.md"]
        self.assertEqual([p for p in map(str, named) if p in opened], [])

    def test_dry_run_reports_reclaimable_bytes_and_changes_nothing(self):
        self.fixture()
        before = self.snapshot()
        out = self.run_prune("--terminal")
        self.assertEqual((out["trees"], out["trees_deleted"]), (3, 0), out)
        self.assertGreater(out["tree_bytes"], 0)
        self.assertEqual(self.snapshot(), before)

    def test_dry_run_counts_a_tree_whose_checkout_would_go_first(self):
        task_dir = self.scratch_task()
        repo = task_dir / "scratch" / "repo"
        git(self.tmp, "clone", "-q", str(self.origin), str(repo))
        age(task_dir / "scratch", 9)
        git(repo, "status")  # writes the index for the new file times, so prune's own git does not
        age(repo / ".git", 9)
        dry = self.run_prune(self.id)
        self.assertEqual((dry["repos"], dry["trees"], dry["trees_kept"]), (1, 1, {}), dry)
        self.assertGreater(dry["tree_bytes_after_checkouts"], 0)
        out = self.run_prune(self.id, "--apply")
        self.assertEqual((out["deleted"], out["trees_deleted"], out["errors"]), (1, 1, 0), out)

    def test_second_run_is_a_no_op(self):
        self.fixture()
        self.run_prune("--terminal", "--apply")
        before = self.snapshot()
        out = self.run_prune("--terminal", "--apply")
        self.assertEqual((out["deleted"], out["trees_deleted"], out["errors"], out["trees"]),
                         (0, 0, 0, 0), out)
        self.assertEqual(self.snapshot(), before)

    def test_recent_live_and_non_terminal_tasks_keep_their_trees(self):
        recent = self.fixture(ended_days_ago=6)
        busy_id, running_id, active_id = "b" * 16, "c" * 16, "d" * 16
        busy = self.task(busy_id, ended_days_ago=8)
        busy_work = self.work / busy_id / "1"
        busy_work.mkdir(parents=True)
        record = json.loads((busy / "task.json").read_text())
        record["attempts"] = [{"number": 1, "execution_context": {"work_root": str(busy_work)}}]
        (busy / "task.json").write_text(json.dumps(record))
        holder = subprocess.Popen(["sleep", "30"], cwd=busy_work)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        running = self.task(running_id, state="running", ended_days_ago=30)
        active = self.task(active_id, ended_days_ago=10)
        record = json.loads((active / "task.json").read_text())
        record["history"].append({"at": datetime.now(timezone.utc).isoformat(), "state": "accepted",
                                  "note": "merged two days after acceptance"})
        (active / "task.json").write_text(json.dumps(record))
        trees = [self.write(d / "scratch" / "x.txt", "x\n").parent
                 for d in (busy, running, active)] + [recent / "scratch"]
        for tree in trees + [busy_work]:
            age(tree, 40)
        out = self.run_prune("--terminal", "--apply")
        self.assertEqual(out["skipped"], {"busy": 1, "not-terminal": 1})
        self.assertEqual((out["trees_deleted"], out["trees"]), (0, 0), out)
        for tree in trees + [busy_work]:
            self.assertTrue(tree.exists(), tree)

    def test_recently_written_tree_stays(self):
        task_dir = self.fixture()
        self.write(task_dir / "tmp" / "fresh.txt", "written today\n")
        out = self.run_prune(self.id, "--apply")
        self.assertEqual(out["trees_kept"], {"recent-change": 1})
        self.assertTrue((task_dir / "tmp" / "data.csv").exists())

    def test_record_directories_stay(self):
        task_dir = self.task(self.id, ended_days_ago=8)
        records = [self.write(task_dir / name / "r.json", "{}\n") for name in
                   ("inbox", "placement-1", "placement-retired-1", "plan-agent-1", "plan-3",
                    "transcripts", "controller-evidence", "pruned", "kept", "evidence", "macos-evidence-1", "evidence-2")]
        for record in records:
            age(record.parent, 20)
        out = self.run_prune(self.id, "--apply")
        self.assertEqual((out["trees"], out["trees_deleted"]), (0, 0), out)
        for record in records:
            self.assertTrue(record.exists(), record)

    def test_cited_checkout_goes(self):
        task_dir = self.task(self.id)
        repo = self.clone(task_dir)
        (task_dir / "envelope-1.json").write_text(json.dumps({"artifacts": [str(repo / "a.txt")]}))
        out = self.run_prune(self.id, "--apply")
        self.assertEqual((out["deleted"], out["errors"]), (1, 0), out)
        self.assertFalse(repo.exists() or (task_dir / "kept").exists())

    def test_work_root_checkout_and_scratch_are_reclaimed(self):
        self.fixture()
        work = self.work / self.id / "1"
        git(self.tmp, "clone", "-q", str(self.origin), str(work / "repo"))
        age(work, 9)
        out = self.run_prune(self.id, "--apply")
        self.assertEqual((out["deleted"], out["trees_deleted"], out["errors"]), (1, 3, 0), out)
        self.assertFalse(work.exists())

    def test_unsaved_work_in_a_due_tree_is_saved_before_the_tree_goes(self):
        task_dir = self.scratch_task()
        repo = task_dir / "scratch" / "repo"
        git(self.tmp, "clone", "-q", str(self.origin), str(repo))
        (repo / "a.txt").write_text("changed\n")
        (repo / "new.txt").write_text("untracked\n")
        age(task_dir / "scratch", 9)
        stays = self.run_prune(self.id, "--apply", "--unsaved-after-days", "30")
        self.assertEqual((stays["trees_deleted"], stays["trees_kept"]), (0, {"holds-checkout": 1}), stays)
        self.assertEqual((repo / "a.txt").read_text(), "changed\n")
        out = self.run_prune(self.id, "--apply")
        self.assertEqual((out["deleted"], out["trees_deleted"], out["errors"]), (1, 1, 0), out)
        saved = task_dir / "pruned" / "scratch" / "repo"
        self.assertIn("+changed", (saved / "tracked.diff").read_text())
        self.assertEqual((saved / "untracked.txt").read_text(), "new.txt\n")

    def bare_with_worktree(self, bare, worktree):
        """A bare clone that knows what was pushed, and a worktree of it on branch fix/x."""
        git(self.tmp, "clone", "-q", "--bare", str(self.origin), str(bare))
        git(bare, "fetch", "-q", str(self.origin), "+refs/heads/*:refs/remotes/origin/*")
        worktree.parent.mkdir(parents=True, exist_ok=True)
        git(bare, "worktree", "add", "-q", "-b", "fix/x", str(worktree))

    def age_all(self, bare, worktree):
        for tree in (bare.parent, worktree):
            age(tree, 9)
        git(worktree, "status")  # writes the index, kept in the bare repository, for the new file times
        age(bare / "worktrees", 8)

    def commit(self, repo, name):
        (repo / name).write_text("only here\n")
        git(repo, "add", name)
        git(repo, "commit", "-qm", name)

    def restored(self, bundle, ref, name):
        """Content of name at ref, read from a fresh clone that fetched it from the bundle."""
        with tempfile.TemporaryDirectory(dir=self.tmp) as fresh:
            git(self.tmp, "clone", "-q", str(self.origin), fresh + "/c")
            git(fresh + "/c", "fetch", "-q", str(bundle), ref)
            return git(fresh + "/c", "show", "FETCH_HEAD:" + name)

    def test_work_only_a_bare_repository_holds_is_saved_with_its_worktree(self):
        # The bare repository is no checkout: it goes with its tree, so its worktree saves for it.
        def on_the_branch(worktree):
            self.commit(worktree, "new.txt")

        def on_another_branch(worktree):
            git(worktree, "switch", "-q", "-c", "other")
            self.commit(worktree, "new.txt")
            git(worktree, "switch", "-q", "fix/x")

        def stashed(worktree):
            (worktree / "a.txt").write_text("only here\n")
            git(worktree, "stash")

        def tagged(worktree):
            git(worktree, "switch", "-q", "--detach")
            self.commit(worktree, "new.txt")
            git(worktree, "tag", "keep-me")
            git(worktree, "switch", "-q", "fix/x")
        branch = (on_the_branch, "refs/heads/fix/x", "new.txt")
        for n, ((make, ref, name), where) in enumerate((
                (branch, "task"), ((on_another_branch, "refs/heads/other", "new.txt"), "task"),
                ((stashed, "refs/stash", "a.txt"), "task"), ((tagged, "refs/tags/keep-me", "new.txt"), "task"),
                (branch, "work area under an earlier base"), (branch, "other task"),
                (branch, "other task's work area"))):
            with self.subTest(make.__name__, bare_repository_in=where):
                task_dir, elsewhere = self.aged_task(f"{n:016x}"), where.startswith("other")
                holder = self.aged_task(f"f{n:015x}") if elsewhere else task_dir
                tree = holder / "scratch"
                if "work area" in where:
                    base = self.work if elsewhere else self.tmp / "earlier"
                    tree = base / holder.name / "1"
                    record = json.loads((holder / "task.json").read_text())
                    record["attempts"] = [{"number": 1, "execution_context": {"work_root": str(tree)}}]
                    (holder / "task.json").write_text(json.dumps(record))
                bare, worktree = tree / "repo.git", task_dir / "out" / "wt"
                bare.parent.mkdir(parents=True)
                self.bare_with_worktree(bare, worktree)
                make(worktree)
                self.age_all(bare, worktree)
                runs = [self.run_prune("--terminal", "--apply") for _ in range(1 + elsewhere)]
                # Another task may come first; its bare repository then waits for the worktree to go.
                self.assertEqual([sum(r[k] for r in runs) for k in ("deleted", "trees_deleted", "errors")],
                                 [1, 2, 0], runs)
                self.assertFalse(bare.exists() or worktree.exists())
                bundle = task_dir / "pruned" / "out" / "wt" / "unpushed.bundle"
                self.assertTrue(bundle.exists(), "unpushed work went without being saved")
                self.assertEqual(self.restored(bundle, ref, name), "only here\n")

    def test_worktree_of_a_bare_repository_with_nothing_unsaved_goes_unsaved(self):
        task_dir = self.aged_task()
        (task_dir / "scratch").mkdir()
        self.bare_with_worktree(task_dir / "scratch" / "repo.git", task_dir / "out" / "wt")
        self.age_all(task_dir / "scratch" / "repo.git", task_dir / "out" / "wt")
        dry = self.run_prune(self.id)
        self.assertEqual((dry["repos"], dry["save"], dry["trees"]), (1, 0, 2), dry)
        out = self.run_prune(self.id, "--apply")
        self.assertEqual((out["deleted"], out["trees_deleted"], out["errors"]), (1, 2, 0), out)
        self.assertFalse((task_dir / "pruned").exists())

    def test_bare_repository_whose_worktree_is_already_gone_goes(self):
        task_dir = self.aged_task()
        (task_dir / "scratch").mkdir()
        bare, worktree = task_dir / "scratch" / "repo.git", self.tmp / "elsewhere"
        self.bare_with_worktree(bare, worktree)
        self.age_all(bare, worktree)
        worktree.rename(self.tmp / "renamed")  # git still lists it until `git worktree prune`
        out = self.run_prune(self.id, "--apply")
        self.assertEqual((out["trees_deleted"], out["trees_kept"], out["errors"]), (1, {}, 0), out)

    def test_worktree_of_a_checkout_leaves_its_branches_to_the_checkout(self):
        task_dir = self.task(self.id)
        main = self.clone(task_dir)
        git(main, "worktree", "add", "-q", "--detach", str(task_dir / "attempt-1" / "wt"))
        self.commit(main, "new.txt")
        out = self.run_prune(self.id, "--apply")
        self.assertEqual(out["kept"], {"unsaved-recent": 1, "shares-kept-repo": 1}, out)

    def test_bare_repository_stays_while_a_worktree_of_it_does(self):
        for n, outside in enumerate((False, True)):
            with self.subTest(outside=outside):
                task_dir = self.aged_task(f"{n:016x}")
                bare = task_dir / "scratch" / "repo.git"
                worktree = self.tmp / "elsewhere" if outside else task_dir / "out" / "wt"
                bare.parent.mkdir()
                self.bare_with_worktree(bare, worktree)
                self.commit(worktree, "new.txt")
                git(bare, "worktree", "lock", str(worktree))  # git refuses to remove it
                self.age_all(bare, worktree)
                for option in ((), ("--apply",)):
                    out = self.run_prune(task_dir.name, *option, ok=outside or not option)
                    self.assertEqual(out["trees_kept"].get("has-worktrees"), 1 if outside or option else None, out)
                self.assertEqual(git(worktree, "show", "HEAD:new.txt"), "only here\n")

    def test_checkouts_and_caches_in_an_evidence_directory_stay(self):
        task_dir = self.aged_task()
        kept = []
        for name in ("evidence", "macos-evidence-1"):
            repo = task_dir / name / "repro"
            git(self.tmp, "clone", "-q", str(self.origin), str(repo))
            kept += [self.write(repo / "result.txt", "untracked evidence\n"),
                     self.write(task_dir / name / "node_modules" / "x.js", "x\n")]
            cache = self.write(task_dir / name / "cache" / "CACHEDIR.TAG", "")
            cache.write_bytes(self.module().CACHEDIR_SIGNATURE)
            kept.append(cache)
            age(task_dir / name, 9)
        out = self.run_prune(self.id, "--apply")
        self.assertEqual((out["deleted"], out["trees_deleted"], out["kept"], out["errors"]), (0, 0, {}, 0), out)
        self.assertEqual([p for p in kept if not p.exists()], [])

    def test_frozen_inventory_dry_run(self):
        self.aged_task()
        inventory = self.tmp / "inventory"
        inventory.mkdir()
        (inventory / "source-root").write_text("/nonexistent-live-ledger\n")
        old = (datetime.now(timezone.utc) - timedelta(days=9)).timestamp()
        (inventory / (self.id + ".tsv")).write_text(
            f"d\t4096\t8\t{old}\tscratch\n"
            f"f\t5000\t16\t{old}\tscratch/r.md\n"
            f"f\t9\t8\t{old}\ttask.json\n"
            f"d\t4096\t8\t{old}\tclone\n"
            f"d\t4096\t8\t{old}\tclone/.git\n")
        out = self.run_prune("--terminal", "--inventory", str(inventory), "--verbose")
        self.assertEqual((out["trees"], out["tree_bytes"]), (1, 16 * 512), out)
        self.assertEqual(out["trees_kept"], {"holds-checkout": 1})
        self.assertEqual({t["path"] for t in out["results"][0]["trees"]},
                         {f"/nonexistent-live-ledger/{self.id}/{name}" for name in ("scratch", "clone")})
        refused = subprocess.run([sys.executable, str(SCRIPT), "--terminal", "--apply", "--inventory",
                                  str(inventory)], env=self.env, capture_output=True, text=True)
        self.assertEqual(refused.returncode, 2)

    def test_kept_files_are_not_walked_for_checkouts(self):
        if os.geteuid() == 0:
            self.skipTest("root opens every directory")
        task_dir = self.task(self.id)
        repo = self.clone(task_dir)
        beside = self.write(task_dir / "kept-out" / "node_modules" / "x.js", "x\n")
        closed = task_dir / "kept" / "closed"
        closed.mkdir(parents=True)
        closed.chmod(0o000)
        self.addCleanup(closed.chmod, 0o700)
        out = self.run_prune(self.id, "--apply")
        self.assertEqual((out["deleted"], out["errors"]), (2, 0), out)
        self.assertFalse(repo.exists() or beside.exists())

    def test_a_borrower_under_either_root_protects_its_source(self):
        for home, away in ((self.root, self.work), (self.work, self.root)):
            with self.subTest(str(home)):
                self.id = ("a" if home == self.root else "b") * 16
                task_dir = self.task(self.id)
                source = self.clone(task_dir, "source")
                borrower = away / ("9" * 16) / "1" / f"borrower-{self.id[0]}"
                borrower.parent.mkdir(parents=True, exist_ok=True)
                git(self.tmp, "clone", "-q", "--shared", str(source), str(borrower))
                out = self.run_prune(self.id, "--apply")
                self.assertEqual(out["kept"], {"alternates-source": 1}, out)
                self.assertTrue(source.exists())
                if home == self.root:
                    borrower.rename(self.tmp / "away")  # gone: the same source may now go
                    self.assertEqual(self.run_prune(self.id, "--apply")["deleted"], 1)


ERRNO_ENOSPC = 28


class TreeRemovalTest(WorkerTreeTest):
    """What remove_trees refuses, and what it leaves on disk when it is refused or killed."""

    ASIDE = ".pruning-20261220T000000Z-scratch"

    def decisions(self, result):
        return [t["decision"] for t in result["trees"]]

    def before_rename(self, action):
        """Patch: action(tree) runs after the tree's survey, just before it is renamed aside."""
        prune, original, done = self.module(), os.rename, []

        def rename(src, dst, **kwargs):
            if not done:
                done.append(src)
                action(Path(src))
            return original(src, dst, **kwargs)
        return mock.patch.object(prune.os, "rename", rename)

    def hold(self, directory):
        """A live process working in directory."""
        holder = subprocess.Popen(["sleep", "60"], cwd=directory)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)

    def test_n1_intent_is_on_disk_before_a_tree_goes(self):
        prune = self.module()
        task_dir = self.aged_task()
        self.write(task_dir / "scratch" / "x.txt", "x\n")
        age(task_dir / "scratch", 9)
        seen = []
        original = prune.shutil.rmtree

        def watched(path, *rest, **kwargs):
            seen.append([json.loads(p.read_text()) for p in task_dir.glob("pruned-*.json")])
            return original(path, *rest, **kwargs)

        prune.shutil.rmtree = watched
        self.addCleanup(setattr, prune.shutil, "rmtree", original)
        result = self.prune_in_process(task_dir)
        self.assertEqual(result["trees_deleted"], [str(task_dir / "scratch")], result)
        self.assertEqual(len(seen), 1)
        self.assertEqual(len(seen[0]), 1, "no prune record existed when the tree was removed")
        self.assertIn(str(task_dir / "scratch"), json.dumps(seen[0][0]))
        final = json.loads(next(task_dir.glob("pruned-*.json")).read_text())
        self.assertEqual(final["trees_deleted"], [str(task_dir / "scratch")])

    def test_n1_failed_final_record_still_reports_the_deletion(self):
        prune = self.module()
        task_dir = self.aged_task()
        self.write(task_dir / "scratch" / "x.txt", "x\n")
        age(task_dir / "scratch", 9)
        removed = []
        original_rmtree, original_write = prune.shutil.rmtree, Path.write_text

        def rmtree(path, *rest, **kwargs):
            removed.append(path)
            return original_rmtree(path, *rest, **kwargs)

        def write_text(path, *rest, **kwargs):
            if "pruned-" in path.name and removed:  # the disk fills after the tree went
                raise OSError(ERRNO_ENOSPC, "No space left on device")
            return original_write(path, *rest, **kwargs)

        prune.shutil.rmtree = rmtree
        Path.write_text = write_text
        self.addCleanup(setattr, prune.shutil, "rmtree", original_rmtree)
        self.addCleanup(setattr, Path, "write_text", original_write)
        result = self.prune_in_process(task_dir)
        Path.write_text = original_write
        self.assertFalse((task_dir / "scratch").exists())
        self.assertEqual(result["trees_deleted"], [str(task_dir / "scratch")], result)
        self.assertTrue(result["errors"], result)
        self.assertEqual(list(task_dir.glob(".*.tmp")), [])

    def test_n3_a_write_by_path_after_the_last_survey_is_not_removed(self):
        prune = self.module()
        task_dir = self.aged_task()
        self.write(task_dir / "scratch" / "x.txt", "x\n")
        age(task_dir / "scratch", 9)
        late = task_dir / "scratch" / "late.txt"
        original = prune.shutil.rmtree

        def writer_first(path, *rest, **kwargs):
            # Another process writes by path between the last survey and the removal.
            late.parent.mkdir(parents=True, exist_ok=True)
            late.write_text("written after the last survey\n")
            return original(path, *rest, **kwargs)

        prune.shutil.rmtree = writer_first
        self.addCleanup(setattr, prune.shutil, "rmtree", original)
        self.prune_in_process(task_dir)
        self.assertTrue(late.exists(), "a write by path went with the tree")
        self.assertEqual(late.read_text(), "written after the last survey\n")
        self.assertEqual(list(task_dir.glob(".pruning-*")), [])

    def test_tree_changed_since_its_survey_is_put_back(self):
        task_dir = self.scratch_task()
        with self.before_rename(lambda tree: (tree / "late.txt").write_text("new work\n")):
            result = self.prune_in_process(task_dir)
        self.assertEqual(self.decisions(result), ["changed-since-inspection"], result)
        self.assertTrue(result["errors"])
        self.assertTrue((task_dir / "scratch" / "late.txt").exists(), "not put back")
        self.assertEqual((task_dir / "scratch" / "late.txt").read_text(), "new work\n")
        self.assertTrue((task_dir / "scratch" / "sub" / "x.txt").exists())

    def test_tree_that_became_unreadable_or_a_link_is_put_back(self):
        if os.geteuid() == 0:
            self.skipTest("root opens every directory")
        away = self.tmp / "away"

        def unreadable(tree):
            (tree / "sub").chmod(0o000)
            self.addCleanup((tree / "sub").chmod, 0o700)

        def linked(tree):
            subprocess.run(["mv", str(tree), str(away)], check=True)
            tree.symlink_to(away)
        for n, change in enumerate((unreadable, linked)):
            with self.subTest(change.__name__):
                task_dir = self.scratch_task(f"{n:016x}")
                with self.before_rename(change):
                    result = self.prune_in_process(task_dir)
                self.assertEqual(self.decisions(result), ["changed-since-inspection"], result)
                self.assertTrue((task_dir / "scratch").exists())
        self.assertEqual((away / "sub" / "x.txt").read_text(), "x\n")

    def test_tree_a_process_works_in_stays(self):
        held = self.scratch_task()
        self.hold(held / "scratch" / "sub")
        self.assertEqual(self.decisions(self.prune_in_process(held)), ["in-use"])
        entered = self.scratch_task("a" * 16)
        with self.before_rename(lambda tree: self.hold(tree / "sub")):
            result = self.prune_in_process(entered)
        self.assertEqual(self.decisions(result), ["changed-since-inspection"], result)
        for task_dir in (held, entered):
            self.assertEqual((task_dir / "scratch" / "sub" / "x.txt").read_text(), "x\n")

    def test_a_process_that_enters_a_tree_while_its_removal_waits_for_the_cap_keeps_it(self):
        """review G3: the last look comes after the wait for the run's cap of eight."""
        prune = self.module()
        task_dir = self.scratch_task()
        waiting, go = threading.Event(), threading.Event()

        class Cap:
            """The run's cap, full until the test lets the removal through."""
            def __enter__(self):
                waiting.set()
                go.wait(30)

            def __exit__(self, *exc):
                return False
        results = []
        with mock.patch.object(prune, "REMOVALS", Cap()):
            worker = threading.Thread(target=lambda: results.append(self.prune_in_process(task_dir)))
            worker.start()
            self.assertTrue(waiting.wait(30), "the removal never waited for the cap")
            # Whatever name the tree has while it waits, a process starts working in it.
            where = [p for p in task_dir.iterdir() if p.name == "scratch" or p.name.startswith(".pruning-")]
            self.assertEqual(len(where), 1, where)
            self.hold(where[0] / "sub")
            go.set()
            worker.join(60)
        self.assertEqual(self.decisions(results[0]), ["changed-since-inspection"], results)
        self.assertEqual((task_dir / "scratch" / "sub" / "x.txt").read_text(), "x\n")

    def test_checkouts_stay_when_a_process_works_there_or_the_list_is_unreadable(self):
        prune = self.module()
        held, unknown = self.aged_task(), self.aged_task("a" * 16)
        repos = [self.clone(held), self.clone(unknown)]
        self.hold(repos[0])  # it came after main() looked for busy tasks
        results = [self.prune_in_process(held)]
        with mock.patch.object(prune, "live_cwds", return_value=None):
            results.append(self.prune_in_process(unknown))
        for repo, result in zip(repos, results):
            self.assertEqual(result["deleted"], [])
            self.assertIn("in use at removal time", [e["error"] for e in result["errors"]])
            self.assertTrue((repo / "a.txt").exists())

    def test_a_tree_stays_when_its_checkout_could_not_be_removed(self):
        task_dir = self.scratch_task()
        repo = task_dir / "scratch" / "repo"
        git(self.tmp, "clone", "-q", str(self.origin), str(repo))
        age(task_dir / "scratch", 9)
        with mock.patch.object(self.module(), "remove", lambda *args: "refused"):
            result = self.prune_in_process(task_dir)
        self.assertEqual((result["deleted"], self.decisions(result)), ([], ["holds-checkout"]), result)
        self.assertTrue((repo / "a.txt").exists())

    def test_trees_stay_when_the_process_list_cannot_be_read(self):
        prune = self.module()
        for n, (answers, decision) in enumerate((([set(), None, None], "in-use"),
                                                 ([set(), set(), None], "changed-since-inspection"))):
            with self.subTest(decision):
                task_dir = self.scratch_task(f"{n:016x}")
                with mock.patch.object(prune, "live_cwds", side_effect=answers):
                    result = self.prune_in_process(task_dir)
                self.assertEqual(self.decisions(result), [decision], result)
                self.assertTrue((task_dir / "scratch" / "sub" / "x.txt").exists())

    def test_unreadable_tree_stays(self):
        if os.geteuid() == 0:
            self.skipTest("root opens every directory")
        prune = self.module()
        task_dir = self.scratch_task()
        closed = task_dir / "scratch" / "sub"
        closed.chmod(0o000)
        self.addCleanup(closed.chmod, 0o700)
        with mock.patch.object(prune, "scan", lambda *args: ([], [])):  # find fails on it first
            result = self.prune_in_process(task_dir)
        self.assertEqual(self.decisions(result), ["walk-error"], result)
        self.assertTrue(closed.exists())

    def test_a_tree_with_a_mount_below_is_refused_before_and_after_the_rename(self):
        prune = self.module()
        original = prune.Disk.entries
        for n, (when, decision) in enumerate((("scratch", "refused-by-path-guard"),
                                              (".pruning-", "changed-since-inspection"))):
            with self.subTest(when):
                task_dir = self.scratch_task(f"{n:016x}")

                def mounted(disk, tree, when=when):
                    device = os.lstat(tree).st_dev + (tree.name.startswith(when))
                    return [(*r[:5], device) if r[1] == "d" else r for r in original(disk, tree)]
                # The fingerprint must not be what notices: only the device gate may.
                real = prune.tree_survey
                with mock.patch.object(prune.Disk, "entries", mounted), mock.patch.object(
                        prune, "tree_survey", lambda *a: dict(real(*a), fingerprint="same")):
                    result = self.prune_in_process(task_dir)
                self.assertEqual(self.decisions(result), [decision], result)
                self.assertEqual((task_dir / "scratch" / "sub" / "x.txt").read_text(), "x\n")

    def test_a_tree_that_is_itself_a_mount_is_refused(self):
        prune = self.module()
        task_dir = self.scratch_task()
        entries, lstat = prune.Disk.entries, os.lstat

        def other_device(path, **kwargs):
            st = lstat(path, **kwargs)
            if str(path).endswith("scratch"):
                return os.stat_result((*st[:2], st.st_dev + 1, *st[3:]))
            return st
        with mock.patch.object(prune.os, "lstat", other_device), mock.patch.object(
                prune.Disk, "entries", lambda disk, tree: [(*r[:5], r[5] + 1) for r in entries(disk, tree)]):
            result = self.prune_in_process(task_dir)
        self.assertEqual(self.decisions(result), ["refused-by-path-guard"], result)
        self.assertTrue((task_dir / "scratch" / "sub" / "x.txt").exists())

    def killed(self, patch):
        """Run the CLI in a child that applies patch (source text) first; it must die by SIGKILL."""
        self.settle_blocks()
        code = ("import os, signal, sys\nsys.path.insert(0, sys.argv[1])\nimport prune\n"
                "def die():\n    os.kill(os.getpid(), signal.SIGKILL)\n" + patch +
                "\nsys.argv = ['prune.py', '--terminal', '--apply']\nsys.exit(prune.main())\n")
        result = subprocess.run([sys.executable, "-c", code, str(SCRIPT.parent)], env=self.env,
                                text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr + result.stdout)

    def test_a_killed_removal_is_finished_by_the_next_run(self):
        kills = {"renamed, nothing removed": "prune.shutil.rmtree = lambda *args, **kwargs: die()\n",
                 "partly removed": ("real, gone = os.unlink, []\n"
                                    "def unlink(path, *rest, **kwargs):\n"
                                    "    real(path, *rest, **kwargs)\n"
                                    "    gone.append(path)\n"
                                    "    if len(gone) == 3: die()\n"
                                    "os.unlink = unlink\n")}
        for n, (name, patch) in enumerate(kills.items()):
            with self.subTest(name):
                task_dir = self.aged_task(f"{n:016x}")
                for i in range(6):
                    self.write(task_dir / "scratch" / f"d{i}" / "note.txt", f"{i}\n")
                age(task_dir / "scratch", 9)
                records = self.records(task_dir)
                self.killed(patch)
                aside = list(task_dir.glob(".pruning-*-scratch"))
                self.assertEqual(len(aside), 1, "the kill came before the tree was renamed aside")
                self.assertEqual(len(list(aside[0].rglob("note.txt"))), 6 if n == 0 else 3)
                out = self.run_prune("--terminal", "--apply")
                self.assertEqual((out["trees_deleted"], out["errors"]), (1, 0), out)
                self.assertEqual([p.name for p in task_dir.iterdir() if "scratch" in p.name], [])
                self.assertEqual(self.records(task_dir), records)
                before = self.snapshot()
                again = self.run_prune("--terminal", "--apply")
                self.assertEqual((again["trees"], again["trees_deleted"], again["errors"]), (0, 0, 0), again)
                self.assertEqual(self.snapshot(), before)

    def test_a_tree_left_aside_keeps_every_protection(self):
        def changed(tree):
            (tree / "late.txt").write_text("written through an open directory\n")

        def checkout(tree):
            git(self.tmp, "clone", "-q", str(self.origin), str(tree / "repo"))
            (tree / "repo" / "a.txt").write_text("unsaved\n")
            age(tree, 9)
        for n, (change, reason) in enumerate(((changed, "recent-change"), (checkout, "holds-checkout"))):
            with self.subTest(reason):
                task_dir = self.scratch_task(f"{n:016x}")
                aside = (task_dir / "scratch").rename(task_dir / self.ASIDE)
                change(aside)
                out = self.run_prune(task_dir.name, "--apply", "--unsaved-after-days", "30")
                self.assertEqual((out["trees_deleted"], out["trees_kept"]), (0, {reason: 1}), out)
                self.assertTrue((aside / "sub" / "x.txt").exists())
        held = self.scratch_task("a" * 16)
        aside = (held / "scratch").rename(held / self.ASIDE)
        self.hold(aside)
        self.assertEqual(self.run_prune("a" * 16, "--apply")["skipped"], {"busy": 1})
        self.assertTrue((aside / "sub" / "x.txt").exists())

    def test_a_tree_left_aside_stays_while_a_repository_borrows_from_it(self):
        other = self.task("f" * 16, state="running")
        cases = ((["--bare"], self.ASIDE, "before"), (["--bare"], self.ASIDE, "after"),
                 (["--bare"], ".pruning-20261221T000000Z-" + self.ASIDE, "before"), ([], self.ASIDE, "before"))
        for n, (kind, left_as, cloned) in enumerate(cases):
            with self.subTest(kind=kind, left_as=left_as, cloned=cloned):
                task_dir = self.scratch_task(f"{n:016x}")
                tree, aside = task_dir / "scratch", task_dir / left_as
                git(self.tmp, "clone", "-q", *kind, str(self.origin), str(tree / "lib"))
                age(tree, 9)
                if cloned == "after":
                    tree.rename(aside)
                borrower = other / "attempt-1" / f"borrower{n}"
                borrower.parent.mkdir(exist_ok=True)
                git(self.tmp, "clone", "-q", "--shared",
                    str((tree if cloned == "before" else aside) / "lib"), str(borrower))
                if cloned == "before":
                    tree.rename(aside)
                out = self.run_prune(task_dir.name, "--apply")
                self.assertEqual((out["deleted"], out["trees_deleted"]), (0, 0), out)
                self.assertEqual(out["trees_kept"], {"lends-objects": 1}, out)
                if cloned == "before":
                    aside.rename(tree)
                git(borrower, "fsck")  # raises when an object is missing


class BorrowScanTest(PruneTest):
    """The borrowed-object scan finds what the old whole-root find found, without listing plain trees."""

    OLD_FIND = ["find", "{root}", "(", "-name", "node_modules", "-o", "-path", "*/objects/pack",
                "-o", "-path", "*/objects/[0-9a-f][0-9a-f]", ")", "-type", "d", "-prune", "-o",
                "-type", "f", "(", "-path", "*/objects/info/alternates", "-o", "-path", "*.git/config",
                ")", "-print"]

    def borrowed(self, **kwargs):
        sys.path.insert(0, str(SCRIPT.parent))
        import prune
        return prune.borrowed_object_dirs(self.root, **kwargs)

    def old_files(self):
        argv = [a.format(root=self.root) for a in self.OLD_FIND]
        return set(subprocess.run(argv, capture_output=True, text=True, check=True).stdout.split())

    def new_files(self):
        sys.path.insert(0, str(SCRIPT.parent))
        import prune
        seen = []
        real_run = subprocess.run

        def spy(argv, *args, **kwargs):
            if argv[0] == "find":
                seen.append(argv)
            return real_run(argv, *args, **kwargs)

        with mock.patch.object(prune.subprocess, "run", spy):
            prune.borrowed_object_dirs(self.root)
        self.assertEqual(len(seen), 1, seen)
        return set(real_run(seen[0], capture_output=True, text=True, check=True).stdout.split())

    def bulk(self, directory, dirs=30, files=10):
        """A large subtree that holds no repository: leaf directories full of files."""
        for n in range(dirs):
            leaf = directory / f"d{n % 5}" / f"leaf{n}"
            leaf.mkdir(parents=True, exist_ok=True)
            for f in range(files):
                (leaf / f"f{f}.txt").write_text("x\n")

    def lend(self, task_dir, where, source=None):
        source = source or self.clone(task_dir, "checkout")
        borrower = task_dir / "attempt-1" / where
        borrower.parent.mkdir(parents=True, exist_ok=True)
        git(self.tmp, "clone", "-q", "--shared", str(source), str(borrower))
        return source, borrower

    def objects(self, source):
        return (source / ".git" / "objects").resolve()

    def test_large_plain_subtree_is_not_listed(self):
        if os.geteuid() == 0:
            self.skipTest("root opens every directory")
        task_dir = self.task("a" * 16)
        source, _ = self.lend(task_dir, "shared")
        plain = self.task("b" * 16, state="running") / "attempt-1" / "plain-copy"
        self.bulk(plain)
        leaves = [d for d in plain.glob("*/leaf*")]
        for leaf in leaves:
            leaf.chmod(0o000)  # opening one fails; the old find stopped on it
        self.addCleanup(lambda: [leaf.chmod(0o700) for leaf in leaves])
        self.assertEqual(self.borrowed(), {self.objects(source): "alternates-source"})
        out = self.run_prune("a" * 16, "--apply")
        self.assertEqual(out["kept"].get("alternates-source"), 1, out)

    def test_same_files_as_the_old_find_on_a_mixed_root(self):
        task_dir = self.task("a" * 16)
        source, _ = self.lend(task_dir, "shared")
        self.lend(task_dir, "a/b/c/d/e/f/g/h/deep", source)  # (a) no depth limit
        nested_parent = self.clone(task_dir, "outer")
        git(self.tmp, "clone", "-q", "--shared", str(source), str(nested_parent / "inner"))  # (b)
        bare = task_dir / "attempt-1" / "mirror.git"
        git(self.tmp, "clone", "-q", "--shared", "--bare", str(source), str(bare))
        parent = task_dir / "attempt-1" / "parent"
        git(self.tmp, "init", "-q", str(parent))
        git(self.tmp, "clone", "-q", "--shared", "--bare", str(source), str(parent / ".git" / "modules" / "sub"))
        self.bulk(task_dir / "attempt-1" / "plain-copy")
        old = self.old_files()
        self.assertGreaterEqual(len(old), 5, old)
        self.assertEqual(self.new_files(), old)
        self.assertEqual(self.borrowed(), {self.objects(source): "alternates-source"})

    def test_clone_far_below_the_root_still_protects_its_source(self):
        task_dir = self.task("a" * 16)
        source, _ = self.lend(task_dir, "a/b/c/d/e/f/g/h/i/deep")
        out = self.run_prune("a" * 16, "--apply")
        self.assertEqual(out["kept"].get("alternates-source"), 1, out)
        self.assertTrue(source.exists())

    def test_clone_nested_in_another_work_tree_still_protects_its_source(self):
        task_dir = self.task("a" * 16)
        source = self.clone(task_dir, "checkout")
        outer = self.clone(task_dir, "outer")
        (outer / "vendor").mkdir()
        git(self.tmp, "clone", "-q", "--shared", str(source), str(outer / "vendor" / "inner"))
        self.assertEqual(self.borrowed(), {self.objects(source): "alternates-source"})
        out = self.run_prune("a" * 16, "--apply")
        self.assertEqual(out["kept"].get("alternates-source"), 1, out)
        self.assertTrue(source.exists())

    def test_unreadable_directory_that_may_hold_a_clone_refuses_the_prune(self):
        if os.geteuid() == 0:
            self.skipTest("root opens every directory")
        task_dir = self.task("a" * 16)
        source, _ = self.lend(task_dir, "shared")
        other = self.task("b" * 16, state="running") / "attempt-1" / "closed"
        (other / "sub").mkdir(parents=True)  # has a subdirectory, so it is listed
        other.chmod(0o000)
        self.addCleanup(other.chmod, 0o700)
        self.assertIsNone(self.borrowed())
        out = self.run_prune("a" * 16, "--apply", ok=False)
        self.assertEqual(out["status"], "error", out)
        self.assertTrue(source.exists())

    def test_prune_is_not_used_where_link_counts_do_not_count_subdirectories(self):
        if os.geteuid() == 0:
            self.skipTest("root opens every directory")
        sys.path.insert(0, str(SCRIPT.parent))
        import prune
        task_dir = self.task("a" * 16)
        self.lend(task_dir, "shared")
        leaf = task_dir / "attempt-1" / "plain" / "leaf"
        leaf.mkdir(parents=True)
        leaf.chmod(0o000)
        self.addCleanup(leaf.chmod, 0o700)
        with mock.patch.object(prune, "counts_subdirectories", lambda root: False):
            self.assertIsNone(prune.borrowed_object_dirs(self.root))
        self.assertIsNotNone(prune.borrowed_object_dirs(self.root))
        self.assertTrue(prune.counts_subdirectories(self.root))

    def test_submodule_alternates_source_stays(self):
        task_dir = self.task("a" * 16)
        source = self.clone(task_dir, "checkout")
        parent = task_dir / "attempt-1" / "parent"
        git(self.tmp, "init", "-q", str(parent))
        git(self.tmp, "clone", "-q", "--shared", "--bare", str(source), str(parent / ".git" / "modules" / "sub"))
        self.assertEqual(self.borrowed(), {self.objects(source): "alternates-source"})

    def test_bare_repository_without_a_git_suffix_is_found(self):
        task_dir = self.task("a" * 16)
        source = self.clone(task_dir, "checkout")
        git(self.tmp, "clone", "-q", "--shared", "--bare", str(source), str(task_dir / "attempt-1" / "mirror"))
        self.assertEqual(self.borrowed(), {self.objects(source): "alternates-source"})

    def test_bare_promisor_borrower_is_found(self):
        task_dir = self.task("a" * 16)
        source = self.clone(task_dir, "checkout")
        git(source, "config", "uploadpack.allowFilter", "true")
        partial = self.root / ("d" * 16) / "attempt-1" / "partial.git"
        self.task("d" * 16)
        git(self.tmp, "clone", "-q", "--bare", "--filter=blob:none", f"file://{source}", str(partial))
        self.assertEqual(self.borrowed().get(self.objects(source)), "promisor-source")


class GitDataTest(WorkerTreeTest):
    """A .git that holds no git data makes no checkout; one that git cannot read keeps itself
    and its repository, and says why."""

    def plain_shapes(self):
        gone = self.tmp / "gone" / ".git"

        def gitdir_file(directory):
            (directory / ".git").write_text(f"gitdir: {gone / 'worktrees' / 'copy'}\n")

        def dangling_symlink(directory):
            (directory / ".git").symlink_to(gone)

        def empty_directory(directory):
            for empty in ("objects/info", "objects/pack", "refs/heads", "refs/tags"):
                (directory / ".git" / empty).mkdir(parents=True)
            (directory / ".git" / "config").write_text("[core]\n\tbare = false\n")
        return {"gitdir file to nowhere": gitdir_file, "dangling symlink": dangling_symlink,
                "directory without objects or refs": empty_directory}

    def test_a_git_without_git_data_is_no_checkout_and_goes_with_its_tree(self):
        for n, (shape, make) in enumerate(self.plain_shapes().items()):
            with self.subTest(shape):
                task_dir = self.aged_task(f"{n:016x}")
                copy = task_dir / "scratch" / "copy"
                self.write(copy / "f.txt", "copied without its repository\n")
                make(copy)
                age(task_dir / "scratch", 9)
                dry = self.run_prune(task_dir.name)
                self.assertEqual((dry["kept"], dry["repos"], dry["trees"], dry["trees_kept"]),
                                 ({}, 0, 1, {}), dry)
                out = self.run_prune(task_dir.name, "--apply")
                self.assertEqual((out["kept"], out["trees_deleted"], out["errors"]), ({}, 1, 0), out)
                self.assertFalse(os.path.lexists(task_dir / "scratch"))

    def test_a_git_without_head_but_with_objects_or_refs_stays(self):
        def objects_only(dot):
            for name in ("HEAD", "packed-refs"):
                (dot / name).unlink(missing_ok=True)
            shutil.rmtree(dot / "refs")

        def refs_only(dot):
            for name in ("HEAD", "packed-refs"):
                (dot / name).unlink(missing_ok=True)
            shutil.rmtree(dot / "objects")
            (dot / "refs" / "heads" / "kept").write_text("0" * 40 + "\n")

        def packed_refs_only(dot):
            (dot / "HEAD").unlink()
            shutil.rmtree(dot / "objects")
            shutil.rmtree(dot / "refs")
            (dot / "packed-refs").write_text("0" * 40 + " refs/heads/kept\n")

        def pointer_only(dot):
            (dot / "HEAD").unlink()
            (dot / "packed-refs").unlink(missing_ok=True)
            shutil.rmtree(dot / "objects")
            shutil.rmtree(dot / "refs")
            (dot / "commondir").write_text("../../elsewhere/.git\n")
        for n, damage in enumerate((objects_only, refs_only, packed_refs_only, pointer_only)):
            with self.subTest(damage.__name__):
                task_dir = self.aged_task(f"{n:016x}")
                repo = task_dir / "scratch" / "repo"
                git(self.tmp, "clone", "-q", str(self.origin), str(repo))
                damage(repo / ".git")
                age(task_dir / "scratch", 9)
                out = self.run_prune(task_dir.name, "--apply")
                self.assertEqual((out["kept"], out["trees_kept"], out["trees_deleted"]),
                                 ({"git-error": 1}, {"holds-checkout": 1}, 0), out)
                self.assertTrue((repo / "a.txt").exists())

    def test_a_git_that_cannot_be_read_stays_a_checkout_with_its_tree(self):
        if os.geteuid() == 0:
            self.skipTest("root reads any file")

        def unreadable_file(dot):
            dot.write_text(f"gitdir: {self.tmp / 'gone'}\n")
            dot.chmod(0)
            self.addCleanup(dot.chmod, 0o600)

        def not_a_gitdir_file(dot):
            dot.write_text("these are notes, not a pointer to a repository\n")

        def socket(dot):
            subprocess.run([sys.executable, "-c", "import socket; socket.socket(socket.AF_UNIX).bind('.git')"],
                           cwd=dot.parent, check=True)

        def unreadable_objects(dot):
            closed = dot / "objects" / "ab"
            self.write(closed / ("c" * 38), "a loose object\n")
            closed.chmod(0)
            self.addCleanup(closed.chmod, 0o700)
        for n, make in enumerate((unreadable_file, not_a_gitdir_file, socket, unreadable_objects)):
            with self.subTest(make.__name__):
                task_dir = self.aged_task(f"{n:016x}")
                copy = task_dir / "scratch" / "copy"
                self.write(copy / "f.txt", "edited by hand\n")
                make(copy / ".git")
                age(task_dir / "scratch", 9)
                out = self.run_prune(task_dir.name, "--apply")
                self.assertEqual((out["kept"], out["trees_deleted"]), ({"git-error": 1}, 0), out)
                self.assertEqual((copy / "f.txt").read_text(), "edited by hand\n")

    def test_an_unreadable_linked_worktree_keeps_the_checkout_that_holds_its_commits(self):
        if os.geteuid() == 0:
            self.skipTest("root reads any file")

        def admin_head_gone(main, linked):
            (main / ".git" / "worktrees" / linked.name / "HEAD").unlink()  # its repository is still named

        def unreadable_git_file(main, linked):
            (linked / ".git").chmod(0)  # no repository can be named
            self.addCleanup((linked / ".git").chmod, 0o644)

        def admin_commondir_gone(main, linked):
            # Its .git names the admin directory, which is no repository (review G2, probe p2).
            (main / ".git" / "worktrees" / linked.name / "commondir").unlink()

        def admin_commondir_names_nowhere(main, linked):
            # review G2, probe p2b
            (main / ".git" / "worktrees" / linked.name / "commondir").write_text("../../../nowhere\n")
        for n, damage in enumerate((admin_head_gone, unreadable_git_file, admin_commondir_gone,
                                    admin_commondir_names_nowhere)):
            with self.subTest(damage.__name__):
                task_dir = self.task(f"{n:016x}")
                main = self.clone(task_dir, "main")  # clean and pushed: it goes unless something keeps it
                linked = task_dir / "attempt-2" / "linked"
                git(main, "worktree", "add", "-q", "--detach", str(linked))
                (linked / "a.txt").write_text("only here\n")
                git(linked, "commit", "-qam", "only on a detached HEAD")
                commit = git(linked, "rev-parse", "HEAD").strip()
                damage(main, linked)
                out = self.run_prune(task_dir.name, "--apply", "--verbose")
                kept = {Path(k["path"]).name: k["reason"] for k in out["results"][0]["kept"]}
                self.assertEqual(kept, {"linked": "git-error", "main": "shares-kept-repo"}, out)
                git(main, "cat-file", "-e", commit)

    def test_a_checkout_whose_repository_cannot_be_reached_keeps_its_edits_and_the_tasks_checkouts(self):
        """A target that exists but cannot be reached is not gone (review G1, probes p1 and p1b)."""
        if os.geteuid() == 0:
            self.skipTest("root searches any directory")

        def worktree_of(repo, place):
            git(repo, "worktree", "add", "-q", "--detach", str(place))

        def git_symlink_to(repo, place):
            place.mkdir(parents=True)
            (place / ".git").symlink_to(repo / ".git")
            (place / "a.txt").write_text("one\n")
        for n, make in enumerate((worktree_of, git_symlink_to)):
            with self.subTest(make.__name__):
                locked = self.tmp / f"outside-{n}" / "locked"  # neither the state root nor the work base
                repo = locked / "repo"
                git(self.tmp, "clone", "-q", str(self.origin), str(repo))
                task_dir = self.aged_task(f"{n:016x}")
                copy = task_dir / "scratch" / "copy"
                copy.parent.mkdir()
                make(repo, copy)
                (copy / "a.txt").write_text("one\nan edit only this checkout holds\n")
                other = task_dir / "other" / "clone"  # clean and pushed, in a tree of its own
                git(self.tmp, "clone", "-q", str(self.origin), str(other))
                age(task_dir / "scratch", 9)
                age(task_dir / "other", 9)
                locked.chmod(0)  # an I/O error or a mount gone away reads the same
                self.addCleanup(locked.chmod, 0o755)
                out = self.run_prune(task_dir.name, "--apply", "--verbose")
                locked.chmod(0o755)
                result = out["results"][0]
                kept = {Path(k["path"]).name: k["reason"] for k in result["kept"]}
                self.assertEqual(kept, {"copy": "git-error", "clone": "shares-kept-repo"}, out)
                self.assertEqual((result["deleted"], out["trees_deleted"]), ([], 0), out)
                self.assertEqual((copy / "a.txt").read_text(), "one\nan edit only this checkout holds\n")
                self.assertTrue((other / "a.txt").exists())

    def test_a_named_repository_frees_the_checkouts_that_do_not_share_it(self):
        """The other direction of review G2: a .git that leads to a repository names it, with or
        without commondir, so a clean checkout of another repository still goes."""
        if os.geteuid() == 0:
            self.skipTest("root reads any file")

        def separate_git_dir(task_dir):
            # An admin directory without commondir that is itself the repository.
            store = self.tmp / f"store-{task_dir.name}" / "x.git"
            co = task_dir / "attempt-1" / "co"
            store.parent.mkdir()
            co.parent.mkdir()
            git(self.tmp, "clone", "-q", "--separate-git-dir", str(store), str(self.origin), str(co))
            (store / "HEAD").unlink()
            return {"co": "git-error"}

        def worktree_admin_head_gone(task_dir):
            # An admin directory whose commondir leads to the repository.
            main = self.clone(task_dir, "main")
            linked = task_dir / "attempt-2" / "linked"
            git(main, "worktree", "add", "-q", "--detach", str(linked))
            (main / ".git" / "worktrees" / "linked" / "HEAD").unlink()
            return {"linked": "git-error", "main": "shares-kept-repo"}
        for n, make in enumerate((separate_git_dir, worktree_admin_head_gone)):
            with self.subTest(make.__name__):
                task_dir = self.task(f"{n:016x}")
                expected = make(task_dir)
                other = self.clone(task_dir, "other")
                out = self.run_prune(task_dir.name, "--apply", "--verbose")
                result = out["results"][0]
                kept = {Path(k["path"]).name: k["reason"] for k in result["kept"]}
                self.assertEqual((kept, result["deleted"]), (expected, [str(other)]), out)
                self.assertFalse(other.exists())

    def test_an_unreadable_checkout_keeps_itself_and_its_repository_and_says_why(self):
        task_dir = self.task(self.id)
        broken, clean, index, corrupt = (self.clone(task_dir, name) for name in ("broken", "clean", "index", "corrupt"))
        linked = task_dir / "attempt-1" / "linked"
        git(broken, "worktree", "add", "-q", "-b", "side", str(linked))
        (broken / ".git" / "HEAD").unlink()  # git can no longer read broken; linked still reads
        (index / ".git" / "index").write_bytes(b"garbage")
        tree = git(corrupt, "rev-parse", "HEAD^{tree}").strip()
        loose = corrupt / ".git" / "objects" / tree[:2] / tree[2:]
        loose.rename(loose.with_name("moved"))  # a hard link to origin's copy: replace it, do not write into it
        loose.write_bytes(b"garbage")  # git says three lines; the first is kept
        out = self.run_prune(self.id, "--apply", "--verbose")
        result = out["results"][0]
        kept = {Path(k["path"]).name: k for k in result["kept"]}
        self.assertEqual({name: k["reason"] for name, k in kept.items()},
                         {"broken": "git-error", "index": "git-error", "corrupt": "git-error",
                          "linked": "shares-kept-repo"}, out)
        self.assertEqual(kept["broken"]["error"],
                         "fatal: not a git repository (or any of the parent directories): .git")
        self.assertEqual(kept["index"]["error"], "fatal: .git/index: index file smaller than expected")
        self.assertTrue(kept["corrupt"]["error"].startswith("error: inflate: "), kept["corrupt"])
        self.assertNotIn("error", kept["linked"])
        self.assertEqual((result["deleted"], result["errors"]), ([str(clean)], []), out)
        self.assertFalse(clean.exists())
        for repo in (broken, linked, index, corrupt):
            self.assertEqual((repo / "a.txt").read_text(), "one\n")


class WritePermissionTest(TreeRemovalTest):
    """A tree holding a directory without the owner's write permission still goes."""

    def closed_tree(self, modes=(0o500,)):
        if os.geteuid() == 0:
            self.skipTest("root removes from any directory")
        task_dir = self.aged_task()
        closed = []
        for n, mode in enumerate(modes):
            directory = task_dir / "scratch" / f"closed{n}"
            self.write(directory / "deep" / "x.txt", "x\n")
            closed += [(directory / "deep", mode), (directory, mode)]
        age(task_dir / "scratch", 9)
        for directory, mode in closed:
            directory.chmod(mode)
        self.addCleanup(lambda: [d.chmod(0o700) for p in task_dir.iterdir() if "scratch" in p.name
                                 for d in [p, *p.rglob("*")] if d.is_dir() and not d.is_symlink()])
        return task_dir

    def leftovers(self, task_dir):
        return sorted(p.name for p in task_dir.iterdir() if "scratch" in p.name)

    def test_a_directory_without_write_permission_is_opened_and_the_tree_goes(self):
        task_dir = self.closed_tree((0o500, 0o555))
        result = self.prune_in_process(task_dir)
        self.assertEqual((result["trees_deleted"], result["errors"]), ([str(task_dir / "scratch")], []), result)
        self.assertEqual(self.leftovers(task_dir), [])

    def test_a_failed_removal_is_tried_once_per_run_and_its_name_does_not_grow(self):
        prune = self.module()
        task_dir = self.closed_tree()
        first, tries = datetime.now(timezone.utc), []
        with mock.patch.object(prune.os, "fchmod", lambda *args, **kwargs: tries.append(args)):
            for n in range(3):
                now = first + timedelta(seconds=n)
                result = self.prune_in_process(task_dir, now=now)
                self.assertEqual(self.decisions(result), ["remove-failed"], result)
                self.assertEqual(self.leftovers(task_dir),
                                 [".pruning-%s-scratch" % now.strftime("%Y%m%dT%H%M%SZ")])
                self.assertEqual(len(tries), n + 1, "the permission was not tried exactly once")
        result = self.prune_in_process(task_dir, now=first + timedelta(seconds=3))
        self.assertEqual((len(result["trees_deleted"]), result["errors"]), (1, []), result)
        self.assertEqual(self.leftovers(task_dir), [])

    def test_the_directory_that_holds_the_tree_keeps_its_mode(self):
        if os.geteuid() == 0:
            self.skipTest("root removes from any directory")
        prune = self.module()
        area = self.tmp / "area"
        self.write(area / "tree" / "x.txt", "x\n")
        area.chmod(0o500)
        self.addCleanup(area.chmod, 0o700)
        with self.assertRaises(PermissionError):
            prune.rmtree(area / "tree")
        self.assertEqual(stat.S_IMODE(area.stat().st_mode), 0o500)

    def test_a_directory_swapped_for_a_link_does_not_lend_the_link_target_its_permission(self):
        if os.geteuid() == 0:
            self.skipTest("root removes from any directory")
        prune, real_open = self.module(), os.open
        for when in ("before", "after"):
            with self.subTest(f"swapped {when} it is opened"):
                base = self.tmp / f"swap-{when}"
                closed, outside = base / "tree" / "closed", base / "outside"
                self.write(closed / "x.txt", "x\n")
                self.write(outside / "y.txt", "not the tree's\n")
                for directory in (closed, outside):
                    directory.chmod(0o500)
                moved = closed.with_name("moved")
                self.addCleanup(lambda d=(moved, outside): [x.chmod(0o700) for x in d if x.exists()])

                def swap():
                    closed.rename(moved)
                    closed.symlink_to(outside)

                def opened(path, flags, *args, **kwargs):
                    if str(path) == str(closed) and not moved.exists():
                        if when == "before":
                            swap()
                            return real_open(path, flags, *args, **kwargs)
                        fd = real_open(path, flags, *args, **kwargs)
                        swap()
                        return fd
                    return real_open(path, flags, *args, **kwargs)
                with mock.patch.object(prune.os, "open", opened), self.assertRaises(OSError):
                    prune.rmtree(base / "tree")
                self.assertTrue(moved.exists(), "the swap did not happen")
                self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o500)
                self.assertEqual((outside / "y.txt").read_text(), "not the tree's\n")

    def test_only_a_refused_unlink_or_rmdir_opens_a_directory(self):
        if os.geteuid() == 0:
            self.skipTest("root removes from any directory")
        prune, real_unlink = self.module(), os.unlink

        def broken_disk(path, *args, **kwargs):
            if os.path.basename(path) == "x.txt":
                raise OSError(errno.EIO, "Input/output error")
            return real_unlink(path, *args, **kwargs)
        for case in ("an I/O error", "an unreadable directory"):
            with self.subTest(case):
                closed = self.tmp / case.replace(" ", "-") / "tree" / "closed"
                self.write(closed / ("x.txt" if case == "an I/O error" else "unreadable/y.txt"), "x\n")
                if case == "an unreadable directory":
                    (closed / "unreadable").chmod(0)
                closed.chmod(0o500)
                self.addCleanup(lambda c=closed: [d.chmod(0o700) for d in (c, c / "unreadable") if d.exists()])
                with mock.patch.object(prune.os, "unlink", broken_disk), self.assertRaises(OSError):
                    prune.rmtree(closed.parent)
                self.assertEqual(stat.S_IMODE(closed.stat().st_mode), 0o500)

    def test_a_fifo_swapped_in_for_a_directory_is_not_waited_on(self):
        if os.geteuid() == 0:
            self.skipTest("root removes from any directory")
        prune, real_open = self.module(), os.open
        closed = self.tmp / "fifo" / "tree" / "closed"
        self.write(closed / "x.txt", "x\n")
        closed.chmod(0o500)
        moved = closed.with_name("moved")
        self.addCleanup(lambda: moved.chmod(0o700))
        waited = []

        def release():
            try:  # succeeds only while a reader waits on the FIFO
                os.close(real_open(closed, os.O_WRONLY | os.O_NONBLOCK))
                waited.append(True)
            except OSError:
                pass

        def opened(path, flags, *args, **kwargs):
            if str(path) == str(closed) and not moved.exists():
                closed.rename(moved)
                os.mkfifo(closed)
                timer = threading.Timer(3, release)
                timer.start()
                self.addCleanup(timer.cancel)
            return real_open(path, flags, *args, **kwargs)
        with mock.patch.object(prune.os, "open", opened), self.assertRaises(OSError):
            prune.rmtree(closed.parent)
        time.sleep(3.5)
        self.assertEqual(waited, [], "the retry waited on the FIFO")

    def test_a_tree_and_an_earlier_runs_leftover_of_it_both_go(self):
        prune = self.module()
        for workers in (1, prune.TREE_WORKERS):
            with self.subTest(workers=workers):
                task_dir = self.aged_task(f"{workers:016x}")
                for name in ("scratch", self.ASIDE):
                    self.write(task_dir / name / "x.txt", "x\n")
                    age(task_dir / name, 9)
                with mock.patch.object(prune, "TREE_WORKERS", workers):
                    result = self.prune_in_process(task_dir)
                self.assertEqual((sorted(result["trees_deleted"]), result["errors"]),
                                 (sorted(str(task_dir / n) for n in ("scratch", self.ASIDE)), []), result)
                self.assertEqual(self.leftovers(task_dir), [])

    def test_a_leftover_that_keeps_failing_does_not_hold_back_the_tree(self):
        prune = self.module()
        real = prune.rmtree
        task_dir = self.aged_task()
        self.write(task_dir / "scratch" / "x.txt", "x\n")
        self.write(task_dir / self.ASIDE / "stuck.txt", "x\n")
        for name in ("scratch", self.ASIDE):
            age(task_dir / name, 9)

        def stuck(path):
            if (path / "stuck.txt").exists():
                raise PermissionError("stuck")
            return real(path)
        with mock.patch.object(prune, "rmtree", stuck), mock.patch.object(prune, "TREE_WORKERS", 1):
            result = self.prune_in_process(task_dir)
        self.assertEqual(result["trees_deleted"], [str(task_dir / "scratch")], result)
        self.assertEqual([e["path"] for e in result["errors"]], [str(task_dir / self.ASIDE)], result)
        left = self.leftovers(task_dir)
        self.assertEqual(len(left), 1, left)
        self.assertTrue((task_dir / left[0] / "stuck.txt").exists())


class ParallelTreeRemovalTest(TreeRemovalTest):
    """The trees of one task go several at once, with the outcome one at a time would give."""

    def trees_left(self, task_dir):
        return sorted(p.name for p in task_dir.iterdir() if re.fullmatch(r"t\d|\.pruning-.*", p.name))

    def kept_records(self, task_dir):
        """The task's records outside its trees. task.json is compared by its id and state: on a ledger
        whose service is authoritative, prune.py rewrites the export before it removes a tree."""
        found = {k: v for k, v in self.records(task_dir).items()
                 if not re.match(r"t\d/", str(Path(k).relative_to(task_dir)))}
        record = json.loads(found.pop(str(task_dir / "task.json")))
        return found, record["id"], record["state"]

    def trees_task(self, task_id, count=8):
        task_dir = self.aged_task(task_id)
        for i in range(count):
            for j in range(3):
                self.write(task_dir / f"t{i}" / f"d{j}" / "f.txt", f"{i}.{j}\n")
            age(task_dir / f"t{i}", 9)
        return task_dir

    def apply_with(self, task_dir, workers, now):
        prune = self.module()
        self.settle_blocks()
        task = json.loads((task_dir / "task.json").read_text())
        args = type("Args", (), {"apply": True, "unsaved_after_days": 7, "trees_after_days": 7})()
        with mock.patch.object(prune, "TREE_WORKERS", workers):
            return prune.guarded(task_dir, task, args, self.root, now, prune.borrowed_object_dirs(self.root))

    def test_the_trees_of_one_task_go_together(self):
        prune = self.module()
        workers = prune.TREE_WORKERS
        self.assertGreater(workers, 1)
        task_dir = self.trees_task(self.id)
        gate, lock = threading.Barrier(workers, timeout=30), threading.Lock()
        calls, inside_now, peak, real = [0], [0], [0], prune.rmtree

        def counted(path):
            with lock:
                calls[0] += 1
                first = calls[0] <= workers
                inside_now[0] += 1
                peak[0] = max(peak[0], inside_now[0])
            try:
                if first:
                    try:
                        gate.wait()  # the first `workers` removals wait until all of them run
                    except threading.BrokenBarrierError:
                        pass
                return real(path)
            finally:
                with lock:
                    inside_now[0] -= 1
        with mock.patch.object(prune, "rmtree", counted):
            result = self.apply_with(task_dir, workers, datetime.now(timezone.utc))
        self.assertEqual((len(result["trees_deleted"]), result["errors"]), (8, []), result)
        self.assertEqual(peak[0], workers)
        self.assertEqual(self.trees_left(task_dir), [])

    def test_an_unexpected_error_in_one_tree_leaves_the_others_reported(self):
        prune = self.module()
        task_dir = self.trees_task(self.id, count=4)
        real = prune.rmtree

        def fails_once(path):
            if path.name.endswith("-t1"):
                raise RuntimeError("unexpected")
            return real(path)
        now = datetime.now(timezone.utc)
        with mock.patch.object(prune, "rmtree", fails_once):
            result = self.prune_in_process(task_dir, now=now)
        self.assertEqual(result["trees_deleted"], [str(task_dir / t) for t in ("t0", "t2", "t3")], result)
        self.assertEqual(self.decisions(result), ["delete", "remove-failed", "delete", "delete"], result)
        aside = task_dir / (".pruning-%s-t1" % now.strftime("%Y%m%dT%H%M%SZ"))
        self.assertEqual(result["errors"], [{"path": str(task_dir / "t1"),
                                             "error": "RuntimeError('unexpected') (left at %s)" % aside}])
        self.assertEqual(self.trees_left(task_dir), [aside.name])
        result = self.prune_in_process(task_dir)
        self.assertEqual((result["trees_deleted"], result["errors"]), ([str(aside)], []), result)
        self.assertEqual(self.trees_left(task_dir), [])

    def test_no_more_than_eight_trees_go_at_once_in_a_run(self):
        prune = self.module()
        self.assertEqual(prune.TREE_WORKERS, 4)
        tasks = [self.trees_task(f"{n:016x}", count=4) for n in range(3)]  # 12 trees could go at once
        changed = threading.Condition()
        inside_now, peak, real = [0], [0], prune.rmtree

        def counted(path):
            with changed:
                inside_now[0] += 1
                peak[0] = max(peak[0], inside_now[0])
                changed.notify_all()
                # Each removal waits for all 12 to run at once; only an unbounded run gets there.
                changed.wait_for(lambda: inside_now[0] >= 12, timeout=5)
            try:
                return real(path)
            finally:
                with changed:
                    inside_now[0] -= 1
        self.settle_blocks()
        args = type("Args", (), {"apply": True, "unsaved_after_days": 7, "trees_after_days": 7})()
        now, results = datetime.now(timezone.utc), {}

        def one(task_dir):
            task = json.loads((task_dir / "task.json").read_text())
            results[task_dir] = prune.guarded(task_dir, task, args, self.root, now, {})
        with mock.patch.object(prune, "rmtree", counted):
            threads = [threading.Thread(target=one, args=(t,)) for t in tasks]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
        self.assertEqual(sorted(len(r["trees_deleted"]) for r in results.values()), [4, 4, 4], results)
        self.assertLessEqual(peak[0], 8)
        self.assertGreater(peak[0], 4, "trees of different tasks never went at once")

    def mixed_task(self, task_id):
        """Trees that go, one whose checkout is saved first, and trees that stay: in use, recent, not removable."""
        task_dir = self.trees_task(task_id, count=6)
        self.write(task_dir / "fresh" / "new.txt", "written today\n")
        self.write(task_dir / "closed" / "deep" / "x.txt", "x\n")
        age(task_dir / "closed", 9)
        (task_dir / "closed" / "deep").chmod(0o500)
        self.addCleanup(lambda: [d.chmod(0o700) for d in task_dir.glob("*closed/deep")])
        repo = task_dir / "t5" / "repo"
        git(self.tmp, "clone", "-q", str(self.origin), str(repo))
        (repo / "a.txt").write_text("unsaved\n")  # saved, then removed with its tree
        age(task_dir / "t5", 9)
        return task_dir

    def outcome(self, task_dir, result):
        """The result and what is left on disk, with the task's own path taken out."""
        def plain(value):
            return json.loads(json.dumps(value).replace(str(task_dir), "<task>"))
        kept = {k: result[k] for k in ("trees", "trees_deleted", "kept", "deleted", "errors", "saved",
                                       "reclaimed_bytes")}
        left = sorted(str(p.relative_to(task_dir)) for p in task_dir.rglob("*")
                      if not p.name.startswith("pruned-") and "pruned" not in p.relative_to(task_dir).parts[:1])
        return plain(kept), left

    def test_decisions_match_the_one_at_a_time_removal(self):
        if os.geteuid() == 0:
            self.skipTest("root removes from any directory")
        prune = self.module()
        now = datetime.now(timezone.utc)
        one, many = self.mixed_task("a" * 16), self.mixed_task("b" * 16)
        outcomes = []
        for task_dir, workers in ((one, 1), (many, max(prune.TREE_WORKERS, 4))):
            # A process enters t2 once the checkouts are gone; closed stays closed.
            looks = iter([set()])
            with mock.patch.object(prune.os, "fchmod", lambda *args, **kwargs: None), mock.patch.object(
                    prune, "live_cwds", lambda: next(looks, {task_dir / "t2" / "d1"})):
                outcomes.append(self.outcome(task_dir, self.apply_with(task_dir, workers, now)))
        self.assertEqual(outcomes[0], outcomes[1])
        decisions = {Path(t["path"]).name: t["decision"] for t in outcomes[1][0]["trees"]}
        self.assertEqual(decisions, {"t0": "delete", "t1": "delete", "t2": "in-use", "t3": "delete",
                                     "t4": "delete", "t5": "delete", "fresh": "recent-change",
                                     "closed": "remove-failed"}, outcomes[1])
        self.assertEqual(outcomes[1][0]["deleted"], ["<task>/t5/repo"])

    def test_a_killed_parallel_removal_is_finished_by_the_next_run_and_a_second_apply_changes_nothing(self):
        task_dir = self.trees_task(self.id)
        records = self.kept_records(task_dir)
        self.killed("real, gone = os.unlink, []\n"
                    "def unlink(path, *rest, **kwargs):\n"
                    "    real(path, *rest, **kwargs)\n"
                    "    gone.append(path)\n"
                    "    if len(gone) == 7: die()\n"
                    "os.unlink = unlink\n")
        left = self.trees_left(task_dir)
        self.assertGreaterEqual(len([n for n in left if n.startswith(".pruning-")]), 1, left)
        out = self.run_prune("--terminal", "--apply")
        self.assertEqual((out["trees_deleted"], out["errors"]), (len(left), 0), out)
        self.assertEqual(self.trees_left(task_dir), [])
        self.assertEqual(self.kept_records(task_dir), records)
        before = self.snapshot()
        again = self.run_prune("--terminal", "--apply")
        self.assertEqual((again["trees"], again["trees_deleted"], again["errors"]), (0, 0, 0), again)
        self.assertEqual(self.snapshot(), before)


for _name in dir(PruneTest):
    if _name.startswith("test_") and _name not in BorrowScanTest.__dict__:
        setattr(BorrowScanTest, _name, None)


# These classes reuse their parents' fixtures, not their tests.
for _child in (TreeRemovalTest, GitDataTest, WritePermissionTest, ParallelTreeRemovalTest):
    for _name in dir(_child.__mro__[1]):
        if _name.startswith("test_") and _name not in _child.__dict__:
            setattr(_child, _name, None)


if __name__ == "__main__":
    unittest.main()
